"""Limites de débit réglables (lot 3, G2/M6).

Une limite se règle par variable d'environnement (None = aucune limite) et se
compte par compte quand la requête porte un jeton valide, sinon par adresse IP.
Au-delà : 429, un code stable lisible par le site et un Retry-After en secondes.
"""
import os
import unittest

import racine  # noqa: F401
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

from app.core.security import create_access_token
from app.rate_limit import cle_compte_ou_ip, limite, limiter, refus_trop_de_requetes


def appli(valeur, nom):
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, refus_trop_de_requetes)

    # Un nom de fonction propre à chaque appli : slowapi compte par fonction.
    async def route(request: Request = None):
        return {"ok": True}
    route.__name__ = nom
    app.get("/r")(limite(valeur)(route))
    return TestClient(app)


def jeton(sub):
    return {"Authorization": f"Bearer {create_access_token(sub, sub + '@exemple.test')}"}


class Limite(unittest.TestCase):
    def setUp(self):
        limiter.reset()

    def test_valeur_mal_ecrite_arrete_le_demarrage(self):
        from app.config import _limite
        for valeur, attendu in (("10/minute", "10/minute"), ("none", None), ("0", None), ("", None)):
            os.environ["LIMITE_ESSAI"] = valeur
            self.assertEqual(_limite("LIMITE_ESSAI"), attendu)
        os.environ["LIMITE_ESSAI"] = "dix par minute"
        try:
            with self.assertRaises(RuntimeError):
                _limite("LIMITE_ESSAI")
        finally:
            del os.environ["LIMITE_ESSAI"]

    def test_none_aucune_limite(self):
        c = appli(None, "sans_limite")
        self.assertTrue(all(c.get("/r").status_code == 200 for _ in range(30)))

    def test_au_dela_429_code_et_retry_after(self):
        c = appli("2/minute", "deux_par_minute")
        self.assertEqual([c.get("/r").status_code for _ in range(2)], [200, 200])
        r = c.get("/r")
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json(), {"detail": "trop_de_requetes"})
        attente = int(r.headers["Retry-After"])
        self.assertTrue(1 <= attente <= 60, attente)

    def test_compte_par_compte(self):
        c = appli("2/minute", "par_compte")
        a, b = jeton("compte-a"), jeton("compte-b")
        self.assertEqual([c.get("/r", headers=a).status_code for _ in range(3)], [200, 200, 429])
        # Même adresse IP, autre compte : il a son propre quota.
        self.assertEqual(c.get("/r", headers=b).status_code, 200)
        # Sans jeton : le quota de l'adresse, distinct de celui des comptes.
        self.assertEqual(c.get("/r").status_code, 200)

    def test_un_compteur_par_route_quel_que_soit_le_document(self):
        app = FastAPI()
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, refus_trop_de_requetes)

        async def par_document(doc_id: str, request: Request = None):
            return {"ok": True}
        app.get("/d/{doc_id}")(limite("2/minute")(par_document))
        c, a = TestClient(app), jeton("compte-doc")
        # Changer d'identifiant ne donne pas un nouveau quota.
        self.assertEqual([c.get(f"/d/{i}", headers=a).status_code for i in ("x", "y", "z")],
                         [200, 200, 429])

    def test_routes_d_auth_restent_par_ip_malgre_un_jeton(self):
        from app.rate_limit import rate_limit_decorator
        app = FastAPI()
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, refus_trop_de_requetes)

        async def connexion_test(request: Request):
            return {"ok": True}
        app.post("/login")(rate_limit_decorator("2/minute")(connexion_test))
        c = TestClient(app)
        # Deux comptes différents derrière la même adresse : un seul quota.
        self.assertEqual([c.post("/login", headers=jeton(s)).status_code for s in ("p", "q", "r")],
                         [200, 200, 429])

    def test_jeton_invalide_retombe_sur_l_ip(self):
        class Req:
            headers = {"authorization": "Bearer pas-un-jeton"}
            client = type("C", (), {"host": "41.202.219.7"})()
        self.assertEqual(cle_compte_ou_ip(Req()), "ip:41.202.219.7")
        Req.headers = {"authorization": jeton("x")["Authorization"]}
        self.assertEqual(cle_compte_ou_ip(Req()), "u:x")


class RoutesReelles(unittest.TestCase):
    """Les routes visées acceptent le décorateur (paramètre `request` présent)."""

    def test_application_demarre_avec_toutes_les_limites(self):
        import importlib
        import sys
        noms = ["LIMITE_ENVOI", "LIMITE_APERCU_PDF", "LIMITE_TRADUCTION", "LIMITE_SUIVI", "LIMITE_DOCUMENTS"]
        anciens = {n: os.environ.get(n) for n in noms}
        try:
            for n in noms:
                os.environ[n] = "5/minute"
            for m in ["app.config", "app.api.translate", "app.api.documents"]:
                if m in sys.modules:
                    importlib.reload(sys.modules[m])
            from app.api import documents, translate
            from app.config import LIMITE_DOCUMENTS
            self.assertEqual(LIMITE_DOCUMENTS, "5/minute")
            routes = {k.split(".")[-1] for k in limiter._route_limits}
            for f in ["upload_endpoint", "preview_pdf_endpoint", "analyse_endpoint", "translate_endpoint",
                      "translation_partial", "translation_result", "download_document",
                      "original_document", "preview_document", "images_traduites"]:
                self.assertIn(f, routes)
            self.assertTrue(documents and translate)
        finally:
            for n, v in anciens.items():
                if v is None:
                    os.environ.pop(n, None)
                else:
                    os.environ[n] = v


if __name__ == "__main__":
    unittest.main()
