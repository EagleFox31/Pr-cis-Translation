"""Gestionnaire des travaux de traduction.

UN JOB, C'EST QUOI
------------------
Une traduction lancée par une requête, exécutée dans un THREAD worker, et
suivie par le client via SSE. Il porte :
  - une file thread-safe pour les messages de progression ;
  - un état (pending / running / done / error, ou paused / cancelled quand
    l'utilisateur l'arrête) ;
  - le chemin du rendu une fois terminé ;
  - le propriétaire, sans lequel un `job_id` deviné suffirait à récupérer le
    document d'autrui.

POURQUOI UNE CLASSE
-------------------
Ces données vivaient dans deux variables de module (`_jobs`, `_jobs_lock`) que
huit fonctions manipulaient. Rien n'empêchait un accès sans verrou, et rien ne
disait où était la frontière. Ici l'état est privé et le verrou est pris par
les méthodes : on ne peut plus lire la table sans passer par elles.

L'instance `jobs` en fin de module est le point d'accès unique du processus.
"""
from __future__ import annotations

import asyncio
import os
import shutil
from collections import deque
import re
import threading
import time
import uuid
from typing import Any, Callable

from app.config import (
    JOB_MAX_AGE_SECONDS,
    JOB_RETENTION_SECONDS,
    PROGRESS_EVERY_S,
    logger,
)


def _dans_une_boucle_jetable(faire: Callable[[Any], Any]) -> None:
    """Exécute une coroutine de base de données depuis un THREAD worker.

    Moteur DÉDIÉ à connexion NON poolée : on tourne dans une boucle jetable, or
    le pool du moteur global est lié à la boucle principale d'uvicorn — y
    réutiliser une connexion lèverait « Event loop is closed ». NullPool ouvre
    une connexion neuve sur CETTE boucle et la ferme avec le moteur.

    `faire` reçoit une session ouverte et fait son travail ; le commit et la
    fermeture sont pris en charge ici.
    """
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.database import DATABASE_URL

    async def _run():
        eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
        try:
            async with AsyncSession(eng) as db:
                await faire(db)
                await db.commit()
        finally:
            await eng.dispose()

    asyncio.run(_run())


# Statuts d'un Document arrêté avant la fin dont le travail fait est GARDÉ :
# pages traduites débitées, reste rendu, reprise possible sur le cache.
# Statuts d'un arrêt DEMANDÉ par le client (pause / annulation) : états
# finaux du job, comme `done` et `error`.
STATUTS_ARRET = ("paused", "cancelled")
STATUTS_REPRENABLES = ("interrupted", *STATUTS_ARRET)



def _copie_budget(doc, traitees: set[int], job_id: str) -> str:
    """Traduction propre au document, réduite aux pages traitées.

    La traduction partagée porte le nom de toute la sélection : d'autres
    documents la réutiliseront, elle reste intacte. La copie ne garde que les
    pages traitées (JSON et lectures `.ocr`, lues aussi par d'autres comptes)
    et les déclare comme sélection ; « Traduire » (P3) ajoutera les autres.
    Le filtre n'a lieu qu'une fois (marque posée en dernier) : une clôture
    rejouée n'efface pas des pages ajoutées depuis. Le relevé de CE job est
    gardé dans la copie : une clôture rejouée le relit là."""
    import json
    import re as _re
    from app.services import render_cache
    from app.services.documents import copie_du_document
    from app.services.ocr_pages import dossier, ecrire_selection
    copie = copie_du_document(doc)
    if copie == doc.translated_path:
        return copie
    marque = os.path.join(dossier(copie), "budget_filtre")
    if os.path.isfile(marque):
        return copie
    with open(copie, encoding="utf-8") as f:
        donnees = json.load(f)
    donnees["pages"] = [p for p in donnees.get("pages", [])
                        if p.get("page_num") in traitees]
    with open(copie + ".tmp", "w", encoding="utf-8") as f:
        json.dump(donnees, f, ensure_ascii=False)
    os.replace(copie + ".tmp", copie)
    d = dossier(copie)
    os.makedirs(d, exist_ok=True)
    for nom in os.listdir(d):
        m = _re.fullmatch(r"p(\d{4})\.(json|pdf)", nom)
        if (m and int(m.group(1)) not in traitees) or (nom.startswith("budget_") and nom != f"budget_{job_id}.json")                 or nom == "choix.json":
            os.remove(os.path.join(d, nom))
    ecrire_selection(copie, sorted(traitees))
    render_cache.invalider(copie)
    with open(marque, "w", encoding="utf-8"):
        pass
    return copie

def _pages_traduites_de(translation_path: str) -> set[int]:
    """Pages de la traduction qui portent au moins un paragraphe traduit."""
    import json
    from app.services.translation_runner import _page_traduite, mode_structure
    try:
        with open(translation_path, encoding="utf-8") as f:
            pages = json.load(f).get("pages", [])
    except (OSError, ValueError):
        return set()
    debug = mode_structure(translation_path)
    return {p.get("page_num") for p in pages
            if p.get("page_num") and _page_traduite(p, debug)}


class ArretDemande(BaseException):
    """Levée à un point de contrôle quand le client a demandé pause ou annulation.

    `BaseException` et non `Exception` : les jobs attrapent `Exception` pour
    passer en ERREUR (remboursement complet) ; un arrêt demandé doit traverser
    ces filets jusqu'à l'ordonnanceur, qui le consigne (`jobs.arreter`)."""

    def __init__(self, mode: str):
        super().__init__(mode)
        self.mode = mode


class JournalEvenements:
    """Événements d'un job, numérotés, lus par autant de connexions qu'il faut.

    Une file à consommateur unique perdait des événements dès que deux
    connexions lisaient le même job : une reconnexion pendant que l'ancienne
    connexion lisait encore, ou un second onglet. Ici, rien n'est retiré à la
    lecture : chaque connexion garde son propre curseur (le dernier numéro
    reçu). La borne garde la mémoire d'un très long job sous contrôle ; une
    connexion en retard au-delà reprend au plus ancien gardé, l'état de chaque
    page restant juste par `page_states`.
    """

    BORNE = 5000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._evenements: deque[dict] = deque(maxlen=self.BORNE)
        self._dernier = 0          # numéro du dernier événement ajouté

    def ajouter(self, evenement: dict) -> int:
        with self._lock:
            self._dernier += 1
            self._evenements.append(evenement)
            return self._dernier

    def dernier(self) -> int:
        with self._lock:
            return self._dernier

    def depuis(self, numero: int) -> list[tuple[int, dict]]:
        """Événements de numéro > `numero`, dans l'ordre, avec leur numéro."""
        with self._lock:
            premier = self._dernier - len(self._evenements) + 1
            debut = max(numero + 1, premier)
            return [(n, self._evenements[n - premier])
                    for n in range(debut, self._dernier + 1)]


class JobManager:
    """Table des travaux en cours, et leur report en base."""

    def __init__(self) -> None:
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

    # ── Cycle de vie ─────────────────────────────────────────────────────
    def create(self) -> str:
        """Ouvre un job et retourne son identifiant."""
        self.collect()
        job_id = str(uuid.uuid4())
        with self._lock:
            self._jobs[job_id] = {
                "state": "pending",
                "created_at": time.time(),
                "evenements": JournalEvenements(),
                "result_path": None,
                "result_filename": None,
                "partial_path": None,   # PDF v2 : fichier partiel (pages prêtes)
                "error": None,
                # PROPRIÉTAIRE du job. Sans lui, un job_id deviné suffisait à
                # récupérer le document d'autrui : /partial et /result ne
                # vérifiaient que la clé d'API, laquelle est publique (elle est
                # dans le bundle du frontend).
                "user_id": None,
            }
        return job_id

    def collect(self) -> None:
        """Oublie les jobs finis depuis > 30 min et efface leurs fichiers
        TRANSITOIRES (PDF partiel + rendu). La traduction persistante
        (pages.json) n'est jamais touchée ici : elle vit dans le magasin,
        protégée par la purge par références."""
        now = time.time()
        with self._lock:
            morts = [
                (jid, j) for jid, j in self._jobs.items()
                if (j.get("finished_at")
                    and now - j["finished_at"] > JOB_RETENTION_SECONDS)
                or (now - j.get("created_at", now) > JOB_MAX_AGE_SECONDS)
            ]
            for jid, _ in morts:
                del self._jobs[jid]
        for _, j in morts:
            for f in (j.get("partial_path"), j.get("result_path")):
                if f and os.path.isfile(f):
                    try:
                        os.remove(f)
                    except OSError:
                        pass
            # Pages de l'aperçu PPTX, rangées à côté du partiel.
            if j.get("partial_path"):
                shutil.rmtree(j["partial_path"] + ".pages", ignore_errors=True)

    # ── Accès ────────────────────────────────────────────────────────────
    def get(self, job_id: str) -> dict | None:
        """Le job, ou None. Lecture sous verrou."""
        with self._lock:
            return self._jobs.get(job_id)

    def for_document(self, doc_id: str) -> dict | None:
        """Le job VIVANT qui produit ce Document, ou None.

        Le Document ne connaît pas son job (rien en base) : c'est le job qui
        porte `document_id`. Sert à l'aperçu d'un document rouvert depuis la
        bibliothèque pendant sa traduction — sans lui, on n'avait que l'original.
        """
        with self._lock:
            for job in self._jobs.values():
                if job.get("document_id") == doc_id:
                    return job
        return None

    def id_for_document(self, doc_id: str) -> str | None:
        """L'identifiant du job vivant de ce Document : la bibliothèque s'en
        sert pour mettre en pause ou annuler une traduction qu'elle n'a pas
        lancée (autre onglet, après rechargement)."""
        with self._lock:
            for job_id, job in self._jobs.items():
                if job.get("document_id") == doc_id:
                    return job_id
        return None

    def set(self, job_id: str, **champs) -> None:
        """Pose des champs sur un job existant. Écriture sous verrou."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.update(champs)

    def forget(self, job_id: str) -> None:
        """Oublie un job sans attendre le ménage.

        Le ménage automatique ne prend que les jobs FINIS depuis assez
        longtemps ; celui-ci retire un job à la demande — un abandon, ou un
        contexte de test qui range derrière lui. Ne touche à aucun fichier :
        seul `collect()` en efface, et seulement ceux qu'il a laissés mûrir.
        """
        with self._lock:
            self._jobs.pop(job_id, None)

    # ── Progression ──────────────────────────────────────────────────────
    def emit(self, job_id: str, event_type: str, payload: dict) -> None:
        """Publie un événement vers le flux SSE du job."""
        job = self.get(job_id)
        if job:
            if event_type == "page" and payload.get("page") and payload.get("status"):
                # Dernier état de chaque page, GARDÉ : le flux SSE ne vit que
                # pour l'onglet qui a lancé la traduction. Un aperçu rouvert
                # depuis la bibliothèque le relit pour savoir où en est chaque page.
                with self._lock:
                    job.setdefault("page_states", {})[int(payload["page"])] = payload["status"]
            job["evenements"].ajouter({"type": event_type, **payload})

    def pages_etat(self, job: dict) -> tuple[list[int], dict[int, str]]:
        """(pages réellement traduites dans le partiel, état de chaque page).

        PPTX : la liste du greffage (`partial_pages`) fait foi, plus les
        diapositives sans texte (`copied`), identiques à l'original. Ailleurs,
        une page `done` est dans le partiel."""
        with self._lock:
            etats = dict(job.get("page_states") or {})
            greffees = job.get("partial_pages")
        if greffees is not None:
            pretes = set(greffees) | {p for p, s in etats.items() if s == "copied"}
        else:
            pretes = {p for p, s in etats.items() if s in ("done", "copied")}
        return sorted(pretes), etats

    def progress_callback(self, job_id: str, step: str,
                          total: int | None = None) -> Callable[[str], None]:
        """Retourne un progress_callback lié à un job et à une étape."""
        counter = [0]

        def cb(msg: str) -> None:
            # Détecter le pattern "page X/N" pour afficher la progression fine
            page, tot = None, total
            m = re.search(r'(\d+)/(\d+)', msg)
            if m:
                page, tot = int(m.group(1)), int(m.group(2))
                counter[0] = page
            self.emit(job_id, "progress", {
                "step": step,
                "message": msg,
                "page": page or counter[0],
                "total": tot,
            })
            logger.info(msg)

        return cb

    # ── Fin de vie ───────────────────────────────────────────────────────
    def done(self, job_id: str, result_path: str, filename: str,
             translation_path: str | None = None) -> None:
        """`result_path` = le rendu (transitoire) que /result sert tout de
        suite. `translation_path` = la traduction PERSISTANTE
        (pages.json/translated.json) consignée en base : c'est elle qui permet
        de recalculer le rendu plus tard, pas le fichier transitoire. Faute de
        quoi `Document.translated_path` pointerait sur un rendu que le ménage
        efface au bout de 30 min."""
        job = self.get(job_id)
        if job:
            job["result_path"] = result_path
            job["result_filename"] = filename
            job["state"] = "done"
            job["finished_at"] = time.time()
            job["evenements"].ajouter({"type": "done", "filename": filename})
        self.sync_status(job_id, "done",
                         translated_path=translation_path or result_path)

    def error(self, job_id: str, message: str) -> None:
        job = self.get(job_id)
        if job:
            job["error"] = message
            job["state"] = "error"
            job["finished_at"] = time.time()
            job["evenements"].ajouter({"type": "error", "message": message})
        self.sync_status(job_id, "error")

    # ── Arrêt demandé (pause / annulation) ───────────────────────────────
    def demander_arret(self, job_id: str, mode: str) -> str | None:
        """Pose le drapeau d'arrêt (`paused` ou `cancelled`).

        Renvoie `"en_cours"` si un worker traite déjà le job : il s'arrête au
        prochain contrôle (PDF/PPTX : la page en vol est abandonnée, sans
        attendre le modèle ; DOCX/XLSX : le lot en cours finit) ;
        `"en_file"` s'il attend encore : l'appelant l'arrête tout de suite
        (`arreter`), le worker ne le démarrera pas (`demarrer`). None si le
        job est inconnu, déjà fini ou déjà arrêté. Les deux décisions se
        prennent sous le même verrou : un job ne peut être à la fois démarré
        et arrêté en file."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.get("finished_at") or job.get("arret"):
                return None
            job["arret"] = mode
            return "en_cours" if job.get("demarre") else "en_file"

    def demarrer(self, job_id: str) -> bool:
        """Le worker prend le job : True s'il doit le traiter, False si une
        pause ou une annulation l'a devancé pendant qu'il attendait en file
        (la route l'a déjà consigné)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None and job.get("arret"):
                return False
            if job is not None:
                job["demarre"] = True
            return True

    def arret_demande(self, job_id: str) -> str | None:
        job = self.get(job_id)
        return job.get("arret") if job else None

    def marquer_pause_limite(self, job_id: str) -> None:
        """La pause qui suit vient de la limite d'aperçu, pas de l'utilisateur."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job["pause_limite"] = True

    def verifier_arret(self, job_id: str) -> None:
        """Point de contrôle : lève `ArretDemande` si un arrêt est demandé."""
        mode = self.arret_demande(job_id)
        if mode:
            raise ArretDemande(mode)

    def arreter(self, job_id: str, mode: str) -> None:
        """Fin d'un job arrêté à la demande : pages faites débitées, reste rendu."""
        # Base d'abord : sur « stopped », le client recharge sa bibliothèque
        # et doit y lire le statut final, pas « translating ».
        self.sync_status(job_id, mode)
        job = self.get(job_id)
        if job:
            job["state"] = mode
            job["finished_at"] = time.time()
            job["evenements"].ajouter({"type": "stopped", "mode": mode,
                                       "limite": bool(job.get("pause_limite"))})

    # ── Report en base ───────────────────────────────────────────────────
    def _document_id(self, job_id: str) -> str | None:
        job = self.get(job_id)
        return job.get("document_id") if job else None

    def sync_progress(self, job_id: str, done: int,
                      total: int | None = None) -> None:
        """Consigne l'avancement en base, pour qu'il survive à la session.

        ÉCRITURE LIMITÉE. Un document de 285 pages ferait 285 transactions,
        chacune ouvrant sa propre connexion (voir `_dans_une_boucle_jetable`).
        On n'écrit donc que toutes les `PROGRESS_EVERY_S` secondes — sauf la
        DERNIÈRE page, qu'on écrit toujours : c'est celle qui fait passer la
        barre à 100 %, et la sauter laisserait un document terminé affiché à
        97 %.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            doc_id = job.get("document_id") if job else None
            if not doc_id:
                return
            derniere = total is not None and done >= total
            if not derniere:
                precedent = job.get("_progress_at", 0.0)
                if time.time() - precedent < PROGRESS_EVERY_S:
                    return
            job["_progress_at"] = time.time()

        async def _maj(db):
            from app.models import Document
            doc = await db.get(Document, doc_id)
            if doc is None:
                return
            doc.pages_done = done
            if total and not doc.page_count:
                doc.page_count = total

        try:
            _dans_une_boucle_jetable(_maj)
        except Exception as e:
            # L'avancement est un CONFORT : son échec ne doit jamais
            # interrompre une traduction en cours, qui elle a de la valeur.
            # Mais il doit se VOIR — un `except: pass` muet a déjà coûté une
            # heure de recherche ici même : la barre restait à zéro sans que
            # rien ne le signale. `asyncio.run` échoue notamment si on
            # l'appelle depuis une boucle déjà en cours ; ce chemin n'est
            # légitime que depuis un thread worker.
            logger.warning("Avancement non consigné (doc %s, %s pages) : %s",
                           doc_id, done, e)

    def sync_status(self, job_id: str, status: str,
                    translated_path: str | None = None) -> None:
        """Reporte l'état d'un job sur le Document en base (si l'utilisateur
        était connecté). Sans ce report, le Document restait éternellement
        `translating` et `translated_path` NULL : le téléchargement servait
        alors l'ORIGINAL au lieu de la traduction."""
        doc_id = self._document_id(job_id)
        if not doc_id:
            return
        with self._lock:
            pause_limite = bool((self._jobs.get(job_id) or {}).get("pause_limite"))

        async def _maj(db):
            nonlocal status, pause_limite
            from sqlalchemy import select
            from app.models import Document, User
            # Ordre unique des verrous : compte, puis document (un
            # remboursement verrouille ensuite le compte).
            uid = (await db.execute(select(Document.user_id)
                                    .where(Document.id == doc_id))).scalar_one_or_none()
            if uid:
                await db.execute(select(User.id).where(User.id == uid).with_for_update())
            doc = await db.get(Document, doc_id, with_for_update=True)
            # Disparu ou déjà REPRIS par un autre job (worker d'un processus
            # précédent qui finit tard) : sa facturation appartient désormais
            # à la reprise ; rembourser ou refacturer ici compterait deux fois.
            if doc is None or doc.status == "resumed":
                return
            from app.services.documents import (pages_faites_du_document,
                                                pages_selectionnees, reglages_de)
            reglages = reglages_de(doc)
            deja = int(reglages.get("deja") or 0)
            plafond = int(reglages.get("plafond") or 0)
            if status == "done" and plafond > 0:
                # Garde-fou : un document plafonné ne se termine jamais au-delà
                # de son plafond ; il reste en pause à la limite d'aperçu.
                # Les pages que l'utilisateur a choisi de laisser vides ne
                # comptent pas : sautées, elles n'ont rien à traduire.
                from app.services import ocr_pages
                from app.services.documents import _selection_du_document
                sel = pages_selectionnees(doc)
                visees = sorted(sel) if sel else range(1, (doc.page_count or 0) + 1)
                choix = _selection_du_document(doc)
                vides = ocr_pages.pages_vides(choix[0]) if choix else set()
                if any(p not in vides for p in list(visees)[plafond:]):
                    status, pause_limite = "paused", True
            if status in STATUTS_ARRET or (status == "error" and deja > 0):
                # Pause, annulation, ou échec d'une REPRISE (« Interrompue » et
                # non « Échec », sinon les pages payées par le document repris
                # seraient perdues — il est `resumed` — et repayées à la
                # relance). Même règle qu'à l'arrêt du serveur : pages
                # traduites débitées, le reste rendu.
                from app.services.usage import refund_unfinished
                doc.status = "interrupted" if status == "error" else status
                # L'avancement n'est consigné que toutes les quelques secondes
                # (`sync_progress`) : on le recale sur le disque, qui fait foi
                # pour la facture, sinon la carte affiche une page de moins
                # que ce qui a été débité.
                faites = pages_faites_du_document(doc)
                doc.pages_done = faites
                await refund_unfinished(db, doc_id, max(0, faites - deja))
                if doc.pages_libres:
                    # Pages d'aperçu non traduites : rendues au plafond de 24 h.
                    from app.models import LibreGrant
                    from app.services.documents import borner_libres_a_l_arret
                    rendues = borner_libres_a_l_arret(doc)
                    gid = reglages_de(doc).get("libre_grant")
                    attribution = await db.get(LibreGrant, gid) if rendues and gid else None
                    if attribution is not None:
                        attribution.pages = max(0, attribution.pages - rendues)
                if status == "paused" and pause_limite:
                    # Carte « en pause : limite d'aperçu » (jamais pour une
                    # pause demandée par l'utilisateur).
                    import json
                    marque = reglages_de(doc)
                    marque["pause_limite"] = True
                    doc.reglages = json.dumps(marque)
                return
            doc.status = status
            if translated_path:
                doc.translated_path = translated_path
            if status == "error":
                # On ne facture pas ce qu'on n'a pas livré : l'offre du mois
                # redevient libre, les pages achetées reviennent au solde.
                from app.services.usage import refund_for_document
                await refund_for_document(db, doc_id)
            elif status == "done":
                # Livré : si un redémarrage concurrent l'avait remboursé
                # (`reconcilier_jobs_orphelins`), la consommation revient.
                from app.services.usage import rebill_for_document, refund_unfinished
                await rebill_for_document(db, doc_id)
                # Pages de scan illisibles ou blanches : réservées au lancement,
                # jamais dues. Après le rétablissement ci-dessus, car une clôture
                # rejouée doit retomber sur le même total, sans rendre deux fois.
                from app.services.documents import pages_selectionnees
                from app.services.ocr_pages import lire_budget, pages_non_facturables
                from app.services.translation_runner import pages_lues_sans_traduction
                en_budget = bool(reglages_de(doc).get("budget"))
                budget = (lire_budget(doc.translated_path, job_id)
                          if en_budget and doc.translated_path else None)
                if en_budget and budget is None:
                    # Relevé du job perdu : impossible de savoir ce qui est dû
                    # ni quelles pages livrer. On ne livre pas la traduction
                    # partagée et on rend tout.
                    from app.services.usage import refund_for_document
                    logger.error("Relevé de budget absent (doc %s, job %s)", doc_id, job_id)
                    doc.status, doc.translated_path = "error", None
                    await refund_for_document(db, doc_id)
                    return
                if budget is not None:
                    # Solde partiel : seules les pages lues et traduites dans la
                    # limite du budget sont dues ; le reste est rendu. Lu depuis
                    # le relevé du job, une clôture rejouée retombe au même total.
                    traitees, consommees = budget
                    doc.translated_path = await asyncio.to_thread(
                        _copie_budget, doc, traitees, job_id)
                    # Pages traduites après coup dans la copie (« traduire quand
                    # même », P3) : débitées à part, elles restent dues quand la
                    # clôture est rejouée (à la première, elles sont dans consommees).
                    apres = await asyncio.to_thread(
                        _pages_traduites_de, doc.translated_path)
                    gardees = len((consommees | apres)
                                  - pages_lues_sans_traduction(doc.translated_path))
                    await refund_unfinished(db, doc_id, gardees)
                    return
                exclues = (pages_non_facturables(doc.translated_path)
                           | pages_lues_sans_traduction(doc.translated_path)
                           if doc.translated_path else set())
                visees = pages_selectionnees(doc)
                if visees:
                    exclues &= visees
                # Pages libres (non débitées) : hors de la base du
                # remboursement ; une page non facturable parmi elles cesse
                # d'être à payer et sort de la zone libre (mémorisée, pour
                # que la zone ne glisse pas sur une page payée ni à la
                # clôture rejouée).
                libres = doc.pages_libres or 0
                if exclues and libres:
                    import json
                    from app.services.documents import pages_libres_du_document
                    blanches_libres = exclues & pages_libres_du_document(doc)
                    exclues -= blanches_libres
                    if blanches_libres:
                        r = reglages_de(doc)
                        r["hors_libres"] = sorted(
                            {int(p) for p in r.get("hors_libres") or []} | blanches_libres)
                        doc.reglages = json.dumps(r)
                        doc.pages_libres = libres - len(blanches_libres)
                if exclues:
                    await refund_unfinished(
                        db, doc_id,
                        max(0, (doc.page_count or 0) - len(exclues) - deja - libres))

        try:
            _dans_une_boucle_jetable(_maj)
        except Exception as e:
            # Silence INTERDIT : sans ce report le Document reste
            # `translating` et le téléchargement sert l'original. Pas de
            # relance (on ne fait pas échouer un job terminé), mais la cause
            # doit se voir dans le journal.
            logger.warning("État non reporté sur le document (job %s → %s) : %s",
                           job_id, status, e)


# Point d'accès unique du processus.
jobs = JobManager()
