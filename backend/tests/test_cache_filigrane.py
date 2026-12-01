"""Cache du filigrane des aperçus d'essai (étude lot 4, G5).

  • un deuxième appel sur le même PDF ne refait aucune page ;
  • après la greffe d'une page, seule cette page est refaite ;
  • aucune page visée n'a de texte, avec ou sans cache ; les autres restent intactes ;
  • dimensions et ordre des pages conservés ; même image avec ou sans cache ;
  • une entrée abîmée est refaite, jamais servie ;
  • une écriture impossible ne fait pas échouer l'aperçu ;
  • un décor modifié change la clé ;
  • la borne de taille efface d'abord les entrées les moins récemment servies ;
  • deux appels simultanés sur le même document donnent le même aperçu ;
  • un compte ne retrouve jamais les pages d'un autre (clé cloisonnée) ;
  • un calque allumé ou éteint donne deux images (clé = pixels rendus) ;
  • rotation et cadrage conservés ; verrou final : aucune page visée avec texte ;
  • cache coupé : aucun dossier ; plafond none : rien d'effacé ;
  • disque sous la réserve : rien n'est écrit, l'aperçu part quand même.

Exécution :  backend/venv/Scripts/python.exe -X utf8 backend/tests/test_cache_filigrane.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time

import racine  # noqa: F401  -- met backend/ sur le chemin

import fitz                                               # noqa: E402

from app.services import stockage                         # noqa: E402
from app.services import trial_preview as tp              # noqa: E402

FORMATS = [(595, 842), (842, 595), (612, 792), (720, 540)]


def _pdf(textes: list[str]) -> bytes:
    doc = fitz.open()
    for i, t in enumerate(textes):
        w, h = FORMATS[i % len(FORMATS)]
        page = doc.new_page(width=w, height=h)
        page.insert_text((72, 120), t, fontsize=28)
        page.draw_rect(fitz.Rect(60, 200, 300, 400), color=(0.2, 0.3, 0.8), fill=(0.9, 0.9, 0.3))
    try:
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()


def _greffer(pdf: bytes, numero: int, texte: str) -> bytes:
    """Remplace la page `numero` (1-basé) comme le fait l'aperçu progressif."""
    src = fitz.open(stream=pdf, filetype="pdf")
    rect = src[numero - 1].rect
    neuf = fitz.open()
    p = neuf.new_page(width=rect.width, height=rect.height)
    p.insert_text((72, 120), texte, fontsize=28)
    src.delete_page(numero - 1)
    src.insert_pdf(neuf, start_at=numero - 1)
    try:
        return src.tobytes(garbage=3, deflate=True)
    finally:
        src.close()
        neuf.close()


def _textes(pdf: bytes) -> list[str]:
    with fitz.open(stream=pdf, filetype="pdf") as d:
        return [p.get_text().strip() for p in d]


def _formats(pdf: bytes) -> list[tuple[float, float]]:
    with fitz.open(stream=pdf, filetype="pdf") as d:
        return [(round(p.rect.width), round(p.rect.height)) for p in d]


def _pixels(pdf: bytes) -> list[bytes]:
    with fitz.open(stream=pdf, filetype="pdf") as d:
        return [p.get_pixmap(dpi=40, alpha=False).samples for p in d]


class _Compteur:
    """Compte les pages réellement fabriquées (absentes du cache)."""

    def __init__(self):
        self.n = 0
        self._vrai = tp._fabriquer

    def __enter__(self):
        def compte(*a, **k):
            self.n += 1
            return self._vrai(*a, **k)
        tp._fabriquer = compte
        return self

    def __exit__(self, *exc):
        tp._fabriquer = self._vrai


TEXTES = ["SECRET-un", "SECRET-deux", "SECRET-trois", "SECRET-quatre"]


def _rast(pdf, *a, portee="compte-test", **k):
    """Les appels de l'application passent toujours le compte (voir
    test_appels_avec_portee) ; sans lui, aucun cache."""
    return tp.rasterize_for_trial(pdf, *a, portee=portee, **k)


def test_deuxieme_appel_sans_fabrication(dossier):
    pdf = _pdf(TEXTES)
    with _Compteur() as c:
        premier = _rast(pdf)
        assert c.n == 4, c.n
        second = _rast(pdf)
        assert c.n == 4, f"refait {c.n - 4} page(s) au second appel"
    assert _pixels(premier) == _pixels(second)
    assert all(not t for t in _textes(second)), _textes(second)


def test_greffe_seule_refaite(dossier):
    pdf = _pdf(TEXTES)
    _rast(pdf)
    greffe = _greffer(pdf, 3, "TRADUIT-trois")
    with _Compteur() as c:
        sortie = _rast(greffe)
    assert c.n == 1, f"{c.n} page(s) refaite(s), 1 attendue"
    # La page greffée montre bien le nouveau contenu, pas l'ancienne entrée.
    assert _pixels(sortie)[2] != _pixels(_rast(pdf))[2]


def test_pages_visees_sans_texte(dossier):
    pdf = _pdf(TEXTES)
    for _ in range(2):                       # sans puis avec cache
        sortie = _rast(pdf, pages=[2, 4])
        t = _textes(sortie)
        assert t[1] == "" and t[3] == "", t
        assert t[0] == "SECRET-un" and t[2] == "SECRET-trois", t
        assert _formats(sortie) == _formats(pdf)


def test_meme_image_sans_cache(dossier):
    pdf = _pdf(TEXTES)
    _rast(pdf)
    avec = _rast(pdf)
    tp.ACTIF = False
    try:
        sans = _rast(pdf)
    finally:
        tp.ACTIF = True
    assert _pixels(avec) == _pixels(sans)
    assert _formats(avec) == _formats(sans) == _formats(pdf)
    assert all(not t for t in _textes(sans))


def test_entree_abimee_refaite(dossier):
    pdf = _pdf(TEXTES[:1])
    bon = _rast(pdf)
    entrees = [n for n in os.listdir(dossier) if n.endswith(".pdf")]
    assert len(entrees) == 1, entrees
    chemin = os.path.join(dossier, entrees[0])
    for abime in (b"", b"%PDF-1.7 tronque", _pdf(["SECRET-intrus"])):
        with open(chemin, "wb") as f:
            f.write(abime)
        with _Compteur() as c:
            sortie = _rast(pdf)
        assert c.n == 1, f"entrée abîmée servie ({abime[:12]!r})"
        assert _textes(sortie) == [""] and _pixels(sortie) == _pixels(bon)


def test_ecriture_impossible(dossier):
    pdf = _pdf(TEXTES[:2])
    vrai = tp._ecrire_atomique

    def refuse(*a, **k):
        raise OSError(28, "No space left on device")
    tp._ecrire_atomique = refuse
    try:
        sortie = _rast(pdf)
    finally:
        tp._ecrire_atomique = vrai
    assert _textes(sortie) == ["", ""]
    assert not [n for n in os.listdir(dossier) if n.endswith(".pdf")]


def test_decor_change_la_cle(dossier):
    with fitz.open(stream=_pdf(TEXTES[:1]), filetype="pdf") as d:
        avant = tp.cle_page(d[0])
        assert avant == tp.cle_page(d[0])
        assert avant != tp.cle_page(d[0], tp.TRIAL_DPI + 1)
        assert avant != tp.cle_page(d[0], portee="autre-compte")
        vrai = tp._MARK_OPACITY
        tp._MARK_OPACITY = vrai + 0.01
        tp._signature.cache_clear()
        try:
            assert tp.cle_page(d[0]) != avant
        finally:
            tp._MARK_OPACITY = vrai
            tp._signature.cache_clear()
        assert tp.cle_page(d[0]) == avant


def test_borne_de_taille(dossier):
    pdf = _pdf(TEXTES)
    _rast(pdf)
    noms = sorted(n for n in os.listdir(dossier) if n.endswith(".pdf"))
    assert len(noms) == 4, noms
    tailles = {n: os.path.getsize(os.path.join(dossier, n)) for n in noms}
    # Âges échelonnés ; la plus ancienne est ensuite RELUE, donc gardée.
    for age, n in enumerate(noms):
        t = time.time() - 1000 + age * 100
        os.utime(os.path.join(dossier, n), (t, t))
    with fitz.open(stream=pdf, filetype="pdf") as d:
        cles = {tp.cle_page(d[i], portee="compte-test") + ".pdf": i + 1 for i in range(4)}
    _rast(pdf, pages=[cles[noms[0]]])
    borne = sum(tailles.values()) - tailles[noms[1]] // 2
    efface = tp.borner(borne, dossier)
    restants = set(os.listdir(dossier))
    assert efface == 1 and noms[1] not in restants, (efface, restants)
    assert noms[0] in restants


def test_appels_simultanes(dossier):
    pdf = _pdf(TEXTES)
    attendu = _pixels(_rast(pdf))
    shutil.rmtree(dossier)
    os.makedirs(dossier)
    sorties, erreurs = [], []

    def appel():
        try:
            sorties.append(_rast(pdf))
        except Exception as e:  # noqa: BLE001
            erreurs.append(e)
    fils = [threading.Thread(target=appel) for _ in range(4)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    assert not erreurs, erreurs
    assert all(_pixels(s) == attendu for s in sorties)
    assert not [n for n in os.listdir(dossier) if not n.endswith(".pdf")], os.listdir(dossier)


def test_comptes_cloisonnes(dossier):
    pdf = _pdf(TEXTES)
    _rast(pdf, portee="compte-a")
    with _Compteur() as c:
        _rast(pdf, portee="compte-b")
        assert c.n == 4, f"{c.n} page(s) refaite(s) pour un autre compte, 4 attendues"
        _rast(pdf, portee="compte-a")
        assert c.n == 4, "le compte A n'a pas retrouvé ses pages"


def _pdf_calque(visible: bool) -> bytes:
    doc = fitz.open()
    oc = doc.add_ocg("calque", on=visible)
    page = doc.new_page(width=595, height=842)
    page.draw_rect(fitz.Rect(100, 100, 400, 400), color=(0, 0, 0), fill=(0, 0, 0), oc=oc)
    try:
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()


def test_calque_change_l_image(dossier):
    allume = _rast(_pdf_calque(True))
    with _Compteur() as c:
        eteint = _rast(_pdf_calque(False))
    assert c.n == 1, "page au calque éteint servie depuis l'entrée du calque allumé"
    assert _pixels(allume) != _pixels(eteint)


def test_rotation_et_cadrage(dossier):
    doc = fitz.open()
    for rot in (0, 90, 270):
        p = doc.new_page(width=595, height=842)
        p.insert_text((72, 120), f"SECRET-{rot}", fontsize=28)
        p.set_rotation(rot)
    doc[0].set_cropbox(fitz.Rect(50, 50, 400, 600))
    pdf = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    for _ in range(2):                       # sans puis avec cache
        sortie = _rast(pdf)
        assert _formats(sortie) == _formats(pdf), (_formats(sortie), _formats(pdf))
        assert all(not t for t in _textes(sortie))


def test_verrou_final(dossier):
    pdf = _pdf(TEXTES[:1])
    vrai = tp._lire
    tp._lire = lambda cle, rect: _pdf(["SECRET-piege"])
    try:
        _rast(pdf)
    except RuntimeError:
        return
    finally:
        tp._lire = vrai
    raise AssertionError("page avec texte livrée")


def test_cache_coupe(dossier):
    os.rmdir(dossier)
    tp.ACTIF = False
    sortie = _rast(_pdf(TEXTES[:1]))
    assert _textes(sortie) == [""]
    assert not os.path.exists(dossier), "cache coupé : dossier créé"


def test_plafond_aucun(dossier):
    _rast(_pdf(TEXTES))
    vrai = tp.FILIGRANE_CACHE_MAX_BYTES
    tp.FILIGRANE_CACHE_MAX_BYTES = None
    try:
        assert tp.borner() == 0
    finally:
        tp.FILIGRANE_CACHE_MAX_BYTES = vrai
    assert len(os.listdir(dossier)) == 4


def test_disque_presque_plein(dossier):
    stockage.DISQUE_LIBRE_MIN_MO = 10 ** 9   # toujours « insuffisant »
    try:
        sortie = _rast(_pdf(TEXTES[:2]))
    finally:
        stockage.DISQUE_LIBRE_MIN_MO = 0        # valeur de run(), rétablie à la fin
    assert _textes(sortie) == ["", ""]
    assert not os.listdir(dossier), os.listdir(dossier)


def test_sans_portee_aucun_cache(dossier):
    sortie = _rast(_pdf(TEXTES[:2]), portee=None)
    assert _textes(sortie) == ["", ""]
    assert not os.listdir(dossier), "page gardée sans compte : partagée entre comptes"


def test_appels_avec_portee(dossier):
    import re
    app = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app")
    vus = 0
    for base, _, noms in os.walk(app):
        for nom in noms:
            if not nom.endswith(".py") or nom == "trial_preview.py":
                continue
            src = open(os.path.join(base, nom), encoding="utf-8").read()
            for m in re.finditer(r"\(rasterize_for_trial\b|\brasterize_for_trial\(", src):
                debut = src.rfind("\n", 0, m.start()) + 1
                niveau, fin = 0, debut
                for fin in range(debut, len(src)):   # instruction entière
                    niveau += {"(": 1, ")": -1}.get(src[fin], 0)
                    if niveau == 0 and src[fin] == "\n" and fin > m.start():
                        break
                vus += 1
                assert "portee=" in src[debut:fin], f"{nom} : {src[debut:fin]!r} sans portee="
    assert vus >= 4, f"{vus} appel(s) trouvé(s), 4 attendus"


def test_purge_cadencee(dossier):
    appels = []
    vrai_borner, vrai_dernier = tp.borner, tp._derniere_purge
    tp.borner = lambda *a, **k: appels.append(1) or 0
    try:
        tp._derniere_purge = 0.0
        tp._borner_parfois(); tp._borner_parfois()
        assert len(appels) == 1, f"{len(appels)} purges en moins de 10 min"
        tp._derniere_purge -= tp.PURGE_TOUS_S + 1
        tp._borner_parfois()
        assert len(appels) == 2
    finally:
        tp.borner, tp._derniere_purge = vrai_borner, vrai_dernier


def test_reglage_du_plafond(dossier):
    import subprocess
    racine = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import app.config as c; import sys; "
            "sys.stdout.write(repr(c.FILIGRANE_CACHE_MAX_BYTES))")
    for valeur, attendu in (("none", "None"), ("0", "None"), ("", str(300 * 1024 * 1024)),
                            ("12", str(12 * 1024 * 1024)), ("douze", "RuntimeError")):
        env = dict(os.environ, FILIGRANE_CACHE_MAX_MO=valeur)
        r = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=racine,
                           env=env, capture_output=True, text=True, timeout=120)
        obtenu = r.stdout.strip() if r.returncode == 0 else (
            "RuntimeError" if "RuntimeError" in r.stderr else r.stderr[-300:])
        assert obtenu == attendu, (valeur, obtenu)


SECRETS_DOC = [b"SECRET-signet", b"SECRET-champ", b"SECRET-titre", b"SECRET-xmp"]


def _pdf_habille() -> bytes:
    """Deux pages ; signets, champ rempli en page 1, métadonnées Info et XMP.
    C'est ce que produit LibreOffice depuis un DOCX traduit : les titres
    traduits deviennent des signets."""
    doc = fitz.open(stream=_pdf(TEXTES[:2]), filetype="pdf")
    w = fitz.Widget()
    w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
    w.field_name = "champ"
    w.field_value = "SECRET-champ"
    w.rect = fitz.Rect(72, 450, 300, 480)
    doc[0].add_widget(w)
    doc.set_toc([[1, "SECRET-signet", 1], [1, "autre", 2]])
    doc.set_metadata({"title": "SECRET-titre", "subject": "SECRET-titre"})
    doc.set_xml_metadata("<x:xmpmeta xmlns:x='adobe:ns:meta/'>SECRET-xmp</x:xmpmeta>")
    try:
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()


def test_habillage_purge(dossier):
    for pages in ([1], None):
        sortie = _rast(_pdf_habille(), pages)
        with fitz.open(stream=sortie, filetype="pdf") as d:
            brut = d.tobytes(expand=255)
            assert not d.get_toc(), d.get_toc()
            assert not d.get_xml_metadata().strip()
            assert not any(v for k, v in d.metadata.items()
                           if k not in ("format", "encryption")), d.metadata
            assert not d.is_form_pdf
        fuites = [s for s in SECRETS_DOC if s in brut]
        assert not fuites, (pages, fuites)
    # Page non visée : copie conforme, son texte reste.
    assert _textes(_rast(_pdf_habille(), [1]))[1] == TEXTES[1]


def test_aucune_page_visee_rien_touche(dossier):
    pdf = _pdf_habille()
    sortie = _rast(pdf, [])
    with fitz.open(stream=sortie, filetype="pdf") as d:
        assert d.get_toc()[0][1] == "SECRET-signet"


def test_verrou_habillage(dossier):
    vrai = tp._purger
    tp._purger = lambda doc: None
    try:
        _rast(_pdf_habille(), [1])
    except RuntimeError:
        return
    finally:
        tp._purger = vrai
    raise AssertionError("signets ou métadonnées livrés")


def run() -> bool:
    ok = True
    vrai_dossier, vrai_actif = tp.DOSSIER, tp.ACTIF
    # Réserve de disque neutralisée : ce poste peut être presque plein, et
    # test_disque_presque_plein la règle lui-même.
    stockage.DISQUE_LIBRE_MIN_MO = 0
    for nom, f in [("deuxième appel sans fabrication", test_deuxieme_appel_sans_fabrication),
                   ("greffe : seule la page greffée est refaite", test_greffe_seule_refaite),
                   ("pages visées sans texte, autres intactes", test_pages_visees_sans_texte),
                   ("même image avec ou sans cache", test_meme_image_sans_cache),
                   ("entrée abîmée refaite", test_entree_abimee_refaite),
                   ("écriture impossible", test_ecriture_impossible),
                   ("décor modifié : nouvelle clé", test_decor_change_la_cle),
                   ("borne de taille", test_borne_de_taille),
                   ("appels simultanés", test_appels_simultanes),
                   ("comptes cloisonnés", test_comptes_cloisonnes),
                   ("calque allumé / éteint : deux images", test_calque_change_l_image),
                   ("rotation et cadrage conservés", test_rotation_et_cadrage),
                   ("verrou final : jamais de texte livré", test_verrou_final),
                   ("cache coupé : aucun dossier", test_cache_coupe),
                   ("plafond none : rien d'effacé", test_plafond_aucun),
                   ("disque presque plein : rien d'écrit", test_disque_presque_plein),
                   ("sans compte : aucun cache", test_sans_portee_aucun_cache),
                   ("appels de l'application : portee= partout", test_appels_avec_portee),
                   ("purge au plus toutes les 10 min", test_purge_cadencee),
                   ("FILIGRANE_CACHE_MAX_MO : none, 0, vide, 12, invalide", test_reglage_du_plafond),
                   ("signets, champs, métadonnées purgés", test_habillage_purge),
                   ("aucune page visée : rien touché", test_aucune_page_visee_rien_touche),
                   ("verrou final : jamais d'habillage livré", test_verrou_habillage)]:
        dossier = tempfile.mkdtemp(prefix="cache_filigrane_test_")
        tp.DOSSIER, tp.ACTIF = dossier, True
        try:
            f(dossier)
            print(f"  OK     {nom}")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  ÉCHEC  {nom}   [{type(e).__name__}: {e}]")
        finally:
            tp.DOSSIER, tp.ACTIF = vrai_dossier, vrai_actif
            shutil.rmtree(dossier, ignore_errors=True)
    return ok


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
