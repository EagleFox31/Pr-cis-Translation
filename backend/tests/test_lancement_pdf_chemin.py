"""Lancement d'un PDF déposé, lu depuis le disque (étude lot 4, B léger).

  • l'empreinte d'un chemin, lue par morceaux, est celle des octets ;
  • comptage des pages et pages avec texte : même résultat par chemin
    (fichier sans extension, comme le dépôt) que par octets ;
  • l'original est posé depuis le dépôt (lien dur ou copie), complet, et le
    dépôt reste intact et relisible ;
  • `_sauver_original` et `ecrire_atomiquement` copient un chemin ;
  • `_fichier_recu(chemin_pdf=True)` rend le chemin d'un PDF déposé, les octets
    d'un autre format, 410 pour un autre compte ; la part du budget est prise ;
  • une erreur du disque remonte (jamais « 1 page ») ; dépôt disparu avant le
    débit : 410, lecture impossible : 503 ; brouillon daté et nettoyé.

Exécution :  backend/venv/Scripts/python.exe -X utf8 backend/tests/test_lancement_pdf_chemin.py
"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import racine  # noqa: F401  -- met backend/ sur le chemin

import fitz                                                # noqa: E402
from fastapi import HTTPException                          # noqa: E402

from app.core.files import get_file_hash, taille_source    # noqa: E402
from app.services import depots                            # noqa: E402
from app.services.documents import (LectureDisque, count_pages,  # noqa: E402
                                    pages_avec_texte)
from app.services.progressive_preview import ecrire_atomiquement  # noqa: E402
from app.services.translation_runner import (_poser_original,     # noqa: E402
                                             _preparer_original,
                                             _sauver_original)


def _pdf() -> bytes:
    doc = fitz.open()
    for i in range(3):
        page = doc.new_page()
        if i != 1:                      # page 2 : sans texte (comme un scan)
            page.insert_text((72, 72), f"Page {i + 1}")
    data = doc.tobytes()
    doc.close()
    return data


PDF = _pdf()


def _ecrire(chemin: str, data: bytes) -> None:
    with open(chemin, "wb") as f:
        f.write(data)


def _lire(chemin: str) -> bytes:
    with open(chemin, "rb") as f:
        return f.read()


def test_empreinte(d: str) -> None:
    gros = os.urandom(3 * (1 << 20) + 17)
    chemin = os.path.join(d, "fichier")
    _ecrire(chemin, gros)
    assert get_file_hash(chemin) == get_file_hash(gros)
    assert taille_source(chemin) == taille_source(gros) == len(gros)


def test_comptage(d: str) -> None:
    chemin = os.path.join(d, "fichier")        # sans extension, comme le dépôt
    _ecrire(chemin, PDF)
    assert count_pages(chemin, "pdf") == count_pages(PDF, "pdf") == 3
    assert pages_avec_texte(chemin, "pdf") == pages_avec_texte(PDF, "pdf") == {1, 3}
    # Illisible : mêmes replis que par octets.
    faux = os.path.join(d, "faux")
    _ecrire(faux, b"pas un pdf")
    assert count_pages(faux, "pdf") == 1
    assert pages_avec_texte(faux, "pdf") is None


def test_original_depuis_depot(d: str) -> None:
    depot = os.path.join(d, "_depots", "x", "fichier")
    os.makedirs(os.path.dirname(depot))
    _ecrire(depot, PDF)
    original = os.path.join(d, "magasin", "abc", "original.pdf")
    brouillon = _preparer_original(original, depot)
    assert brouillon and os.path.exists(brouillon)
    _poser_original(original, depot, brouillon)
    assert _lire(original) == PDF
    assert not os.path.exists(brouillon)
    # Le dépôt reste là, intact : il sert encore à l'analyse ou à une relance.
    assert _lire(depot) == PDF
    # Original déjà complet : rien à préparer, rien à réécrire.
    assert _preparer_original(original, depot) is None
    _sauver_original(original, depot)
    assert _lire(original) == PDF
    # Effacer le dépôt (purge) ne touche pas l'original.
    os.remove(depot)
    assert _lire(original) == PDF


def test_lien_refuse_copie(d: str) -> None:
    depot = os.path.join(d, "fichier")
    _ecrire(depot, PDF)
    original = os.path.join(d, "magasin", "abc", "original.pdf")
    with patch("app.services.translation_runner.os.link", side_effect=OSError("autre disque")):
        brouillon = _preparer_original(original, depot)
    assert _lire(brouillon) == PDF
    _poser_original(original, depot, brouillon)
    assert _lire(original) == PDF and _lire(depot) == PDF


def test_sauver_et_ecrire_par_chemin(d: str) -> None:
    depot = os.path.join(d, "fichier")
    _ecrire(depot, PDF)
    original = os.path.join(d, "job", "original.pdf")
    os.makedirs(os.path.dirname(original))
    _ecrire(original, PDF[:10])                 # original tronqué : réécrit
    _sauver_original(original, depot)
    assert _lire(original) == PDF
    cible = os.path.join(d, "copie.pdf")
    ecrire_atomiquement(cible, depot)
    assert _lire(cible) == PDF
    assert not [n for n in os.listdir(d) if n.endswith(".tmp")]
    vide = os.path.join(d, "vide")
    _ecrire(vide, b"")
    try:
        _sauver_original(os.path.join(d, "job2", "original.pdf"), vide)
        raise AssertionError("un dépôt vide doit être refusé")
    except ValueError:
        pass


def test_fichier_recu(d: str) -> None:
    from app.api.translate import _fichier_recu
    with patch.object(depots, "DOSSIER", d):
        id_pdf = depots.creer(101, "Rapport.PDF", lambda c: (_ecrire(c, PDF), len(PDF))[1])
        id_ppt = depots.creer(101, "slides.pptx", lambda c: (_ecrire(c, b"PK"), 2)[1])

        async def appel(depot_id, user_id, chemin_pdf=True):
            requete = SimpleNamespace(scope={})
            try:
                return await _fichier_recu(None, depot_id, SimpleNamespace(id=user_id),
                                           requete, None, chemin_pdf=chemin_pdf)
            finally:
                for rendre in requete.scope.get("liberations", []):
                    rendre()

        nom, source = asyncio.run(appel(id_pdf, 101))
        assert nom == "Rapport.PDF" and isinstance(source, str), source
        assert _lire(source) == PDF
        # Sans le drapeau (aperçu, analyse) : les octets, comme avant.
        assert asyncio.run(appel(id_pdf, 101, chemin_pdf=False)) == ("Rapport.PDF", PDF)
        # Autre format : les octets.
        assert asyncio.run(appel(id_ppt, 101)) == ("slides.pptx", b"PK")
        # Autre compte, ou dépôt expiré : 410.
        for depot_id, user_id, decale in ((id_pdf, 202, 0),
                                          (id_pdf, 101, depots.CONSERVATION_S + 60)):
            with patch("app.services.depots.time.time", return_value=time.time() + decale):
                try:
                    asyncio.run(appel(depot_id, user_id))
                    raise AssertionError("410 attendu")
                except HTTPException as e:
                    assert e.status_code == 410, e.status_code
        # Fichier du dépôt disparu (méta encore là) : 410, pas de 500.
        os.remove(os.path.join(d, id_pdf, "fichier"))
        try:
            asyncio.run(appel(id_pdf, 101))
            raise AssertionError("410 attendu")
        except HTTPException as e:
            assert e.status_code == 410, e.status_code


def test_erreur_disque(d: str) -> None:
    """Une lecture du disque ratée n'est pas un PDF illisible : rien n'est
    compté « 1 page », l'erreur remonte (503 ou 410 à la route)."""
    chemin = os.path.join(d, "fichier")
    _ecrire(chemin, PDF)
    with patch("fitz.open", side_effect=RuntimeError("Too many open files")):
        for f in (count_pages, pages_avec_texte):
            try:
                f(chemin, "pdf")
                raise AssertionError(f"{f.__name__} : LectureDisque attendue")
            except LectureDisque:
                pass
    os.remove(chemin)
    for f in (count_pages, pages_avec_texte):
        try:
            f(chemin, "pdf")
            raise AssertionError(f"{f.__name__} : FileNotFoundError attendue")
        except FileNotFoundError:
            pass


def test_brouillon(d: str) -> None:
    depot = os.path.join(d, "fichier")
    _ecrire(depot, PDF)
    vieux = time.time() - 7200
    os.utime(depot, (vieux, vieux))
    original = os.path.join(d, "magasin", "abc", "original.pdf")
    magasin = os.path.dirname(os.path.dirname(original))
    # Lien dur daté de maintenant : le ménage ne le prend pas pour abandonné.
    brouillon = _preparer_original(original, depot, len(PDF))
    assert time.time() - os.path.getmtime(brouillon) < 60
    os.remove(brouillon)
    # Copie interrompue (disque plein) : aucun brouillon partiel ne reste.
    def copie_coupee(_src, dst):
        _ecrire(dst, PDF[:100])
        raise OSError("disque plein")

    with patch("app.services.translation_runner.os.link", side_effect=OSError("autre disque")), \
         patch("app.services.translation_runner.shutil.copyfile", side_effect=copie_coupee):
        try:
            _preparer_original(original, depot, len(PDF))
            raise AssertionError("OSError attendue")
        except OSError:
            pass
    assert not [n for n in os.listdir(magasin) if n.endswith(".part")]
    # Dépôt purgé avant la préparation : FileNotFoundError, aucun brouillon.
    os.remove(depot)
    try:
        _preparer_original(original, depot, len(PDF))
        raise AssertionError("FileNotFoundError attendue")
    except FileNotFoundError:
        pass
    assert not [n for n in os.listdir(magasin) if n.endswith(".part")]
    # Original déjà complet, taille connue : le dépôt purgé n'est pas relu.
    os.makedirs(os.path.dirname(original), exist_ok=True)
    _ecrire(original, PDF)
    _sauver_original(original, depot, len(PDF))
    _poser_original(original, depot, None, len(PDF))
    assert _lire(original) == PDF


def test_route_depot(d: str) -> None:
    """Avant le débit : dépôt disparu → 410, lecture impossible → 503 ; par
    octets, l'erreur n'est pas déguisée."""
    from app.api.translate import _sur_le_depot
    chemin = os.path.join(d, "absent")

    def leve(e):
        def f(*_):
            raise e
        return f

    for source, err, code in ((chemin, FileNotFoundError(chemin), 410),
                              (chemin, LectureDisque("EMFILE"), 503),
                              (chemin, PermissionError("EACCES"), 503)):
        try:
            asyncio.run(_sur_le_depot(source, leve(err)))
            raise AssertionError(f"{code} attendu")
        except HTTPException as e:
            assert e.status_code == code, e.status_code
    try:
        asyncio.run(_sur_le_depot(PDF, leve(FileNotFoundError("x"))))
        raise AssertionError("FileNotFoundError attendue")
    except FileNotFoundError:
        pass
    try:
        asyncio.run(_sur_le_depot(PDF, leve(OSError("disque plein"))))
        raise AssertionError("OSError attendue")
    except HTTPException:
        raise AssertionError("par octets, l'erreur ne devient pas 503")
    except OSError:
        pass
    assert asyncio.run(_sur_le_depot(chemin, lambda a: a + 1, 1)) == 2


def run() -> bool:
    ok = True
    print("Lancement d'un PDF lu depuis le disque (B léger)")
    for nom, f in [("empreinte par morceaux = empreinte des octets", test_empreinte),
                   ("comptage et pages avec texte par chemin", test_comptage),
                   ("original posé depuis le dépôt, dépôt intact", test_original_depuis_depot),
                   ("lien dur refusé : copie disque à disque", test_lien_refuse_copie),
                   ("sauver et écrire depuis un chemin", test_sauver_et_ecrire_par_chemin),
                   ("_fichier_recu : chemin du PDF, octets sinon, 410", test_fichier_recu),
                   ("erreur du disque : remontée, jamais « 1 page »", test_erreur_disque),
                   ("brouillon daté, nettoyé, dépôt purgé non relu", test_brouillon),
                   ("route : 410 dépôt disparu, 503 disque", test_route_depot)]:
        d = tempfile.mkdtemp(prefix="pdf_chemin_test_")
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
