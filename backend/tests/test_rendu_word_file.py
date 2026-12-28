"""9.8 : rendu Word en deux temps (docs/etude-9.8-rendu-word-file.md, option B).

  (a) file LibreOffice occupée, N aperçus Word : aucun thread n'attend (ni le
      verrou du document, ni la place), une lecture simple répond tout de
      suite ; à la libération, une reconstruction par document, conversion
      faite avec le tour déjà pris, les doublons servis depuis le cache ;
  (b) un rendu synchrone (rendu de fond) qui tient `build_lock` retient le
      rendu asynchrone du même document ;
  (c) échec de la conversion : l'erreur remonte et la place est rendue ;
  (d) document PDF : aucune conversion, aucune place prise ;
  (e) client parti (annulation) en attente du verrou, du tour ou pendant la
      conversion : verrous, compteur et tour LibreOffice tous rendus.

Exécution :  cd backend && venv/Scripts/python.exe tests/test_rendu_word_file.py
Ne touche ni au réseau, ni à la base, ni à LibreOffice.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
import threading
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

import racine  # noqa: F401  -- met backend/ sur le chemin

from starlette.concurrency import run_in_threadpool   # noqa: E402

from app.api import documents as docs                  # noqa: E402
from app.services import office, render_cache          # noqa: E402


class RenduWordFile(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rep = tempfile.mkdtemp(prefix="rendu98_")
        self.addCleanup(shutil.rmtree, self.rep, True)
        self.en_vol = 0                 # appels en cours dans un thread
        self.rendus: list[str] = []
        self.conversions: list[dict] = []

        async def compte(fn, *a, **k):
            self.en_vol += 1
            try:
                return await run_in_threadpool(fn, *a, **k)
            finally:
                self.en_vol -= 1

        def rendu(doc, ext, only_pages=None, trad=None):
            self.rendus.append(trad)
            # Octets uniques : jamais dans le cache de conversion par contenu.
            return f"docx {trad} {uuid.uuid4()}".encode()

        def conversion(data, ext, **k):
            self.conversions.append(k)
            if getattr(self, "echec", False):
                raise RuntimeError("LibreOffice a échoué")
            return b"%PDF-1.4 " + data

        for nom, val in (("run_in_threadpool", compte), ("_render_or_404", rendu),
                         ("convert_to_pdf_bytes", conversion)):
            p = mock.patch.object(docs, nom, val)
            p.start()
            self.addCleanup(p.stop)

    def _trad(self, nom: str) -> str:
        chemin = os.path.join(self.rep, f"{nom}.json")
        with open(chemin, "wb") as f:
            f.write(b"{}")
        return chemin

    def _occuper_la_file(self):
        """Un thread prend la seule place LibreOffice jusqu'à `liberer.set()`."""
        prise, liberer = threading.Event(), threading.Event()

        def occupant():
            with office.file_conversions.tour():
                prise.set()
                liberer.wait(10)
        t = threading.Thread(target=occupant, daemon=True)
        t.start()
        self.assertTrue(prise.wait(5))
        self.addCleanup(liberer.set)
        return liberer, t

    async def _attendre(self, condition, delai=5.0):
        fin = asyncio.get_running_loop().time() + delai
        while not condition():
            if asyncio.get_running_loop().time() > fin:
                self.fail("condition jamais atteinte")
            await asyncio.sleep(0.02)

    async def test_a_file_pleine_aucun_thread_n_attend(self):
        doc = SimpleNamespace(id="d")
        a, b, c = self._trad("a"), self._trad("b"), self._trad("c")
        liberer, occupant = self._occuper_la_file()
        # Trois aperçus du même document, un de chacun des deux autres.
        taches = [asyncio.create_task(docs._rendu_pdf_complet(doc, "docx", t))
                  for t in (a, a, a, b, c)]
        # Trois reconstructions (une par document), puis tous en attente.
        await self._attendre(lambda: len(self.rendus) == 3 and self.en_vol == 0
                             and office.file_conversions.en_attente == 3)
        await asyncio.sleep(0.3)
        self.assertEqual(self.en_vol, 0, "des threads attendent la file")
        self.assertEqual(self.conversions, [], "conversion avant la place")
        self.assertFalse(any(t.done() for t in taches))
        # Une lecture simple n'attend pas derrière les aperçus.
        self.assertEqual(await asyncio.wait_for(
            run_in_threadpool(lambda: "lu"), 1), "lu")

        liberer.set()
        resultats = await asyncio.wait_for(asyncio.gather(*taches), 10)
        occupant.join(5)
        self.assertEqual(sorted(self.rendus), sorted([a, b, c]),
                         "un document reconstruit deux fois")
        self.assertEqual(len(self.conversions), 3)
        self.assertTrue(all(k.get("tour_pris") for k in self.conversions))
        self.assertEqual(len({resultats[0], resultats[1], resultats[2]}), 1,
                         "les doublons ne reprennent pas le rendu en cache")
        self.assertTrue(render_cache.cache_valid(a, "docx"))
        self.assertEqual(office.file_conversions.en_attente, 0)

    async def test_b_rendu_synchrone_du_meme_document_retient(self):
        doc = SimpleNamespace(id="d")
        a = self._trad("a")
        verrou = render_cache.build_lock(a)
        verrou.acquire()
        try:
            tache = asyncio.create_task(docs._rendu_pdf_complet(doc, "docx", a))
            await asyncio.sleep(0.4)
            self.assertEqual(self.rendus, [], "rendu malgré le verrou synchrone")
            self.assertEqual(self.en_vol, 0)
        finally:
            verrou.release()
        await asyncio.wait_for(tache, 5)
        self.assertEqual(self.rendus, [a])
        self.assertTrue(verrou.acquire(blocking=False), "verrou non rendu")
        verrou.release()

    async def test_c_echec_de_conversion_rend_la_place(self):
        self.echec = True
        doc = SimpleNamespace(id="d")
        a = self._trad("a")
        with self.assertRaises(RuntimeError):
            await docs._rendu_pdf_complet(doc, "docx", a)
        self.assertIsNone(render_cache.cache_valid(a, "docx"))
        # Place et verrou rendus : une seconde demande passe.
        self.echec = False
        await asyncio.wait_for(docs._rendu_pdf_complet(doc, "docx", a), 5)
        self.assertEqual(len(self.conversions), 2)

    async def test_d_pdf_sans_conversion_ni_place(self):
        doc = SimpleNamespace(id="d")
        a = self._trad("a")
        liberer, _ = self._occuper_la_file()
        data = await asyncio.wait_for(docs._rendu_pdf_complet(doc, "pdf", a), 5)
        self.assertTrue(data.startswith(b"docx"))
        self.assertEqual(self.conversions, [])
        liberer.set()


    def _tout_est_rendu(self, *chemins):
        self.assertEqual(render_cache._verrous_async, {}, "compteur non rendu")
        for c in chemins:
            self.assertFalse(render_cache.build_lock(c).locked(), "verrou pris")
        self.assertEqual(office.file_conversions.en_attente, 0)
        self.assertEqual(office.file_conversions._en_cours, 0, "tour non rendu")

    async def _annuler(self, tache):
        tache.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(tache, 5)

    async def test_e_annulation_rend_tout(self):
        doc = SimpleNamespace(id="d")
        a = self._trad("a")
        # 1. En attente du verrou du document (tenu par un rendu synchrone).
        verrou = render_cache.build_lock(a)
        verrou.acquire()
        tache = asyncio.create_task(docs._rendu_pdf_complet(doc, "docx", a))
        await asyncio.sleep(0.2)
        await self._annuler(tache)
        verrou.release()
        self._tout_est_rendu(a)
        # 2. En attente du tour LibreOffice (file pleine).
        liberer, occupant = self._occuper_la_file()
        tache = asyncio.create_task(docs._rendu_pdf_complet(doc, "docx", a))
        await self._attendre(lambda: office.file_conversions.en_attente == 1)
        await self._annuler(tache)
        liberer.set()
        occupant.join(5)
        self._tout_est_rendu(a)
        # 3. Pendant la conversion : l'annulation attend la fin du thread.
        en_cours, fin = threading.Event(), threading.Event()
        convertir = docs.convert_to_pdf_bytes

        def lente(data, ext, **k):
            en_cours.set()
            fin.wait(5)
            return convertir(data, ext, **k)
        with mock.patch.object(docs, "convert_to_pdf_bytes", lente):
            tache = asyncio.create_task(docs._rendu_pdf_complet(doc, "docx", a))
            await self._attendre(en_cours.is_set)
            tache.cancel()
            fin.set()
            try:
                await asyncio.wait_for(tache, 5)
            except asyncio.CancelledError:
                pass
        self._tout_est_rendu(a)
        # Et une nouvelle demande passe normalement.
        await asyncio.wait_for(docs._rendu_pdf_complet(doc, "docx", a), 5)
        self._tout_est_rendu(a)

if __name__ == "__main__":
    unittest.main(verbosity=1)
