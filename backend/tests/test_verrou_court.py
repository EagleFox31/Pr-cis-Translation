"""Verrou du compte plus court (lot 3, M5).

L'empreinte et l'écriture de l'original se font AVANT le verrou, dans un
brouillon à la racine du magasin ; sous le verrou, il ne reste qu'un renommage.
Le brouillon ne survit jamais à la demande : effacé à la fin (refus, erreur),
et le ménage du démarrage efface ceux d'un processus arrêté.
"""
import asyncio
import os
import shutil
import tempfile
import time
import unittest

import racine  # noqa: F401

from app.api import translate as tr
from app.services.stockage import balayer_magasin
from app.services.translation_runner import _poser_original, _preparer_original

OCTETS = b"%PDF-1.4 contenu" * 1000


class Brouillon(unittest.TestCase):
    def setUp(self):
        self.magasin = tempfile.mkdtemp()
        self.original = os.path.join(self.magasin, "ab" * 16, "original.pdf")

    def tearDown(self):
        shutil.rmtree(self.magasin, ignore_errors=True)

    def parts(self):
        return [n for n in os.listdir(self.magasin) if n.endswith(".part")]

    def test_brouillon_hors_des_dossiers_de_job_puis_renomme(self):
        b = _preparer_original(self.original, OCTETS)
        self.assertEqual(os.path.dirname(b), self.magasin)
        self.assertFalse(os.path.exists(os.path.dirname(self.original)))
        _poser_original(self.original, OCTETS, b)
        self.assertFalse(os.path.exists(b))
        with open(self.original, "rb") as f:
            self.assertEqual(f.read(), OCTETS)

    def test_original_deja_complet_rien_a_ecrire(self):
        _poser_original(self.original, OCTETS, None)
        self.assertIsNone(_preparer_original(self.original, OCTETS))
        self.assertEqual(self.parts(), [])

    def test_brouillon_disparu_ecriture_complete(self):
        b = _preparer_original(self.original, OCTETS)
        os.remove(b)
        _poser_original(self.original, OCTETS, b)
        self.assertEqual(os.path.getsize(self.original), len(OCTETS))

    def test_original_incomplet_remplace(self):
        os.makedirs(os.path.dirname(self.original))
        with open(self.original, "wb") as f:
            f.write(b"")
        b = _preparer_original(self.original, OCTETS)
        _poser_original(self.original, OCTETS, b)
        self.assertEqual(os.path.getsize(self.original), len(OCTETS))

    def test_fichier_vide_refuse(self):
        self.assertIsNone(_preparer_original(self.original, b""))
        with self.assertRaises(ValueError):
            _poser_original(self.original, b"", None)

    def test_menage_efface_les_vieux_brouillons_seulement(self):
        vieux = os.path.join(self.magasin, "x.vieux.part")
        recent = os.path.join(self.magasin, "x.recent.part")
        for p in (vieux, recent):
            open(p, "wb").close()
        os.utime(vieux, (time.time() - 7200, time.time() - 7200))
        balayer_magasin(set(), {"pdf": "v"}, magasin=self.magasin)
        self.assertEqual(self.parts(), ["x.recent.part"])

    def test_menage_efface_les_vieux_temporaires_d_un_job_cite(self):
        _poser_original(self.original, OCTETS, None)
        job = os.path.dirname(self.original)
        vieux = os.path.join(job, "original.pdf.1.2.3.tmp")
        recent = os.path.join(job, "original.pdf.4.5.6.tmp")
        for p in (vieux, recent):
            open(p, "wb").close()
        os.utime(vieux, (time.time() - 7200, time.time() - 7200))
        balayer_magasin({self.original}, {"pdf": "v"}, magasin=self.magasin)
        self.assertEqual(sorted(os.listdir(job)),
                         ["original.pdf", "original.pdf.4.5.6.tmp"])


class RemplacementRefuse(unittest.TestCase):
    """Remplacement toujours refusé (fichier tenu sous Windows) : erreur levée,
    aucun temporaire laissé. Il rendait la main en silence : l'original manquait
    sans que personne le sache."""

    def test_erreur_levee_sans_temporaire(self):
        from unittest import mock
        from app.services import progressive_preview as pp
        dossier = tempfile.mkdtemp()
        try:
            cible = os.path.join(dossier, "original.pdf")
            with mock.patch.object(pp.os, "replace", side_effect=PermissionError), \
                    mock.patch.object(pp.time, "sleep"):
                with self.assertRaises(PermissionError):
                    pp.ecrire_atomiquement(cible, OCTETS)
            self.assertEqual(os.listdir(dossier), [])
        finally:
            shutil.rmtree(dossier, ignore_errors=True)


class FinDeDemande(unittest.TestCase):
    """Le brouillon d'une demande refusée ou en erreur est effacé."""

    def test_refus_et_erreur_effacent_le_brouillon(self):
        dossier = tempfile.mkdtemp()
        try:
            # « annulation » : client parti en pleine demande (CancelledError,
            # qui n'hérite pas d'Exception).
            for issue in ("refus", "erreur", "annulation"):
                chemin = os.path.join(dossier, f"{issue}.part")

                @tr._efface_brouillons
                async def demande():
                    open(chemin, "wb").close()
                    tr._BROUILLONS.get().append(chemin)
                    if issue == "erreur":
                        raise RuntimeError("panne")
                    if issue == "annulation":
                        raise asyncio.CancelledError()
                    return 402

                try:
                    asyncio.run(demande())
                except (RuntimeError, asyncio.CancelledError):
                    pass
                self.assertFalse(os.path.exists(chemin), issue)
        finally:
            shutil.rmtree(dossier, ignore_errors=True)

    def test_la_route_est_enveloppee(self):
        # L'enveloppe garde la signature : FastAPI et le limiteur voient `request`.
        import inspect
        self.assertIn("request", inspect.signature(tr.translate_endpoint).parameters)
        self.assertIn("_efface_brouillons", tr.translate_endpoint.__code__.co_qualname
                      if not hasattr(tr.translate_endpoint.__wrapped__, "__wrapped__")
                      else tr.translate_endpoint.__wrapped__.__code__.co_qualname)


class OrdreDansLaRoute(unittest.TestCase):
    """L'empreinte et le brouillon précèdent le verrou ; plus d'écriture complète sous lui."""

    def test_ordre(self):
        import inspect
        src = inspect.getsource(inspect.unwrap(tr.translate_endpoint))
        verrou = src.index("with_for_update()")
        self.assertLess(src.index("get_file_hash"), verrou)
        self.assertLess(src.index("_preparer_original"), verrou)
        self.assertEqual(src.count("get_file_hash"), 1)
        self.assertGreater(src.index("_poser_original"), verrou)

    def test_seconde_pose_protegee(self):
        # Après l'enregistrement du document (déjà débité), un échec de la
        # seconde pose ne doit pas empêcher la soumission du job.
        import inspect
        src = inspect.getsource(inspect.unwrap(tr.translate_endpoint))
        enregistre = src.index("document_id = await _save_document_for_user")
        seconde = src.index("_sauver_original", enregistre)
        bloc = src[src.rindex("try:", enregistre, seconde):src.index(".submit(", seconde)]
        self.assertIn("except Exception", bloc)
        self.assertNotIn("raise", bloc)


if __name__ == "__main__":
    unittest.main()
