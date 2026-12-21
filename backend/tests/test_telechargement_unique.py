"""Téléchargements simultanés d'un même document : UN seul rendu (docs/etude-ergonomie-actions.md, E6/C4).

Deux clics, deux onglets, ou un clic et un second appareil : sans partage, le
serveur reconstruisait le fichier autant de fois qu'il y avait de requêtes
(285 pages = plusieurs minutes de calcul pour chacune). On vérifie :
  • trois requêtes simultanées pour le même document : un seul rendu, trois
    réponses identiques ;
  • deux documents différents en même temps : deux rendus, sans attente croisée ;
  • un rendu qui échoue : tous les appelants simultanés reçoivent l'erreur, et
    l'échec n'est pas retenu — l'appel suivant refait un rendu.

Exécution :  cd backend && venv/Scripts/python.exe tests/test_telechargement_unique.py
Ne touche pas à la base : la session est simulée, le moteur de rendu est remplacé.
"""
from __future__ import annotations
import os
import shutil
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import racine  # noqa: F401  -- met backend/ sur le chemin

from fastapi.testclient import TestClient                # noqa: E402

from app import config as cfg                            # noqa: E402
from app import create_app                               # noqa: E402
from app.api import documents as appmod                 # noqa: E402
from app.core.database import get_db                     # noqa: E402
from app.core.security import require_auth               # noqa: E402
from app.services import render_cache                    # noqa: E402

CLE = {"X-API-Key": cfg.FRONTEND_API_KEY}
DUREE_RENDU = 0.8       # assez long pour que les requêtes se chevauchent


class FausseSession:
    """Session minimale : `get(Document, id)` lit un dictionnaire."""
    def __init__(self, docs):
        self.docs = docs

    async def get(self, _modele, cle):
        return self.docs.get(cle)


class Rendeur:
    """Remplace le moteur de rendu : compte les appels, prend son temps."""
    def __init__(self):
        self.appels: list[str] = []
        self.verrou = threading.Lock()
        self.echec = False

    def __call__(self, original, trad, ext, lang, only_pages=None, selection=None):
        with self.verrou:
            self.appels.append(trad)
            n = len(self.appels)
        time.sleep(DUREE_RENDU)
        if self.echec:
            raise RuntimeError("rendu impossible")
        return f"%PDF-1.4 rendu {os.path.basename(trad)} #{n}".encode()


def telecharger_ensemble(client, doc_ids: list[str]):
    """Une requête par identifiant, toutes lancées au même instant. Un seul
    client, donc une seule boucle d'événements, comme sous uvicorn : le partage
    de rendu (`une_fois`) repose sur des objets asyncio liés à cette boucle."""
    reponses: list = [None] * len(doc_ids)
    depart = threading.Barrier(len(doc_ids))

    def appel(i: int, doc_id: str):
        depart.wait()
        reponses[i] = client.get(f"/api/documents/{doc_id}/download", headers=CLE)

    fils = [threading.Thread(target=appel, args=(i, d)) for i, d in enumerate(doc_ids)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    return reponses


def main():
    stock = tempfile.mkdtemp(prefix="dl-unique-")
    docs = {}
    for nom in ("a", "b"):
        original = os.path.join(stock, f"{nom}.pdf")
        trad = os.path.join(stock, f"{nom}.json")
        with open(original, "wb") as f:
            f.write(b"%PDF-1.4 original " + nom.encode())
        with open(trad, "w", encoding="utf-8") as f:
            f.write("{}")
        docs[nom] = SimpleNamespace(
            id=nom, user_id=101, original_name=f"{nom}.pdf", original_path=original,
            translated_path=trad, status="done", paid=True, pages_libres=0,
            page_count=3, target_lang="fr", reglages="{}", created_at=None)

    rendeur = Rendeur()
    app = create_app()
    app.dependency_overrides[require_auth] = lambda: SimpleNamespace(id=101, plan="free")
    app.dependency_overrides[get_db] = lambda: FausseSession(docs)
    try:
        # Le cache de rendu est neutralisé : il masquerait le partage (le
        # second appel le lirait) et fausserait « l'appel suivant refait un rendu ».
        with patch.object(appmod, "render_translation_bytes", rendeur), \
                patch.object(render_cache, "cache_valid", lambda *_a, **_k: None), \
                patch.object(render_cache, "store_render", lambda *a, **k: None), \
                TestClient(app) as client:

            # 1. Trois demandes simultanées, même document : un seul rendu.
            rep = telecharger_ensemble(client, ["a", "a", "a"])
            assert [r.status_code for r in rep] == [200, 200, 200], [r.text for r in rep]
            assert len(rendeur.appels) == 1, f"{len(rendeur.appels)} rendus au lieu d'un"
            assert len({r.content for r in rep}) == 1, "contenus différents"
            assert len({r.headers["content-disposition"] for r in rep}) == 1
            assert rep[0].content.startswith(b"%PDF-1.4 rendu a.json")
            print("OK   3 demandes simultanées -> 1 rendu, réponses identiques")

            # 2. Deux documents différents : deux rendus, et chacun a le sien.
            rendeur.appels.clear()
            debut = time.monotonic()
            rep = telecharger_ensemble(client, ["a", "b"])
            duree = time.monotonic() - debut
            assert [r.status_code for r in rep] == [200, 200]
            assert sorted(os.path.basename(t) for t in rendeur.appels) == ["a.json", "b.json"]
            assert b"a.json" in rep[0].content and b"b.json" in rep[1].content
            assert duree < DUREE_RENDU * 1.9, f"rendus sérialisés ({duree:.1f} s)"
            print("OK   2 documents différents -> 2 rendus en parallèle")

            # 3. Rendu en échec : tous les appelants simultanés reçoivent l'erreur…
            rendeur.appels.clear()
            rendeur.echec = True
            rep = telecharger_ensemble(client, ["a", "a", "a"])
            assert [r.status_code for r in rep] == [500, 500, 500], [r.status_code for r in rep]
            assert len(rendeur.appels) == 1, f"{len(rendeur.appels)} rendus pour un échec partagé"
            # … et l'échec n'est pas retenu : l'appel suivant refait un rendu.
            rendeur.echec = False
            rep = telecharger_ensemble(client, ["a"])
            assert rep[0].status_code == 200, rep[0].text
            assert len(rendeur.appels) == 2, "l'appel suivant n'a pas refait de rendu"
            print("OK   rendu en échec -> erreur pour tous, appel suivant refait un rendu")

            # 4. Appel isolé inchangé : un rendu, réponse normale.
            rendeur.appels.clear()
            rep = telecharger_ensemble(client, ["b"])
            assert rep[0].status_code == 200 and len(rendeur.appels) == 1
            print("OK   appel isolé inchangé")
        print("OK test_telechargement_unique")
    finally:
        shutil.rmtree(stock, ignore_errors=True)


if __name__ == "__main__":
    main()
