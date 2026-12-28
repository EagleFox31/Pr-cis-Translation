"""9.4 — Word : l'avancement par lots est consigné en pages estimées.

Le moteur Word traduit par lots de phrases ; la carte de la bibliothèque lit
`pages_done/page_count` en base. Sans conversion, elle restait à « 0/32 ».
"""
import asyncio
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import racine  # noqa: F401  -- met backend/ sur le chemin

from app.services import jobs as jobs_mod
from app.services import translation_runner as runner
from app.services.jobs import jobs


@contextmanager
def _remplace(cible, nom, valeur):
    avant = getattr(cible, nom)
    setattr(cible, nom, valeur)
    try:
        yield
    finally:
        setattr(cible, nom, avant)


@contextmanager
def _document(limite=True):
    """Document de 32 pages en base factice ; `limite=False` coupe la
    limitation des écritures."""
    d = SimpleNamespace(page_count=32, pages_done=0)

    class FakeDb:
        async def get(self, _model, _id):
            return d

    jobs._jobs["j-lots"] = {"document_id": "doc-1"}
    try:
        with _remplace(jobs_mod, "_dans_une_boucle_jetable",
                       lambda f: asyncio.run(f(FakeDb()))):
            if limite:
                yield d
            else:
                with _remplace(jobs_mod, "PROGRESS_EVERY_S", 0):
                    yield d
    finally:
        jobs._jobs.pop("j-lots", None)


def test_lots_convertis_en_pages():
    with _document(limite=False) as doc:
        jobs.sync_fraction("j-lots", 1, 4)
        assert doc.pages_done == 8
        jobs.sync_fraction("j-lots", 3, 4)
        assert doc.pages_done == 24
        jobs.sync_fraction("j-lots", 4, 4)
        assert doc.pages_done == 32


def test_arrondi_bas_et_plafond():
    with _document(limite=False) as doc:
        jobs.sync_fraction("j-lots", 1, 3)
        assert doc.pages_done == 10
        jobs.sync_fraction("j-lots", 5, 4)
        assert doc.pages_done == 32


def test_dernier_lot_toujours_ecrit():
    with _document() as doc:
        jobs._jobs["j-lots"]["_progress_at"] = 10 ** 12  # écriture toute récente
        jobs.sync_fraction("j-lots", 2, 4)
        assert doc.pages_done == 0  # limitée
        jobs.sync_fraction("j-lots", 4, 4)
        assert doc.pages_done == 32  # la dernière passe toujours


def test_sans_nombre_de_pages_rien_ecrit():
    with _document(limite=False) as doc:
        doc.page_count = 0
        jobs.sync_fraction("j-lots", 2, 4)
        assert doc.pages_done == 0
        jobs.sync_fraction("j-lots", 0, 0)
        assert doc.pages_done == 0


def test_messages_du_moteur_reconnus():
    vus, relayes = [], []
    with _remplace(jobs, "sync_fraction",
                   lambda job_id, n, t: vus.append((job_id, n, t))):
        cb = runner._suivre_lots("j", relayes.append)
        for msg in ("Début de la traduction (5 lots structurels)...",
                    "Progression : 2/5 lots traités.",
                    "Reprise : 3/5 lots déjà traduits.",
                    "⚠️ Erreur lot (tentative 1/3) : délai",
                    "Lot trop grand (40 blocs), scission en deux."):
            cb(msg)
    assert vus == [("j", 2, 5), ("j", 3, 5)]
    assert len(relayes) == 5  # le flux en direct reçoit tout, comme avant


def run() -> bool:
    ok = True
    for nom, f in [("lots convertis en pages", test_lots_convertis_en_pages),
                   ("arrondi bas et plafond", test_arrondi_bas_et_plafond),
                   ("dernier lot toujours écrit", test_dernier_lot_toujours_ecrit),
                   ("sans nombre de pages : rien écrit", test_sans_nombre_de_pages_rien_ecrit),
                   ("messages du moteur reconnus", test_messages_du_moteur_reconnus)]:
        try:
            f()
            print(f"  OK     {nom}")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  ÉCHEC  {nom}   [{type(e).__name__}: {e!r}]")
    return ok


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
