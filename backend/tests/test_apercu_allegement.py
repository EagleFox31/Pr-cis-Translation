"""Aperçu de l'original PPTX : allègement des modèles et conversion par lots.

Ce que ce fichier verrouille :

1. `alleger_pptx` retire les modèles de mise en page qu'aucune diapositive
   n'utilise (LibreOffice les importe tous : 12 s par conversion au lieu de 4
   sur un deck réel), sans toucher aux diapositives ni à leur ordre.
2. Un fichier illisible est rendu tel quel : l'aperçu ralentit, il ne casse pas.
3. `_convertir` par lots de `DIAPOS_PAR_CONVERSION` : une diapositive masquée
   AU MILIEU d'un lot (LibreOffice ne l'exporte pas) devient une page blanche à
   SA place ; la page n reste la diapositive n.
4. Le numéro de diapositive porté par une zone de texte du modèle suit la règle
   de PowerPoint (`firstSlideNum` + rang), en lots comme d'un coup. LibreOffice,
   lui, numérote d'après la position dans le fichier converti et ignore
   `firstSlideNum` : sans correction, la 12e diapositive afficherait « 2 ».

Le PPTX est synthétique (python-pptx). Requiert LibreOffice.
Exécution :  backend/venv/Scripts/python.exe tests/test_apercu_allegement.py
"""
from __future__ import annotations

import os
import sys
import zipfile
from io import BytesIO

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import fitz
from pptx import Presentation

from app.services import office

NB = 25                 # > DIAPOS_D_UN_COUP : passe par les lots
MASQUEES = {4, 15}      # au milieu du 1er et du 2e lot
PREMIER = 0             # firstSlideNum : la 1re diapositive affiche « 0 »

# Zone de texte (pas un espace réservé) d'un modèle : s'affiche sur chaque diapo.
_NUMERO = (
    '<p:sp xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
    '<p:nvSpPr><p:cNvPr id="99" name="Numero"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
    '<p:spPr><a:xfrm><a:off x="7500000" y="6200000"/><a:ext cx="1400000" cy="500000"/></a:xfrm>'
    '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
    '<p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:rPr lang="fr-FR"/><a:t>No </a:t></a:r>'
    '<a:fld id="{B6F15528-21DE-4FAA-801E-634DDDAF4B2B}" type="slidenum">'
    '<a:rPr lang="fr-FR"/><a:t>&#8249;#&#8250;</a:t></a:fld></a:p></p:txBody></p:sp>')


def _deck(nb: int = NB, masquees: set[int] = MASQUEES) -> bytes:
    from lxml import etree
    prs = Presentation()   # modèle par défaut : 11 modèles de mise en page
    prs.part._element.set("firstSlideNum", str(PREMIER))
    for layout in (prs.slide_layouts[0], prs.slide_layouts[1]):
        layout._element.cSld.spTree.append(etree.fromstring(_NUMERO))
    for i in range(1, nb + 1):
        s = prs.slides.add_slide(prs.slide_layouts[i % 2])   # 2 modèles servent
        s.shapes.title.text = f"Diapo {i}"
        if i in masquees:
            s._element.set("show", "0")
    out = BytesIO()
    prs.save(out)
    return out.getvalue()


def _layouts(data: bytes) -> int:
    with zipfile.ZipFile(BytesIO(data)) as z:
        return sum(1 for n in z.namelist()
                   if n.startswith("ppt/slideLayouts/slideLayout") and n.endswith(".xml"))


def main() -> int:
    echecs = []

    def ok(cond: bool, quoi: str) -> None:
        print(("  OK   " if cond else "  ECHEC ") + quoi)
        if not cond:
            echecs.append(quoi)

    brut = _deck()
    allege = office.alleger_pptx(brut)
    ok(_layouts(brut) == 11 and _layouts(allege) == 2,
       f"modèles inutilisés retirés ({_layouts(brut)} -> {_layouts(allege)})")
    prs = Presentation(BytesIO(allege))
    ok([s.shapes.title.text for s in prs.slides] == [f"Diapo {i}" for i in range(1, NB + 1)],
       "diapositives intactes et dans l'ordre après allègement")
    ok(office.alleger_pptx(b"pas un zip") == b"pas un zip", "fichier illisible rendu tel quel")
    ok(office.alleger_pptx(allege) == allege, "deck déjà allégé rendu tel quel")
    ok([i for i, m in enumerate(office._diapos_masquees(brut), 1) if m] == sorted(MASQUEES),
       "diapositives masquées repérées")

    for nb, masquees, chemin in ((NB, MASQUEES, "lots"), (5, set(), "d'un coup")):
        pdf = fitz.open(stream=office._convertir(_deck(nb, masquees), "pptx"), filetype="pdf")
        ok(pdf.page_count == nb, f"{chemin} : {pdf.page_count} pages pour {nb} diapositives")
        for i in range(min(nb, pdf.page_count)):
            texte = sorted(pdf[i].get_text().split("\n")[:-1])
            attendu = [] if i + 1 in masquees else sorted([f"Diapo {i + 1}", f"No {PREMIER + i}"])
            ok(texte == attendu, f"{chemin}, page {i + 1} : {texte or 'blanche'}")

    print(f"\n{len(echecs)} échec(s)")
    return 1 if echecs else 0


if __name__ == "__main__":
    sys.exit(main())
