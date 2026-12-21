"""Fichiers déposés avant la traduction (envoi unique, docs/etude-test-gros-fichier.md).

Le navigateur envoie le fichier UNE fois, dès qu'il est choisi. L'analyse,
l'aperçu de l'original et la traduction le relisent ensuite par son
identifiant au lieu de le renvoyer : un PowerPoint de 20 Mo partait jusqu'à
quatre fois, et ces envois se partageaient la connexion.

Un dépôt n'est lisible que par le compte qui l'a envoyé. Il note les
documents qu'il a servis (celui d'où il vient, puis ceux qu'il a lancés) et
part avec le dernier d'entre eux quand on les supprime
(docs/etude-9.9-depots-suppression.md). Sinon, il est effacé 24 heures après
son envoi, qu'il ait servi ou non.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
import time

from app.config import TRANSLATIONS_DIR, logger

DOSSIER = os.path.join(TRANSLATIONS_DIR, "_depots")
CONSERVATION_S = 24 * 3600
PURGE_TOUS_S = 3600
# Envois en cours d'écriture (`_recu_*`) : jamais touchés tant qu'ils sont
# récents ; un reste d'envoi coupé est effacé au bout d'une heure.
RECU_CONSERVATION_S = 3600
PREFIXE_RECU = "_recu_"
_ID = re.compile(r"^[a-f0-9]{32}$")
_derniere_purge = 0.0
# Les fiches `meta.json` sont relues puis réécrites : sans verrou, deux
# rattachements simultanés perdraient l'un des deux documents.
_verrou_meta = threading.Lock()


def _chemin(depot_id: str) -> str | None:
    return os.path.join(DOSSIER, depot_id) if _ID.match(depot_id or "") else None


def creer(user_id: int, nom: str, flux_vers, documents: list[str] = ()) -> str:
    """Crée le dossier du dépôt ; `flux_vers(chemin)` y écrit le fichier.
    `documents` : document(s) d'où vient le fichier (bibliothèque).
    Retourne l'identifiant. En cas d'échec, rien ne reste sur le disque."""
    purger_parfois()
    depot_id = secrets.token_hex(16)
    dossier = os.path.join(DOSSIER, depot_id)
    os.makedirs(dossier)
    try:
        taille = flux_vers(os.path.join(dossier, "fichier"))
        with open(os.path.join(dossier, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"user_id": user_id, "nom": nom, "taille": taille,
                       "cree": time.time(), "documents": list(documents)},
                      f, ensure_ascii=False)
    except BaseException:
        shutil.rmtree(dossier, ignore_errors=True)
        raise
    return depot_id


def taille(depot_id: str, user_id: int) -> tuple[str, int] | None:
    """(nom, taille en octets) du dépôt, sans le lire ; None dans les mêmes cas
    que `lire`. Sert à estimer la mémoire d'une lecture avant de la faire."""
    dossier = _chemin(depot_id)
    if not dossier:
        return None
    try:
        with open(os.path.join(dossier, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("user_id") != user_id or time.time() - meta.get("cree", 0) > CONSERVATION_S:
            return None
        return meta.get("nom") or "", os.stat(os.path.join(dossier, "fichier")).st_size
    except (OSError, ValueError):
        return None


def _lire_meta(dossier: str) -> dict | None:
    try:
        with open(os.path.join(dossier, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def _ecrire_meta(dossier: str, meta: dict) -> None:
    temp = os.path.join(dossier, "meta.json.tmp")
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    os.replace(temp, os.path.join(dossier, "meta.json"))


def rattacher(depot_id: str, user_id: int, doc_id: str) -> None:
    """Note que le dépôt a lancé `doc_id` : il vivra autant que ce document
    (« Relancer » supprime ensuite l'ancien, et les relances suivantes
    reprennent ce même dépôt)."""
    dossier = _chemin(depot_id)
    if not dossier or not doc_id:
        return
    with _verrou_meta:
        meta = _lire_meta(dossier)
        if meta is None or meta.get("user_id") != user_id:
            return
        documents = list(meta.get("documents") or [])
        if doc_id in documents:
            return
        meta["documents"] = documents + [doc_id]
        try:
            _ecrire_meta(dossier, meta)
        except OSError as e:
            logger.warning(f"Dépôt {depot_id} : rattachement non noté ({e}).")


def oublier_document(user_id: int, doc_id: str) -> int:
    """Document supprimé : le retire de chaque dépôt du compte, et efface les
    dépôts qui ne servent plus aucun document. Retourne le nombre effacé.
    Un dépôt sans document noté (fichier choisi mais jamais lancé) attend la
    purge des 24 heures."""
    if not doc_id:
        return 0
    try:
        noms = os.listdir(DOSSIER)
    except OSError:
        return 0
    n = 0
    for nom in noms:
        dossier = _chemin(nom)
        if not dossier:
            continue
        with _verrou_meta:
            meta = _lire_meta(dossier)
            if (meta is None or meta.get("user_id") != user_id
                    or doc_id not in (meta.get("documents") or [])):
                continue
            restants = [d for d in meta["documents"] if d != doc_id]
            try:
                if restants:
                    meta["documents"] = restants
                    _ecrire_meta(dossier, meta)
                else:
                    shutil.rmtree(dossier)
                    n += 1
            except OSError as e:
                logger.warning(f"Dépôt {nom} : non effacé après suppression ({e}).")
    return n


def fichier(depot_id: str, user_id: int) -> tuple[str, str] | None:
    """(nom, chemin du fichier) du dépôt, sans le lire ; None dans les mêmes
    cas que `lire`. Le fichier d'un dépôt n'est jamais réécrit : on peut le
    lire à la demande pendant toute la requête."""
    dossier = _chemin(depot_id)
    if not dossier:
        return None
    try:
        with open(os.path.join(dossier, "meta.json"), encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("user_id") != user_id or time.time() - meta.get("cree", 0) > CONSERVATION_S:
            return None
        chemin = os.path.join(dossier, "fichier")
        return (meta.get("nom") or "", chemin) if os.path.isfile(chemin) else None
    except (OSError, ValueError):
        return None


def lire(depot_id: str, user_id: int) -> tuple[str, bytes] | None:
    """(nom, contenu) du dépôt, ou None s'il n'existe plus, a expiré ou
    appartient à un autre compte (même réponse : on ne dit pas lequel)."""
    trouve = fichier(depot_id, user_id)
    if trouve is None:
        return None
    try:
        with open(trouve[1], "rb") as f:
            return trouve[0], f.read()
    except OSError:
        return None


def purger(maintenant: float | None = None) -> int:
    """Efface les dépôts de plus de 24 heures (et les restes d'un envoi coupé)."""
    maintenant = maintenant or time.time()
    limite = maintenant - CONSERVATION_S
    n = 0
    try:
        noms = os.listdir(DOSSIER)
    except OSError:
        return 0
    for nom in noms:
        dossier = os.path.join(DOSSIER, nom)
        if nom.startswith(PREFIXE_RECU):
            # Fichier d'un envoi : récent, il est peut-être encore en cours.
            try:
                if os.path.getmtime(dossier) < maintenant - RECU_CONSERVATION_S:
                    os.remove(dossier)
            except OSError:
                pass
            continue
        try:
            if os.path.getmtime(dossier) < limite:
                shutil.rmtree(dossier)
                n += 1
        except OSError:
            pass
    return n


def purger_parfois() -> None:
    global _derniere_purge
    if time.time() - _derniere_purge < PURGE_TOUS_S:
        return
    _derniere_purge = time.time()
    if n := purger():
        logger.info(f"Dépôts : {n} fichier(s) de plus de 24 h effacé(s).")
