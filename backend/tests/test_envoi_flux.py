"""Envoi en flux d'un fichier posé sur le disque (étude lot 4, M2).

  • contenu identique, longueur annoncée, jamais de 206 même si on le demande ;
  • aucun morceau ne dépasse 64 Kio ;
  • un fichier absent lève FileNotFoundError avant toute réponse ;
  • sous Windows (lecture entière), le fichier est libre dès la réponse prête ;
  • un fichier qui grandit pendant l'envoi ne dépasse pas la longueur annoncée.

Exécution :  backend/venv/Scripts/python.exe -X utf8 backend/tests/test_envoi_flux.py
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile

import racine  # noqa: F401  -- met backend/ sur le chemin

from fastapi import FastAPI                               # noqa: E402
from fastapi.testclient import TestClient                 # noqa: E402

from app.services import envoi                            # noqa: E402

CONTENU = os.urandom(envoi.MORCEAU * 5 + 123)


def _ecrire(chemin: str, data: bytes) -> None:
    with open(chemin, "wb") as f:
        f.write(data)


def test_reponse_entiere(d: str) -> None:
    chemin = os.path.join(d, "a.pdf")
    _ecrire(chemin, CONTENU)
    app = FastAPI()

    @app.get("/f")
    async def f():
        return await envoi.envoyer_fichier(chemin, "application/pdf", {"X-Render": "full"})

    vrai = envoi.FLUX
    try:
        for flux in (True, False):
            envoi.FLUX = flux
            with TestClient(app) as c:
                for entetes in ({}, {"Range": "bytes=0-99"}):
                    r = c.get("/f", headers=entetes)
                    assert r.status_code == 200, r.status_code
                    assert r.content == CONTENU
                    assert r.headers["content-length"] == str(len(CONTENU))
                    assert r.headers["x-render"] == "full"
                    assert "accept-ranges" not in r.headers
                    assert r.headers["content-type"] == "application/pdf"
    finally:
        envoi.FLUX = vrai


def test_morceaux_bornes(d: str) -> None:
    chemin = os.path.join(d, "b")
    _ecrire(chemin, CONTENU)
    blocs = list(envoi._morceaux(envoi.ouvrir(chemin), len(CONTENU)))
    assert max(len(b) for b in blocs) <= envoi.MORCEAU
    assert b"".join(blocs) == CONTENU


def test_absent(d: str) -> None:
    try:
        asyncio.run(envoi.envoyer_fichier(os.path.join(d, "absent"), "application/pdf"))
    except FileNotFoundError:
        return
    raise AssertionError("aucune erreur pour un fichier absent")


def test_windows_fichier_libre(d: str) -> None:
    chemin, neuf = os.path.join(d, "c"), os.path.join(d, "c.tmp")
    _ecrire(chemin, CONTENU)
    vrai = envoi.FLUX
    envoi.FLUX = False
    try:
        r = asyncio.run(envoi.envoyer_fichier(chemin, "application/pdf"))
    finally:
        envoi.FLUX = vrai
    _ecrire(neuf, b"autre")
    os.replace(neuf, chemin)
    os.remove(chemin)
    assert r.body == CONTENU


def test_fichier_qui_grandit(d: str) -> None:
    chemin = os.path.join(d, "e")
    _ecrire(chemin, CONTENU)
    f = envoi.ouvrir(chemin)
    taille = os.fstat(f.fileno()).st_size
    with open(chemin, "ab") as g:
        g.write(b"x" * 1000)
    assert b"".join(envoi._morceaux(f, taille)) == CONTENU


def run() -> bool:
    ok = True
    print("Envoi en flux (M2)")
    for nom, f in [("réponse entière, longueur, jamais de 206", test_reponse_entiere),
                   ("morceaux de 64 Kio au plus", test_morceaux_bornes),
                   ("fichier absent : erreur avant la réponse", test_absent),
                   ("lecture entière : fichier libre aussitôt", test_windows_fichier_libre),
                   ("fichier qui grandit : longueur tenue", test_fichier_qui_grandit)]:
        d = tempfile.mkdtemp(prefix="envoi_flux_test_")
        try:
            f(d)
            print(f"  OK     {nom}")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  ÉCHEC  {nom}   [{type(e).__name__}: {e}]")
        finally:
            shutil.rmtree(d, ignore_errors=True)
    return ok


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
