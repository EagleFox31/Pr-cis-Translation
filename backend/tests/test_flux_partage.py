"""Flux d'avancement partagé entre connexions (lot 5, M9, docs/etude-lot5-navigateur.md).

  (a) deux connexions au même job reçoivent chacune TOUS les événements ;
  (b) `depuis` ne renvoie que la suite : une reconnexion ne rejoue rien ;
  (c) chaque événement porte son numéro (`id:`), que le navigateur rend en
      `lastEventId` ;
  (d) la borne du journal garde les plus récents, numéros compris, et une
      connexion en retard reprend au plus ancien gardé ;
  (e) une connexion dont le curseur est déjà après l'événement final reçoit
      la fin reconstituée depuis l'état du job ;
  (f) M7 : le journal tait les relectures de suivi réussies, mais écrit leurs
      refus et toutes les autres requêtes.

Exécution :  cd backend && venv/Scripts/python.exe -X utf8 tests/test_flux_partage.py
Ne touche pas à la base : le job vit en mémoire.
"""
from __future__ import annotations

import asyncio
import json
import logging
import unittest
from unittest import mock

import racine  # noqa: F401  -- met backend/ sur le chemin

from fastapi.responses import JSONResponse             # noqa: E402
from fastapi.testclient import TestClient              # noqa: E402

from app import create_app, est_relecture_de_suivi     # noqa: E402
from app.api import translate as tr                    # noqa: E402
from app.core.security import create_access_token      # noqa: E402
from app.services.jobs import JournalEvenements, jobs  # noqa: E402


def _lire(job_id: str, jeton: str, depuis: int = 0) -> list[tuple[int | None, dict]]:
    """Lit le flux jusqu'à sa fin : [(numéro ou None, événement)]."""
    async def lire():
        reponse = await tr.translation_events(job_id, token=jeton, depuis=depuis)
        morceaux = [m async for m in reponse.body_iterator]
        return "".join(m if isinstance(m, str) else m.decode() for m in morceaux)

    texte = asyncio.run(asyncio.wait_for(lire(), 5))
    sortie = []
    for bloc in texte.split("\n\n"):
        numero, donnees = None, None
        for ligne in bloc.splitlines():
            if ligne.startswith("id: "):
                numero = int(ligne[4:])
            elif ligne.startswith("data: "):
                donnees = json.loads(ligne[6:])
        if donnees is not None:
            sortie.append((numero, donnees))
    return sortie


class FluxPartage(unittest.TestCase):
    def setUp(self):
        self.job_id = jobs.create()
        jobs.set(self.job_id, user_id="42", state="running")
        self.jeton = create_access_token("42", "flux@example.com")
        self.addCleanup(jobs.forget, self.job_id)
        for p in (1, 2, 3):
            jobs.emit(self.job_id, "page", {"page": p, "status": "done"})
        jobs.done(self.job_id, "/tmp/inexistant.pdf", "x.pdf")

    def test_deux_connexions_recoivent_tout(self):
        a = _lire(self.job_id, self.jeton)
        b = _lire(self.job_id, self.jeton)
        pages = lambda flux: [e["page"] for _, e in flux if e["type"] == "page"]
        self.assertEqual(pages(a), [1, 2, 3])
        self.assertEqual(pages(b), [1, 2, 3], "la 2e connexion a perdu des pages")
        self.assertEqual(a[-1][1]["type"], "done")
        self.assertEqual(b[-1][1]["type"], "done")

    def test_numeros_croissants(self):
        numeros = [n for n, _ in _lire(self.job_id, self.jeton)]
        self.assertEqual(numeros, [1, 2, 3, 4])

    def test_depuis_ne_rejoue_rien(self):
        flux = _lire(self.job_id, self.jeton, depuis=2)
        self.assertEqual([n for n, _ in flux], [3, 4])
        self.assertEqual(flux[0][1], {"type": "page", "page": 3, "status": "done"})

    def test_curseur_apres_la_fin_reconstitue_done(self):
        flux = _lire(self.job_id, self.jeton, depuis=4)
        self.assertEqual(flux, [(None, {"type": "done", "filename": "x.pdf"})])

    def test_flux_au_dela_de_la_borne(self):
        # Une connexion en retard au-delà de la borne reprend au plus ancien
        # gardé, et reçoit quand même la fin.
        job_id = jobs.create()
        jobs.set(job_id, user_id="42", state="running")
        self.addCleanup(jobs.forget, job_id)
        total = JournalEvenements.BORNE + 10
        for i in range(total):
            jobs.emit(job_id, "progress", {"pct": i})
        jobs.done(job_id, "/tmp/inexistant.pdf", "x.pdf")
        flux = _lire(job_id, self.jeton)
        self.assertEqual(len(flux), JournalEvenements.BORNE)
        self.assertEqual(flux[0][0], total + 1 - JournalEvenements.BORNE + 1)
        self.assertEqual(flux[-1], (total + 1, {"type": "done", "filename": "x.pdf"}))

    def test_depuis_negatif_traite_comme_zero(self):
        self.assertEqual(len(_lire(self.job_id, self.jeton, depuis=-5)), 4)


class Borne(unittest.TestCase):
    def test_garde_les_plus_recents_avec_leur_numero(self):
        j = JournalEvenements()
        total = JournalEvenements.BORNE + 7
        for i in range(1, total + 1):
            self.assertEqual(j.ajouter({"i": i}), i)
        self.assertEqual(j.dernier(), total)
        tout = j.depuis(0)                                 # en retard : reprend au plus ancien
        self.assertEqual(len(tout), JournalEvenements.BORNE)
        self.assertEqual(tout[0], (8, {"i": 8}))
        self.assertEqual(tout[-1], (total, {"i": total}))
        self.assertEqual(j.depuis(total - 2), [(total - 1, {"i": total - 1}),
                                               (total, {"i": total})])
        self.assertEqual(j.depuis(total), [])


class JournalDesRelectures(unittest.TestCase):
    def test_chemins_de_suivi(self):
        for chemin in ("/health", "/api/documents", "/api/documents/abc/preview",
                       "/api/documents/abc/pages-illisibles"):
            self.assertTrue(est_relecture_de_suivi(chemin), chemin)
        for chemin in ("/api/documents/abc/download", "/api/documents/abc",
                       "/api/documents/a/b/preview", "/api/translate/events/x",
                       "/healthz"):
            self.assertFalse(est_relecture_de_suivi(chemin), chemin)

    def test_reussite_tue_refus_ecrit(self):
        client = TestClient(create_app())

        def lignes(chemin: str) -> list[str]:
            with self.assertLogs("backend_app", level="INFO") as journal:
                client.get(chemin)
                # assertLogs exige au moins une ligne : on la pose nous-mêmes.
                logging.getLogger("backend_app").info("repere")
            return [m for m in journal.output if "repere" not in m]

        self.assertEqual(lignes("/health"), [], "sonde réussie journalisée")
        refus = lignes("/api/documents")                   # sans jeton : refus
        self.assertTrue(any("Path: /api/documents" in m for m in refus), refus)
        self.assertTrue(any("Response status" in m for m in refus), refus)
        autre = lignes("/api/route-inconnue")
        self.assertTrue(any("Path: /api/route-inconnue" in m for m in autre), autre)

    def test_refus_429_d_une_relecture_ecrit(self):
        app = create_app()

        @app.get("/essai-suivi")
        def _sature():
            return JSONResponse({"detail": "trop_de_requetes"}, status_code=429,
                                headers={"Retry-After": "7"})

        client = TestClient(app)
        with mock.patch("app.est_relecture_de_suivi", lambda chemin: True),              self.assertLogs("backend_app", level="INFO") as journal:
            r = client.get("/essai-suivi")
        self.assertEqual(r.status_code, 429)
        self.assertTrue(any("Path: /essai-suivi" in m for m in journal.output), journal.output)
        self.assertTrue(any("429" in m for m in journal.output), journal.output)


if __name__ == "__main__":
    unittest.main(verbosity=1)
