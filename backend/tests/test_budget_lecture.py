"""Budget des lectures de fichiers reçus (lot 3, option 3.6 A).

Une lecture retient taille × facteur du format le temps de la requête, réponse
envoyée comprise. Au-delà de LECTURES_MAX_MO, elle attend puis renonce (503
`service_sature` + Retry-After). Une lecture seule passe toujours. Avant
d'attendre, la requête rend sa connexion à la base (commit).
"""
import asyncio
import json
import os
import shutil
import tempfile
import time
import unittest

import racine  # noqa: F401
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app import RendreLectures
from app.api.translate import _fichier_recu
from app.services import depots, memoire

MO = memoire.MO


class Utilisateur:
    def __init__(self, uid):
        self.id = uid


class Base:
    def __init__(self):
        self.commits = 0

    async def commit(self):
        self.commits += 1


def deposer(dossier, depot_id, user_id, taille, nom="doc.pdf", cree=None):
    chemin = os.path.join(dossier, depot_id)
    os.makedirs(chemin)
    with open(os.path.join(chemin, "fichier"), "wb") as f:
        f.write(b"x" * taille)
    with open(os.path.join(chemin, "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"user_id": user_id, "nom": nom, "taille": taille,
                   "cree": time.time() if cree is None else cree}, f)


class Commun(unittest.TestCase):
    def setUp(self):
        self.max_mo, self.attente = memoire.LECTURES_MAX_MO, memoire.LECTURES_ATTENTE_MAX_S
        self.reserve_avant = memoire.reserve()
        memoire.lectures.en_cours = memoire.lectures.nombre = 0
        self.dossier = tempfile.mkdtemp()
        self.dossier_avant, depots.DOSSIER = depots.DOSSIER, self.dossier

    def tearDown(self):
        memoire.LECTURES_MAX_MO, memoire.LECTURES_ATTENTE_MAX_S = self.max_mo, self.attente
        depots.DOSSIER = self.dossier_avant
        shutil.rmtree(self.dossier, ignore_errors=True)
        self.assertEqual(memoire.lectures.en_cours, 0, "budget retenu après le test")
        self.assertEqual(memoire.lectures.nombre, 0)
        self.assertEqual(memoire.reserve(), self.reserve_avant)


class Budget(Commun):
    def test_facteur_par_format(self):
        self.assertEqual(memoire.besoin_lecture("a.pdf", 10), 20)
        self.assertEqual(memoire.besoin_lecture("a.TXT", 10), 20)
        self.assertEqual(memoire.besoin_lecture("a.pptx", 10), 40)
        self.assertEqual(memoire.besoin_lecture("sans_extension", 10), 40)

    def test_lecture_seule_toujours_admise(self):
        memoire.LECTURES_MAX_MO = 1
        rendre = asyncio.run(memoire.lectures.prendre(500 * MO, max_s=0))
        self.assertEqual(memoire.lectures.nombre, 1)
        rendre()
        rendre()  # second appel sans effet

    def test_attend_puis_entre_quand_la_place_se_libere(self):
        memoire.LECTURES_MAX_MO = 10

        async def scenario():
            premier = await memoire.lectures.prendre(8 * MO)
            appels = []
            asyncio.get_running_loop().call_later(0.3, premier)
            debut = time.monotonic()
            second = await memoire.lectures.prendre(8 * MO, avant_attente=lambda: appels.append(1),
                                                     max_s=5)
            duree = time.monotonic() - debut
            second()
            return appels, duree

        appels, duree = asyncio.run(scenario())
        self.assertEqual(appels, [1], "la connexion doit être rendue une fois avant d'attendre")
        self.assertGreaterEqual(duree, 0.3)

    def test_503_apres_le_delai_sans_rien_retenir(self):
        memoire.LECTURES_MAX_MO = 10

        async def scenario():
            premier = await memoire.lectures.prendre(8 * MO)
            try:
                with self.assertRaises(memoire.SaturationLecture) as e:
                    await memoire.lectures.prendre(8 * MO, max_s=0.6)
                self.assertEqual(e.exception.attente, 1)
                self.assertEqual(memoire.lectures.nombre, 1)
            finally:
                premier()

        asyncio.run(scenario())

    def test_pas_d_attente_sans_commit(self):
        appels = []
        rendre = asyncio.run(memoire.lectures.prendre(MO, avant_attente=lambda: appels.append(1)))
        rendre()
        self.assertEqual(appels, [], "aucun commit si la lecture entre tout de suite")


class TailleDepot(Commun):
    def test_proprietaire_et_expiration(self):
        a, b, c = "a" * 32, "b" * 32, "c" * 32
        deposer(self.dossier, a, 1, 1234, nom="x.pptx")
        deposer(self.dossier, b, 1, 10, cree=time.time() - depots.CONSERVATION_S - 5)
        self.assertEqual(depots.taille(a, 1), ("x.pptx", 1234))
        self.assertIsNone(depots.taille(a, 2), "autre compte")
        self.assertIsNone(depots.taille(b, 1), "expiré")
        self.assertIsNone(depots.taille(c, 1), "inconnu")
        self.assertIsNone(depots.taille("../etc", 1), "identifiant invalide")


def appli(base, pendant=None):
    """Appli minimale montée comme la vraie : middleware de libération, plus un
    middleware « http » (comme le journal des requêtes) entre lui et la route."""
    app = FastAPI()

    @app.middleware("http")
    async def journal(request: Request, call_next):
        return await call_next(request)

    app.add_middleware(RendreLectures)

    @app.post("/lire/{depot_id}")
    async def lire(depot_id: str, request: Request):
        nom, contenu = await _fichier_recu(None, depot_id, Utilisateur(1), request, base)
        if pendant is not None:
            pendant.append(memoire.lectures.nombre)
        if nom == "boum.pdf":
            raise RuntimeError("erreur après lecture")
        return {"nom": nom, "taille": len(contenu)}

    return TestClient(app, raise_server_exceptions=False)


class Routes(Commun):
    def test_budget_tenu_pendant_la_requete_puis_rendu(self):
        deposer(self.dossier, "a" * 32, 1, 2048)
        pendant = []
        r = appli(Base(), pendant).post("/lire/" + "a" * 32)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"nom": "doc.pdf", "taille": 2048})
        self.assertEqual(pendant, [1])
        # tearDown : plus rien de retenu une fois la réponse envoyée.

    def test_rendu_apres_une_erreur(self):
        deposer(self.dossier, "a" * 32, 1, 100, nom="boum.pdf")
        r = appli(Base()).post("/lire/" + "a" * 32)
        self.assertEqual(r.status_code, 500)

    def test_410_sans_rien_retenir(self):
        r = appli(Base()).post("/lire/" + "d" * 32)
        self.assertEqual(r.status_code, 410)

    def test_503_service_sature_et_commit_avant_attente(self):
        memoire.LECTURES_MAX_MO, memoire.LECTURES_ATTENTE_MAX_S = 1, 0.6
        deposer(self.dossier, "a" * 32, 1, 400 * 1024)
        tenu = asyncio.run(memoire.lectures.prendre(MO))
        base = Base()
        try:
            r = appli(base).post("/lire/" + "a" * 32)
        finally:
            tenu()
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json(), {"detail": "service_sature"})
        self.assertEqual(r.headers.get("Retry-After"), "1")
        self.assertEqual(base.commits, 1)


if __name__ == "__main__":
    unittest.main()
