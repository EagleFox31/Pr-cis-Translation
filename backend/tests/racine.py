"""Met `backend/` sur le chemin d'import.

Chaque suite est un SCRIPT autonome (`python backend/tests/test_x.py`), pas un
module de paquet : Python ajoute alors `backend/tests/` au chemin, jamais
`backend/`. Sans cette ligne, `import app` ou `import engines` echoue.

Importer ce module suffit -- l'effet a lieu au chargement :

    import racine  # noqa: F401
"""
import os
import sys

_BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

# Les suites montent l'application des dizaines de fois : une banniere par
# montage noierait leur sortie, et c'est cette sortie qu'on lit pour savoir ce
# qui a echoue.
os.environ.setdefault("PRECIS_NO_BANNER", "1")

# Aucune suite ne télécharge de police ni ne dépend des polices installées sur
# la machine : le rendu doit être le même partout. Cache des polices vide.
os.environ.setdefault("PRECIS_FONT_DOWNLOAD", "0")
os.environ.setdefault("PRECIS_FONT_SYSTEM", "0")
# Ni le catalogue pré-chargé sur ce poste : il varie d'une machine à l'autre.
os.environ.setdefault("PRECIS_FONT_CATALOGUE", "0")
# Ni le cache des images de l'extension : une image déjà vue d'une suite à
# l'autre changerait le résultat (test_cache_images l'active dans un dossier temporaire).
os.environ.setdefault("PRECIS_CACHE_IMAGES", "0")
# Ni le cache des pages filigranées : chaque suite doit refaire le filigrane
# qu'elle contrôle (test_cache_filigrane l'active dans un dossier temporaire).
os.environ.setdefault("PRECIS_CACHE_FILIGRANE", "0")
if "PRECIS_FONTS_CACHE" not in os.environ:
    import atexit
    import shutil
    import tempfile
    _cache_polices = tempfile.mkdtemp(prefix="polices_test_")
    os.environ["PRECIS_FONTS_CACHE"] = _cache_polices
    atexit.register(shutil.rmtree, _cache_polices, ignore_errors=True)


def requete_test(adresse: str = "203.0.113.7"):
    """Vraie `Request` Starlette minimale, pour appeler une route directement."""
    from starlette.requests import Request
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [],
                    "client": (adresse, 50000)})


def compte_ancien():
    """Date de création assez ancienne pour ne pas déclencher le garde « compte neuf »."""
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone.utc) - timedelta(days=3)


async def lu(rep):
    """Rend la réponse avec son corps lu, qu'elle soit entière ou en flux
    (lot 4, M2 : un fichier posé sur le disque part en flux, sans `.body`)."""
    if not hasattr(rep, "body") and hasattr(rep, "body_iterator"):
        rep.body = b"".join([c if isinstance(c, bytes) else c.encode()
                             async for c in rep.body_iterator])
    return rep
