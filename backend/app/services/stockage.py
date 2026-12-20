"""Ménage du magasin : on ne garde que ce qui sert à reconstruire.

Ce qui vit dans `translations/{empreinte}/`, du plus précieux au plus jetable :

1. L'ORIGINAL et la TRADUCTION (`pages*.json`, `translated*.json`) : la seule
   chose qui a coûté des appels IA. Gardés tant qu'un Document y renvoie.
2. Les RENDUS en cache (`<traduction>.render.<version>.pdf`) : recalculables
   à tout moment depuis 1. Seule la version courante du moteur de leur format
   sert ; les autres sont introuvables par construction (cf. render_cache.py).
3. Les sorties de JOB (`render*_<job>.ext`, `partial*_<job>.pdf`) :
   transitoires, propres à un job vivant en mémoire.

Mesuré le 15/10/2026 sur le poste de dev : 70 Mo sur 90 appartenaient à des
documents SUPPRIMÉS — la suppression n'effaçait que les deux chemins connus de
la base, jamais les rendus, les extractions ni les sorties de job à côté.

Deux moments sûrs pour effacer, sans heuristique :
- à la SUPPRESSION, quand plus aucun Document ne renvoie à la racine : tout le
  dossier part (`purger_racine`) ;
- au DÉMARRAGE, quand la table des jobs (en mémoire) est vide : tout ce qui
  appartient à un job est orphelin par construction (`balayer_magasin`).
"""
from __future__ import annotations

import os
import re
import shutil
import time

from app.config import (DISQUE_LIBRE_MIN_MO, PREVIEW_CACHE_DIR, PREVIEW_CACHE_MAX_BYTES,
                        TRADUCTION_ORPHELINE_GRACE_S, TRANSLATIONS_DIR, logger)

# Une racine de job = l'empreinte du contenu, en hexadécimal. Tout le reste
# (`_previews`, dossiers de test `_test_*`…) n'est jamais une racine à balayer.
_RACINE_JOB = re.compile(r"^[0-9a-f]{8,64}$")
_SORTIE_JOB = re.compile(r"^(render|partial).*_[0-9a-f]{8}\.[a-z]+(\.tmp)?$")
_RENDU_CACHE = re.compile(r"^(?P<trad>.+)\.render\.(?P<version>.+)\.pdf(\.tmp)?$")
_TRADUCTION = re.compile(r"^(pages|translated).*\.json$")
# Table des images traduites, gardée à côté d'une traduction (`<trad>.images.json`
# et dossier `<trad>.images/`) : elle suit la traduction, jamais seule. Même
# règle pour le dossier `<trad>.ocr/` (lecture des scans, page par page) et
# pour les messages de la traduction (`<trad>.avis.json`, avis_document).
_TABLE_IMAGES = re.compile(r"^(?P<trad>.+\.json)\.(images|avis)\.json(\.tmp)?$")


def _dans_magasin(path: str, magasin: str) -> bool:
    try:
        real = os.path.realpath(path)
        store = os.path.realpath(magasin)
        return real != store and os.path.commonpath([real, store]) == store
    except (ValueError, OSError):
        return False


def purger_racine(racine: str, magasin: str = TRANSLATIONS_DIR) -> bool:
    """Efface TOUT le dossier d'un job. L'appelant a vérifié qu'il est orphelin."""
    if not _dans_magasin(racine, magasin) or not os.path.isdir(racine):
        return False
    shutil.rmtree(racine, ignore_errors=True)
    return not os.path.exists(racine)


def _effacer(path: str, compte: dict, cle: str) -> None:
    try:
        taille = os.path.getsize(path)
        os.remove(path)
        compte[cle] += 1
        compte["octets"] += taille
    except OSError:
        pass


def _versions_de(traduction: str, versions: dict[str, str]) -> set[str]:
    """Versions de rendu valables à côté de cette traduction.

    `pages*.json` est une traduction PDF : seul le moteur PDF la rend.
    `translated*.json` est une traduction Office : son rendu porte le nom de
    son moteur (`pptx-…`, `docx-…`). Un ancien rendu Office nommé d'après le
    moteur PDF n'est plus jamais lu : il part (M3). Un dossier d'empreinte ne
    contient qu'un seul format : la version courante de n'importe quel moteur
    Office suffit donc à garder un rendu `translated*.json`."""
    nom = traduction[len("reprise_"):] if traduction.startswith("reprise_") else traduction
    if nom.startswith("pages"):
        return {versions["pdf"]} if "pdf" in versions else set()
    return {v for f, v in versions.items() if f != "pdf"}


def balayer_magasin(references: set[str], versions: dict[str, str],
                    magasin: str = TRANSLATIONS_DIR,
                    maintenant: float | None = None) -> dict:
    """Balaye le magasin. À n'appeler QUE sans job vivant (au démarrage).

    `references` : chemins (réels, normalisés) cités par un Document, original
    ou traduction. `versions` : version de rendu courante par format
    (`render_cache.versions_rendu`). Une racine dont aucun n'est cité part
    entière. Dans une racine citée, on efface les sorties de job, les rendus
    qu'une autre version du moteur de leur format a produits ou d'une
    traduction disparue, et les traductions que plus rien ne
    cite depuis `TRADUCTION_ORPHELINE_GRACE_S` (délai laissé à une relance
    après échec, qui reprend les pages déjà traduites au lieu de les repayer).
    """
    maintenant = time.time() if maintenant is None else maintenant
    compte = {"racines": 0, "sorties_job": 0, "rendus": 0,
              "traductions": 0, "octets": 0}
    refs = {os.path.normcase(os.path.realpath(p)) for p in references if p}
    if not os.path.isdir(magasin):
        return compte

    for nom in os.listdir(magasin):
        racine = os.path.join(magasin, nom)
        # Brouillon d'original d'une demande interrompue (processus arrêté) :
        # la demande l'efface elle-même sinon. Une heure laisse finir la plus
        # lente des demandes encore en cours.
        if nom.endswith(".part") and os.path.isfile(racine):
            try:
                if maintenant - os.path.getmtime(racine) > 3600:
                    os.remove(racine)
            except OSError:
                pass
            continue
        if not _RACINE_JOB.match(nom) or not os.path.isdir(racine):
            continue
        prefixe = os.path.normcase(os.path.realpath(racine)) + os.sep
        if not any(r.startswith(prefixe) for r in refs):
            taille = sum(os.path.getsize(os.path.join(d, f))
                         for d, _, fs in os.walk(racine) for f in fs)
            if purger_racine(racine, magasin):
                compte["racines"] += 1
                compte["octets"] += taille
            continue

        for dossier, _, fichiers in os.walk(racine):
            # Traductions d'abord : leurs rendus tombent avec elles.
            for f in sorted(fichiers, key=lambda n: not _TRADUCTION.match(n)):
                chemin = os.path.join(dossier, f)
                cle = os.path.normcase(os.path.realpath(chemin))
                if (_SORTIE_JOB.match(f) or (
                        os.path.basename(dossier).endswith(".pages")
                        and _SORTIE_JOB.match(os.path.basename(dossier)[:-6]))):
                    _effacer(chemin, compte, "sorties_job")
                elif m := _TABLE_IMAGES.match(f):
                    if not os.path.isfile(os.path.join(dossier, m["trad"])):
                        _effacer(chemin, compte, "traductions")
                elif (os.path.basename(dossier).endswith(".json.images")
                      and not os.path.isfile(dossier[:-len(".images")])):
                    _effacer(chemin, compte, "traductions")
                elif (os.path.basename(dossier).endswith(".json.ocr")
                      and not os.path.isfile(dossier[:-len(".ocr")])):
                    _effacer(chemin, compte, "traductions")
                elif m := _RENDU_CACHE.match(f):
                    trad = os.path.join(dossier, m["trad"])
                    if (m["version"] not in _versions_de(m["trad"], versions)
                            or f.endswith(".tmp")
                            or not os.path.isfile(trad)):
                        _effacer(chemin, compte, "rendus")
                elif f.endswith(".tmp"):
                    # Temporaire d'`ecrire_atomiquement` laissé par un processus
                    # arrêté en pleine écriture. Une heure laisse finir toute
                    # écriture encore en cours.
                    try:
                        if maintenant - os.path.getmtime(chemin) > 3600:
                            _effacer(chemin, compte, "sorties_job")
                    except OSError:
                        pass
                elif _TRADUCTION.match(f) and cle not in refs:
                    try:
                        age = maintenant - os.path.getmtime(chemin)
                    except OSError:
                        continue
                    if age > TRADUCTION_ORPHELINE_GRACE_S:
                        _effacer(chemin, compte, "traductions")
                elif f.endswith(".json.source.pdf") and not os.path.isfile(chemin[:-len(".source.pdf")]):
                    _effacer(chemin, compte, "traductions")
        _elaguer_dossiers_vides(racine)
    return compte


_MARQUE_BASE = ".base"


def magasin_appartient_a(base: str, magasin: str = TRANSLATIONS_DIR) -> bool:
    """Le magasin est-il celui de la base `base` ? Il le note à son premier
    balayage (`.base`) et, ensuite, refuse tout balayage venu d'une autre.

    Une suite de tests démarrée sur SA base, mais sur le magasin du poste, ne
    voyait citée aucune racine du poste et les effaçait toutes (21/10/2026 :
    les 15 documents de dev perdus). Pour rebrancher le magasin sur une autre
    base volontairement : supprimer `.base`.
    """
    marque = os.path.join(magasin, _MARQUE_BASE)
    try:
        with open(marque, encoding="utf-8") as f:
            return f.read().strip() == base
    except FileNotFoundError:
        pass
    except OSError:
        return False
    try:
        os.makedirs(magasin, exist_ok=True)
        with open(marque, "w", encoding="utf-8") as f:
            f.write(base)
    except OSError:
        return False
    return True


def identite_base(url: str) -> str:
    """Ce qui désigne une base, sans le mot de passe (qui peut changer)."""
    from sqlalchemy.engine import make_url
    u = make_url(url)
    return f"{u.get_backend_name()}://{u.host or ''}:{u.port or ''}/{u.database or ''}"


def _elaguer_dossiers_vides(racine: str) -> None:
    for dossier, _, _ in sorted(os.walk(racine), key=lambda t: -len(t[0])):
        try:
            os.rmdir(dossier)               # lève si non vide : il reste
        except OSError:
            pass


def limiter_apercus(max_octets: int = PREVIEW_CACHE_MAX_BYTES,
                    dossier: str = PREVIEW_CACHE_DIR,
                    orphelins_apres: float = 3600.0) -> int:
    """Borne un dossier de cache : efface les fichiers les moins récemment servis.

    Sert aux aperçus Office (`_previews`, conversions LibreOffice) et aux pages
    filigranées (`_filigranes`). Un fichier effacé se refait à la prochaine
    demande : on perd du temps, jamais de donnée. Renvoie le nombre de fichiers
    effacés.

    `<empreinte>.pdf` a pour compagnon `<empreinte>.pages/` (l'original servi
    page par page) : compté et effacé avec lui. Un dossier de pages sans PDF
    (conversion abandonnée) est effacé au bout de `orphelins_apres` secondes ;
    plus tôt, sa conversion peut encore être en cours.
    """
    import shutil
    import time
    try:
        noms = os.listdir(dossier)
    except OSError:
        return 0

    def taille_dossier(d: str) -> int:
        total = 0
        for n in os.listdir(d):
            try:
                total += os.stat(os.path.join(d, n)).st_size
            except OSError:
                pass
        return total

    fichiers = []
    for n in noms:
        p = os.path.join(dossier, n)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if os.path.isfile(p):
            taille = st.st_size
            compagnon = os.path.splitext(p)[0] + ".pages" if n.endswith(".pdf") else None
            if compagnon and os.path.isdir(compagnon):
                try:
                    taille += taille_dossier(compagnon)
                except OSError:
                    pass
            else:
                compagnon = None
            fichiers.append((st.st_mtime, taille, p, compagnon))
        elif n.endswith(".pages") and os.path.isdir(p):
            if (not os.path.isfile(p[:-len(".pages")] + ".pdf")
                    and time.time() - st.st_mtime > orphelins_apres):
                shutil.rmtree(p, ignore_errors=True)
    total = sum(t for _, t, _, _ in fichiers)
    efface = 0
    for _, taille, p, compagnon in sorted(fichiers):    # plus ancien d'abord
        if total <= max_octets:
            break
        try:
            os.remove(p)
            total -= taille
            efface += 1
        except OSError:
            continue
        if compagnon:
            shutil.rmtree(compagnon, ignore_errors=True)
    return efface


async def balayer_au_demarrage() -> None:
    """Point d'entrée du lifespan. Ne lève JAMAIS : un ménage n'empêche pas de
    démarrer. Sans la liste des références (base injoignable), on n'efface
    AUCUNE racine : ne pas savoir qui tient à un fichier n'autorise pas à
    l'effacer."""
    import asyncio
    # Le cache du filigrane ne tient à aucune ligne de la base : sa borne passe
    # AVANT les arrêts ci-dessous (base injoignable, magasin d'une autre base).
    try:
        from app.services.trial_preview import borner
        if n := await asyncio.to_thread(borner):
            logger.info(f"Cache du filigrane : {n} page(s) effacée(s) (plafond).")
    except Exception as e:
        logger.warning(f"Borne du cache du filigrane impossible : {e}")
    try:
        from sqlalchemy import select
        from app.config import DATABASE_URL
        from app.core.database import async_session
        from app.models import Document
        from app.services.jobs import STATUTS_REPRENABLES
        from app.services import render_cache
        if not magasin_appartient_a(identite_base(DATABASE_URL)):
            logger.warning(
                "Ménage du magasin ignoré : il appartient à une autre base "
                f"(cf. {os.path.join(TRANSLATIONS_DIR, _MARQUE_BASE)})."
            )
            return
        async with async_session() as db:
            lignes = (await db.execute(
                select(Document.original_path, Document.translated_path)
            )).all()
            # Un document arrêté (interrompu, en pause, annulé) n'a pas de
            # `translated_path` : sans
            # ceci, ses pages traduites (et payées) partiraient au bout du
            # délai de grâce, et la reprise les ferait payer une seconde fois.
            interrompus = (await db.execute(
                select(Document).where(Document.status.in_(STATUTS_REPRENABLES))
            )).scalars().all()
        from app.services.documents import chemin_traduction_du_document
        refs = {p for ligne in lignes for p in ligne if p}
        refs |= {p for d in interrompus if (p := chemin_traduction_du_document(d))}
        compte = await asyncio.to_thread(balayer_magasin, refs,
                                         render_cache.versions_rendu())
        apercus = await asyncio.to_thread(limiter_apercus)
    except Exception as e:
        logger.warning(f"Ménage du magasin impossible : {e}")
        return
    if compte["octets"] or apercus:
        logger.info(
            f"Magasin : {compte['racines']} dossier(s) orphelin(s), "
            f"{compte['sorties_job']} sortie(s) de job, {compte['rendus']} "
            f"rendu(s) périmé(s), {compte['traductions']} traduction(s) "
            f"orpheline(s), {apercus} aperçu(s) — "
            f"{compte['octets'] / 1e6:.1f} Mo libérés.")


DISQUE_PLEIN = ("Le service est momentanément saturé : les nouveaux documents ne "
                "peuvent pas être enregistrés. Vos documents restent accessibles. "
                "Réessayez plus tard.")


def disque_insuffisant(minimum_mo: int | None = None,
                       magasin: str = TRANSLATIONS_DIR) -> int | None:
    """Mo libres si le disque du magasin est sous le seuil, sinon None (seuil
    absent, ou espace illisible : on ne bloque rien sur une mesure ratée)."""
    minimum_mo = DISQUE_LIBRE_MIN_MO if minimum_mo is None else minimum_mo
    if not minimum_mo:
        return None
    try:
        libre_mo = shutil.disk_usage(magasin).free // (1024 * 1024)
    except OSError:
        return None
    return libre_mo if libre_mo < minimum_mo else None


async def refuser_si_disque_plein() -> None:
    """Avant d'enregistrer un nouveau fichier : 507 si le disque est presque
    plein, et alerte critique aux admins (une par heure au plus, le journal
    regroupe les occurrences)."""
    from fastapi import HTTPException
    from fastapi.concurrency import run_in_threadpool
    libre = await run_in_threadpool(disque_insuffisant)
    if libre is None:
        return
    logger.warning("Disque presque plein : %d Mo libres, nouveaux envois refusés", libre)
    from app.services.error_log import log_error
    await log_error("backend", "Disque presque plein : nouveaux envois refusés",
                    level="critical", location="stockage",
                    context={"libre_mo": libre, "minimum_mo": DISQUE_LIBRE_MIN_MO})
    raise HTTPException(status_code=507, detail=DISQUE_PLEIN)
