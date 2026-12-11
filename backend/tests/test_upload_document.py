"""Dépôt à partir d'un document de la bibliothèque (docs/etude-lancement-traduction-unique.md).

« Relancer » et « Traduire à nouveau » ne renvoient plus l'original : le serveur
en fait un dépôt (`upload_id`). On vérifie :
  • le propriétaire obtient un dépôt qui relit exactement les octets de l'original ;
  • l'original du document reste intact ;
  • un autre compte, ou un document inconnu, reçoit 404 ;
  • un original absent du disque répond 410, sans dépôt créé ;
  • sans session : 401.

Exécution :  cd backend && venv/Scripts/python.exe tests/test_upload_document.py
Ne touche pas à la base : la session est simulée.
"""
from __future__ import annotations
import os
import shutil
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import racine  # noqa: F401  -- met backend/ sur le chemin

from fastapi.testclient import TestClient                # noqa: E402

from app import config as cfg                            # noqa: E402
from app import create_app                               # noqa: E402
from app.core.database import get_db                     # noqa: E402
from app.core.security import require_auth               # noqa: E402
from app.services import depots                          # noqa: E402

CLE = {"X-API-Key": cfg.FRONTEND_API_KEY}
CONTENU = b"%PDF-1.4 original de la bibliotheque"


class FausseSession:
    """Session minimale : `get(Document, id)` lit un dictionnaire."""
    def __init__(self, docs):
        self.docs = docs

    async def get(self, _modele, cle):
        return self.docs.get(cle)


def main():
    dossier = tempfile.mkdtemp(prefix="depots-")
    stock = tempfile.mkdtemp(prefix="originaux-")
    original = os.path.join(stock, "rapport.pdf")
    with open(original, "wb") as f:
        f.write(CONTENU)
    docs = {
        "d1": SimpleNamespace(id="d1", user_id=101, original_name="rapport.pdf",
                              original_path=original),
        "d2": SimpleNamespace(id="d2", user_id=101, original_name="perdu.pdf",
                              original_path=os.path.join(stock, "absent.pdf")),
        "d3": SimpleNamespace(id="d3", user_id=101, original_name="vide.pdf",
                              original_path=""),
    }
    compte = {"user": SimpleNamespace(id=101)}
    app = create_app()
    app.dependency_overrides[require_auth] = lambda: compte["user"]
    app.dependency_overrides[get_db] = lambda: FausseSession(docs)
    client = TestClient(app)  # sans `with` : pas de démarrage (base) nécessaire
    try:
        with patch.object(depots, "DOSSIER", dossier):
            # Propriétaire : dépôt relisible, mêmes octets, original intact.
            r = client.post("/api/upload/document/d1", headers=CLE)
            assert r.status_code == 200, r.text
            depot_id = r.json()["upload_id"]
            assert r.json()["taille"] == len(CONTENU)
            assert depots.lire(depot_id, 101) == ("rapport.pdf", CONTENU)
            with open(original, "rb") as f:
                assert f.read() == CONTENU

            # Le dépôt est lisible par la traduction comme un dépôt normal.
            r = client.post("/api/preview/pdf", data={"upload_id": depot_id}, headers=CLE)
            assert r.status_code == 200, r.text

            # Effacer le dépôt (purge) ne détruit pas l'original.
            shutil.rmtree(os.path.join(dossier, depot_id))
            assert os.path.isfile(original)

            # Repli : sans lien dur possible, le fichier est copié.
            with patch("app.api.translate.os.link", side_effect=OSError("pas de lien")):
                r = client.post("/api/upload/document/d1", headers=CLE)
            assert r.status_code == 200, r.text
            assert depots.lire(r.json()["upload_id"], 101) == ("rapport.pdf", CONTENU)

            # Autre compte, document inconnu : 404, aucun dépôt créé.
            avant = set(os.listdir(dossier))
            compte["user"] = SimpleNamespace(id=202)
            r = client.post("/api/upload/document/d1", headers=CLE)
            assert r.status_code == 404, r.text
            compte["user"] = SimpleNamespace(id=101)
            r = client.post("/api/upload/document/inconnu", headers=CLE)
            assert r.status_code == 404, r.text

            # Original absent du disque ou sans chemin : 410, aucun dépôt créé.
            for doc_id in ("d2", "d3"):
                r = client.post(f"/api/upload/document/{doc_id}", headers=CLE)
                assert r.status_code == 410, (doc_id, r.text)
                assert r.json()["detail"] == "Original indisponible."
            assert set(os.listdir(dossier)) == avant

            # Sans clé d'API : refusé.
            r = client.post("/api/upload/document/d1")
            assert r.status_code in (401, 403), r.status_code

            # Sans session : refusé.
            app.dependency_overrides.pop(require_auth)
            r = client.post("/api/upload/document/d1", headers=CLE)
            assert r.status_code == 401, r.text
        print("OK test_upload_document")
    finally:
        shutil.rmtree(dossier, ignore_errors=True)
        shutil.rmtree(stock, ignore_errors=True)


if __name__ == "__main__":
    main()
