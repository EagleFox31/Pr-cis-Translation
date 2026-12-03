"""Réponse d'une page d'aperçu (PDF d'une page), revalidable par le navigateur.

Une page servie peut changer (la passe de cohérence la refait, le filigrane
s'ajoute ou disparaît) : pas de cache sans revalidation. Mais une réouverture
de l'aperçu n'a pas à retélécharger les pages inchangées : `ETag` (empreinte
du contenu) et `Cache-Control: private, no-cache`, le navigateur redemande
avec `If-None-Match` et reçoit un 304 sans corps si rien n'a changé.

À appeler APRÈS les contrôles d'accès : un 304 confirme que le demandeur a
le droit de lire la page.

Les pages restent dans le cache disque du navigateur : la déconnexion le vide
(`Clear-Site-Data`, `api/auth.py`). Une session simplement expirée le laisse."""
from __future__ import annotations

import hashlib

from fastapi import Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response

CACHE_PAGE = "private, no-cache"


def etag_de(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


def _correspond(si_aucun: str | None, etag: str) -> bool:
    """`If-None-Match` désigne-t-il `etag` ? Comparaison faible (RFC 9110
    13.1.2) : un proxy qui compresse rend l'étiquette faible (`W/`)."""
    if not si_aucun:
        return False
    for e in si_aucun.split(","):
        e = e.strip()
        if e == "*":
            return True
        if e.startswith("W/"):
            e = e[2:]
        if e == etag:
            return True
    return False


async def reponse_page_pdf(request: Request, data: bytes) -> Response:
    etag = await run_in_threadpool(etag_de, data)   # pages filigranées : quelques Mo
    entetes = {"Cache-Control": CACHE_PAGE, "ETag": etag}
    if _correspond(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=entetes)
    return Response(content=data, media_type="application/pdf", headers=entetes)
