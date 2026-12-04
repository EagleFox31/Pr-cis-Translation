"""Texte rendu ENTRE les balises : gardé à la réinjection, sans espace doublée.

Cas mesuré : le titre « [[0]]TECHNICAL [[/0]][[1]]TRAINING [[/1]][[2]]CATALOGUE[[/2]] »
revenait avec les espaces hors balises, et le PDF affichait
« CATALOGUEDESFORMATIONS ».
"""
from __future__ import annotations

import racine  # noqa: F401  -- met backend/ sur le chemin

from lxml import etree

from engines import runtags

TITRE = ["TECHNICAL ", "TRAINING ", "CATALOGUE"]
REPONSE = "[[0]]CATALOGUE[[/0]] [[1]]DES[[/1]] [[2]]FORMATIONS[[/2]]"


def _texte(parts, traduit):
    m = runtags.morceaux(traduit, parts)
    return "".join(m[i] for i in sorted(m))


# ── La règle ──────────────────────────────────────────────────────────────

def test_espace_entre_balises_gardee_si_l_original_en_avait_une():
    assert _texte(TITRE, REPONSE) == "CATALOGUE DES FORMATIONS"


def test_espace_deja_dans_le_document_non_doublee():
    # Word : « Bonjour » | run « ␣ » non envoyé | « monde ».
    assert _texte(["Bonjour", "monde"], "[[0]]Hello[[/0]] [[1]]world[[/1]]") == "Helloworld"


def test_mot_coupe_en_deux_styles_non_coupe():
    assert _texte(["Sous-", "titre"], "[[0]]Sub-[[/0]] [[1]]title[[/1]]") == "Sub-title"


def test_ordre_change_espace_toujours_gardee():
    m = runtags.morceaux("[[1]]rouge[[/1]] [[0]]voiture[[/0]]", ["red", "car"])
    assert m == {1: "rouge ", 0: "voiture"}


def test_jamais_d_espace_en_double():
    assert _texte(TITRE, "[[0]]A [[/0]] [[1]]B[[/1]]  [[2]] C[[/2]]") == "A B C"


def test_mot_hors_balise_rattache_au_morceau_precedent():
    m = runtags.morceaux("[[0]]Note[[/0]] : [[1]]important[[/1]]", ["Note", " : important"])
    assert m == {0: "Note : ", 1: "important"}


def test_texte_avant_la_premiere_balise_rattache_au_premier():
    m = runtags.morceaux("  « [[0]]Titre[[/0]][[1]] fin[[/1]]", ["Title", " end"])
    assert m == {0: "« Titre", 1: " fin"}


def test_texte_apres_la_derniere_balise_rattache_au_dernier():
    m = runtags.morceaux("[[0]]Bonjour[[/0]][[1]] monde[[/1]] ! ", ["Hello", " world"])
    assert m == {0: "Bonjour", 1: " monde !"}


def test_balise_orpheline_jamais_affichee():
    m = runtags.morceaux("[[0]]A[[/0]] [[3]]x [[1]]B[[/1]]", ["a ", "b"])
    assert m == {0: "A x ", 1: "B"}


def test_reponse_sans_balise_inchangee():
    assert runtags.morceaux("texte nu", ["a"]) == {}


def test_espaces_dans_les_balises_resultat_inchange():
    r = "[[0]]CATALOGUE [[/0]][[1]]DES [[/1]][[2]]FORMATIONS[[/2]]"
    assert runtags.morceaux(r, TITRE) == runtags.parse(r)


def test_sources_inconnues_espace_gardee():
    assert _texte(None, "[[0]]A[[/0]] [[1]]B[[/1]]") == "A B"


def test_controles_inchanges():
    assert runtags.parse(REPONSE) == {0: "CATALOGUE", 1: "DES", 2: "FORMATIONS"}
    assert runtags.conforme(3, REPONSE)


# ── Un test par moteur ────────────────────────────────────────────────────

def test_powerpoint_et_excel_par_repartir():
    assert "".join(runtags.repartir(TITRE, REPONSE)) == "CATALOGUE DES FORMATIONS"


def test_excel_noeuds_t():
    from engines.xlsx.engine import XLSXTranslatorEngine
    noeuds = [etree.Element("t") for _ in TITRE]
    for n, s in zip(noeuds, TITRE):
        n.text = s
    XLSXTranslatorEngine._repartir(noeuds, REPONSE)
    assert "".join(n.text for n in noeuds) == "CATALOGUE DES FORMATIONS"


W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _paragraphe_word(textes):
    p = etree.Element(f"{{{W}}}p")
    for t in textes:
        r = etree.SubElement(p, f"{{{W}}}r")
        etree.SubElement(r, f"{{{W}}}t").text = t
    return p


def _lire_word(p):
    return "".join(t.text or "" for t in p.iter(f"{{{W}}}t"))


def test_word_espace_entre_balises():
    from engines.docx.engine import DOCXTranslatorEngine
    p = _paragraphe_word(TITRE)
    DOCXTranslatorEngine()._inject_paragraph(p, REPONSE)
    assert _lire_word(p) == "CATALOGUE DES FORMATIONS"


def test_word_run_espace_seule_pas_de_double_espace():
    from engines.docx.engine import DOCXTranslatorEngine
    p = _paragraphe_word(["Bonjour", " ", "monde"])
    DOCXTranslatorEngine()._inject_paragraph(p, "[[0]]Hello[[/0]] [[1]]world[[/1]]")
    assert _lire_word(p) == "Hello world"


def test_pdf_segments(monkeypatch):
    from engines.pdf.engine import PDFObjectEngine
    moteur = PDFObjectEngine.__new__(PDFObjectEngine)
    monkeypatch.setattr(PDFObjectEngine, "_sources_balisees", staticmethod(lambda el: TITRE))
    monkeypatch.setattr(PDFObjectEngine, "_seg_from_meta", lambda self, m, txt: txt)
    el = {"tr_tagged": REPONSE, "tr_segments": [{}, {}, {}]}
    assert "".join(moteur._parse_translated_segments(el)) == "CATALOGUE DES FORMATIONS"
