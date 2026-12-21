"""Dépôts effacés avec le dernier document qu'ils servent (docs/etude-9.9-depots-suppression.md).

Un dépôt fait depuis la bibliothèque tient l'original par un lien dur : supprimer
le document doit l'effacer, sauf s'il a lancé un autre document encore présent
(« Relancer » supprime l'ancien puis les relances reprennent le même dépôt).
On vérifie :
  • `oublier_document` efface un dépôt dont c'était le seul document ;
  • un dépôt rattaché à un second document survit, puis part avec lui ;
  • un dépôt d'un autre compte, sans document ou à fiche illisible n'est pas touché ;
  • `rattacher` ignore un autre compte et ne double pas un document ;
  • DELETE /api/documents/{id} et la purge des aperçus libres effacent le dépôt.

Exécution :  cd backend && venv/Scripts/python.exe tests/test_depots_suppression.py
Ne touche pas à la base : la session est simulée.
"""
from __future__ import annotations
import asyncio
import json
import os
import shutil
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

import racine  # noqa: F401  -- met backend/ sur le chemin

from fastapi.testclient import TestClient                # noqa: E402

from app import create_app                               # noqa: E402
from app.core.database import get_db                     # noqa: E402
from app.core.security import require_auth               # noqa: E402
from app.services import depots, purge_libres            # noqa: E402

CONTENU = b"%PDF-1.4 original"


def _deposer(user_id, documents=()):
    def ecrire(chemin):
        with open(chemin, "wb") as f:
            f.write(CONTENU)
        return len(CONTENU)
    return depots.creer(user_id, "rapport.pdf", ecrire, list(documents))


def _existe(depot_id):
    return os.path.isdir(os.path.join(depots.DOSSIER, depot_id))


class FausseSession:
    def __init__(self, docs, users):
        self.docs, self.users = docs, users

    async def get(self, modele, cle):
        return (self.users if modele.__name__ == "User" else self.docs).get(cle)

    async def delete(self, doc):
        self.docs.pop(doc.id, None)

    async def commit(self):
        pass


def controles_unitaires():
    # Seul document : effacé.
    a = _deposer(101, ["A"])
    assert depots.oublier_document(101, "A") == 1 and not _existe(a)

    # Rattaché à B (« Relancer ») : survit à A, lisible, puis part avec B.
    a = _deposer(101, ["A"])
    depots.rattacher(a, 101, "B")
    depots.rattacher(a, 101, "B")
    depots.rattacher(a, 202, "C")                  # autre compte : ignoré
    with open(os.path.join(depots.DOSSIER, a, "meta.json"), encoding="utf-8") as f:
        assert json.load(f)["documents"] == ["A", "B"]
    assert depots.oublier_document(101, "A") == 0
    assert depots.lire(a, 101) == ("rapport.pdf", CONTENU)
    assert depots.oublier_document(101, "B") == 1 and not _existe(a)

    # Fichier choisi à l'écran puis lancé : part avec son document.
    e = _deposer(101)
    depots.rattacher(e, 101, "D")
    assert depots.oublier_document(101, "D") == 1 and not _existe(e)

    # Non touchés : autre compte, dépôt jamais lancé, fiche illisible.
    autre = _deposer(202, ["A"])
    libre = _deposer(101)
    abime = _deposer(101, ["A"])
    with open(os.path.join(depots.DOSSIER, abime, "meta.json"), "w") as f:
        f.write("{pas du json")
    assert depots.oublier_document(101, "A") == 0
    assert _existe(autre) and _existe(libre) and _existe(abime)
    assert depots.oublier_document(101, "") == 0
    # Identifiants douteux : jamais suivis.
    depots.rattacher("../x", 101, "A")
    print("  unitaires : OK")


def controle_route_suppression(stock):
    original = os.path.join(stock, "a.pdf")
    with open(original, "wb") as f:
        f.write(CONTENU)
    user = SimpleNamespace(id=101, storage_used=10)
    docs = {"A": SimpleNamespace(id="A", user_id=101, storage_charged=0, original_path=original)}
    app = create_app()
    app.dependency_overrides[require_auth] = lambda: user
    app.dependency_overrides[get_db] = lambda: FausseSession(docs, {})
    client = TestClient(app)
    garde = _deposer(101, ["A", "B"])
    a = _deposer(101, ["A"])

    async def aucune_racine(_db, _p):
        return None
    with patch("app.api.documents._racine_orpheline", aucune_racine):
        r = client.delete("/api/documents/A")
    assert r.status_code == 200, r.text
    assert not _existe(a) and _existe(garde)
    print("  DELETE /api/documents : OK")


def controle_purge_libres():
    doc = SimpleNamespace(id="L", user_id=101, storage_charged=0, original_path="")
    db = FausseSession({"L": doc}, {101: SimpleNamespace(storage_used=0)})
    d = _deposer(101, ["L"])

    async def aucune_racine(_db, _p):
        return None
    with patch("app.api.documents._racine_orpheline", aucune_racine):
        asyncio.run(purge_libres._supprimer(db, doc))
    assert not _existe(d)
    print("  purge des aperçus libres : OK")


def main():
    dossier = tempfile.mkdtemp(prefix="depots-")
    stock = tempfile.mkdtemp(prefix="originaux-")
    try:
        with patch.object(depots, "DOSSIER", dossier):
            controles_unitaires()
            controle_route_suppression(stock)
            controle_purge_libres()
        print("OK test_depots_suppression")
    finally:
        shutil.rmtree(dossier, ignore_errors=True)
        shutil.rmtree(stock, ignore_errors=True)


if __name__ == "__main__":
    main()
