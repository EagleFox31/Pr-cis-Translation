"""Limitation de debit et cle d'API du frontend.

Isole dans son propre module parce que TOUTES les routes en dependent : le
laisser dans la fabrique d'application obligeait chaque routeur a importer
l'application elle-meme -- exactement le cycle qu'on cherche a eviter.

`limiter` vaut None si slowapi n'est pas installe : `rate_limit_decorator`
rend alors un decorateur neutre, et rien d'autre ne change.
"""
from __future__ import annotations

import logging
import math
import time

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.config import FRONTEND_API_KEY, note


try:
    from slowapi import Limiter
    from slowapi.util import get_remote_address
    # Un compteur par route, pas par adresse : avec la clé par URL, chaque
    # document ou travail avait son propre compteur, et changer d'identifiant
    # suffisait à multiplier le quota.
    # Compteurs en mémoire du processus : valables tant que le service tourne
    # en un seul processus (cas actuel). Avec plusieurs workers, chacun aurait
    # ses compteurs et la limite réelle serait multipliée d'autant ; il
    # faudrait alors un stockage partagé (storage_uri Redis).
    limiter = Limiter(key_func=get_remote_address, key_style="endpoint")
except ImportError:
    limiter = None
    note(logging.WARNING, "Slowapi absent : limitation de débit désactivée.")

def rate_limit_decorator(limit_str: str):
    if limiter:
        return limiter.limit(limit_str)
    return lambda f: f


def cle_compte_ou_ip(request: Request) -> str:
    """Le compte si la requête porte un jeton valide, sinon l'adresse IP.

    Par compte : plusieurs personnes derrière une même adresse (bureau, NAT
    d'opérateur) ne se gênent pas. Un jeton invalide ou expiré retombe sur
    l'adresse, que la route refusera de toute façon.
    """
    entete = request.headers.get("authorization") or ""
    if entete[:7].lower() == "bearer ":
        from app.core.security import verify_access_token  # import tardif : pas de cycle
        try:
            sub = verify_access_token(entete[7:].strip()).get("sub")
        except Exception:
            sub = None
        if sub:
            return f"u:{sub}"
    return "ip:" + get_remote_address(request)


def limite(valeur: str | None):
    """Limite réglable par variable d'environnement : None = aucune limite."""
    if not valeur or not limiter:
        return lambda f: f
    return limiter.limit(valeur, key_func=cle_compte_ou_ip)


def refus_trop_de_requetes(request: Request, exc) -> JSONResponse:
    """429 lisible par le site : un code stable et le délai d'attente en secondes."""
    attente = 60
    courante = getattr(request.state, "view_rate_limit", None)
    if limiter is not None and courante is not None:
        try:
            fin = limiter.limiter.get_window_stats(courante[0], *courante[1])[0]
            attente = max(1, math.ceil(fin - time.time()))
        except Exception:
            pass
    return JSONResponse({"detail": "trop_de_requetes"}, status_code=429,
                        headers={"Retry-After": str(attente)})


def verify_api_key(x_api_key: str = None):
    if not x_api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing X-API-Key header")
    if x_api_key != FRONTEND_API_KEY:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid X-API-Key")
