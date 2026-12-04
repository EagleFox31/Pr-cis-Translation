"""SmartArt : la traduction du modèle (dataN.xml) est recopiée dans le dessin
mis en cache (drawingN.xml), celui qu'affichent LibreOffice et l'aperçu.

Cas tirés de la présentation Academy 2026 (CHECKLIST 9.6) : une forme dessinée
dont le `modelId` désigne un autre élément que celui de son texte, libellés
répétés, texte sans équivalent. Voir docs/etude-smartart-dessin.md.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import racine  # noqa: F401  -- met backend/ sur le chemin
from lxml import etree

from engines.pptx import smartart
from engines.pptx.engine import PPTXTranslatorEngine

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
DSP = "http://schemas.microsoft.com/office/drawing/2008/diagram"
RELS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _p(*runs):
    return "<a:p>" + "".join(f'<a:r><a:rPr lang="en-US"/><a:t>{r}</a:t></a:r>' for r in runs) + "</a:p>"


def _data(*paragraphes, rel_id="rId6"):
    pts = "".join(f'<dgm:pt modelId="{{{i}}}"><dgm:t>{p}</dgm:t></dgm:pt>'
                  for i, p in enumerate(paragraphes))
    return (f'<dgm:dataModel xmlns:dgm="{DGM}" xmlns:a="{A}"><dgm:ptLst>{pts}</dgm:ptLst>'
            f'<dgm:extLst><a:ext uri="http://schemas.microsoft.com/office/drawing/2008/diagram">'
            f'<dsp:dataModelExt xmlns:dsp="{DSP}" relId="{rel_id}" minVer="x"/></a:ext>'
            f'</dgm:extLst></dgm:dataModel>')


def _dessin(*paragraphes):
    sps = "".join(f'<dsp:sp modelId="{{9{i}}}"><dsp:txBody>{p}</dsp:txBody></dsp:sp>'
                  for i, p in enumerate(paragraphes))
    return f'<dsp:drawing xmlns:dsp="{DSP}" xmlns:a="{A}"><dsp:spTree>{sps}</dsp:spTree></dsp:drawing>'


def _textes(xml_path):
    return smartart.releve(etree.parse(str(xml_path)).getroot())


def _paquet(tmp, data, dessin):
    """Arborescence minimale : diapositive, relations, modèle et dessin."""
    slides = Path(tmp) / "ppt" / "slides"
    diagrams = Path(tmp) / "ppt" / "diagrams"
    (slides / "_rels").mkdir(parents=True)
    diagrams.mkdir(parents=True)
    (slides / "_rels" / "slide1.xml.rels").write_text(
        f'<Relationships xmlns="{RELS}">'
        f'<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/diagramData" Target="../diagrams/data1.xml"/>'
        f'<Relationship Id="rId6" Type="http://schemas.microsoft.com/office/2007/relationships/diagramDrawing" Target="../diagrams/drawing1.xml"/>'
        f'</Relationships>', encoding="utf-8")
    (diagrams / "data1.xml").write_text(data, encoding="utf-8")
    (diagrams / "drawing1.xml").write_text(dessin, encoding="utf-8")
    rels = etree.parse(str(slides / "_rels" / "slide1.xml.rels"))
    return slides, diagrams / "data1.xml", diagrams / "drawing1.xml", rels


def test_dessin_recoit_la_traduction_du_modele():
    with tempfile.TemporaryDirectory() as tmp:
        slides, data, dessin, rels = _paquet(
            tmp, _data(_p("1"), _p("Sep"), _p("Request subsidiaries")),
            # Ordre différent du modèle, comme dans le fichier réel.
            _dessin(_p("Request subsidiaries"), _p("Sep")))
        tmap = {"slide1_diag_data1_p1": "Sept", "slide1_diag_data1_p2": "Demander aux filiales"}
        assert PPTXTranslatorEngine()._injecter_smartart(data, rels, slides, 1, tmap)
        assert _textes(dessin) == [["Demander aux filiales"], ["Sept"]]
        assert _textes(data) == [["1"], ["Sept"], ["Demander aux filiales"]]


def test_rien_a_traduire_ne_touche_pas_le_dessin():
    with tempfile.TemporaryDirectory() as tmp:
        slides, data, dessin, rels = _paquet(tmp, _data(_p("Sep")), _dessin(_p("Sep")))
        avant = dessin.read_bytes()
        assert not PPTXTranslatorEngine()._injecter_smartart(data, rels, slides, 1, {})
        assert dessin.read_bytes() == avant


def test_sans_lien_vers_le_dessin_le_modele_est_traduit_quand_meme():
    with tempfile.TemporaryDirectory() as tmp:
        slides, data, dessin, rels = _paquet(
            tmp, _data(_p("Sep"), rel_id="rId99"), _dessin(_p("Sep")))
        assert PPTXTranslatorEngine()._injecter_smartart(
            data, rels, slides, 1, {"slide1_diag_data1_p0": "Sept"})
        assert _textes(data) == [["Sept"]]
        assert _textes(dessin) == [["Sep"]]


def _racine(xml):
    return etree.fromstring(xml.encode("utf-8"))


def test_meme_decoupage_run_par_run():
    avant = [["Hello ", "world"]]
    apres = _racine(_dessin(_p("Bonjour ", "monde")))
    dessin = _racine(_dessin(_p("Hello ", "world")))
    assert smartart.recopier(dessin, smartart.table(avant, apres))
    assert smartart.releve(dessin) == [["Bonjour ", "monde"]]


def test_decoupage_different_tout_dans_le_premier_run():
    avant = [["Hello ", "world"]]
    apres = _racine(_dessin(_p("Bonjour ", "monde")))
    dessin = _racine(_dessin(_p("Hello", " ", "world")))
    assert smartart.recopier(dessin, smartart.table(avant, apres))
    assert smartart.releve(dessin) == [["Bonjour monde", "", ""]]


def test_espaces_de_bord_differents():
    avant = [["Certify the skills "]]
    apres = _racine(_dessin(_p("Certifier les compétences ")))
    dessin = _racine(_dessin(_p("Certify the skills")))
    assert smartart.recopier(dessin, smartart.table(avant, apres))
    assert smartart.releve(dessin) == [["Certifier les compétences "]]


def test_texte_sans_equivalent_reste_tel_quel():
    avant = [["Sep"]]
    apres = _racine(_dessin(_p("Sept")))
    dessin = _racine(_dessin(_p("Oct"), _p("")))
    assert not smartart.recopier(dessin, smartart.table(avant, apres))
    assert smartart.releve(dessin) == [["Oct"], [""]]


def test_libelle_repete_garde_la_premiere_traduction():
    avant = [["Jan to Dec"], ["Jan to Dec"]]
    apres = _racine(_dessin(_p("Janv. à déc."), _p("De janvier à décembre")))
    dessin = _racine(_dessin(_p("Jan to Dec"), _p("Jan to Dec")))
    assert smartart.recopier(dessin, smartart.table(avant, apres))
    assert smartart.releve(dessin) == [["Janv. à déc."], ["Janv. à déc."]]


def test_nombre_de_paragraphes_change_aucune_recopie():
    apres = _racine(_dessin(_p("Sept")))
    assert smartart.table([["Sep"], ["Oct"]], apres) == {}
