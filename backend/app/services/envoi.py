"""Envoi en flux d'un fichier déjà posé sur le disque (lot 4, M2).

Un fichier lu en entier restait en mémoire pendant tout le transfert : un
client lent sur un PDF de 100 Mo gardait ces 100 Mo jusqu'au dernier octet.
Ici, seul le morceau en cours d'envoi est en mémoire.

Pas de `FileResponse` : il répond 206 à une demande partielle, et le `fetch`
du navigateur échouait (ERR_FAILED 206). La réponse est toujours entière, avec
sa longueur annoncée.

Le fichier est ouvert AVANT la réponse : s'il a disparu, l'appelant répond
404 au lieu de couper un envoi commencé. Sous Linux, un fichier ouvert reste
lisible jusqu'au bout même s'il est remplacé ou effacé : la purge d'un cache
ou le remplacement d'un rendu n'attendent jamais la fin d'un téléchargement.

Sous Windows (développement seulement), un fichier ouvert ne peut pas être
remplacé (`os.replace` refusé, même avec le partage « suppression ») : on y
garde la lecture entière d'avant, qui libère le fichier tout de suite.
"""
from __future__ import annotations

import os
import time
from typing import BinaryIO, Iterator

from fastapi.concurrency import run_in_threadpool
from starlette.background import BackgroundTask
from starlette.responses import Response, StreamingResponse

MORCEAU = 64 * 1024
FLUX = os.name != "nt"


def ouvrir(chemin: str) -> BinaryIO:
    """Quelques essais si Windows refuse un instant (remplacement en cours)."""
    for essai in range(20):
        try:
            return open(chemin, "rb")
        except PermissionError:
            if essai == 19:
                raise
            time.sleep(0.05)
    raise AssertionError("inaccessible")


def _lire(chemin: str) -> bytes:
    with ouvrir(chemin) as f:
        return f.read()


def _morceaux(f: BinaryIO, taille: int) -> Iterator[bytes]:
    """Exactement `taille` octets : un fichier qui grandit pendant l'envoi ne
    dépasse jamais la longueur annoncée."""
    try:
        reste = taille
        while reste > 0:
            bloc = f.read(min(MORCEAU, reste))
            if not bloc:
                break
            reste -= len(bloc)
            yield bloc
    finally:
        f.close()


async def envoyer_fichier(chemin: str, media_type: str,
                          headers: dict[str, str] | None = None) -> Response:
    """Réponse en flux. Lève `OSError` (dont `FileNotFoundError`) si le
    fichier ne s'ouvre pas : à l'appelant de choisir la réponse."""
    if not FLUX:
        data = await run_in_threadpool(_lire, chemin)
        return Response(content=data, media_type=media_type, headers=headers)
    f = await run_in_threadpool(ouvrir, chemin)
    try:
        taille = os.fstat(f.fileno()).st_size
    except OSError:
        f.close()
        raise
    entetes = {**(headers or {}), "Content-Length": str(taille)}
    # Le générateur ferme le fichier à la fin ; la tâche de fond le ferme aussi
    # si l'envoi s'arrête avant (client parti). Fermer deux fois est sans effet.
    return StreamingResponse(_morceaux(f, taille), media_type=media_type,
                             headers=entetes, background=BackgroundTask(f.close))
