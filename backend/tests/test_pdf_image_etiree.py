"""Image ÉTIRÉE dans son cadre : le rendu la pose aux dimensions de l'original.

Catalogue Toyota 2026, page 3 : un portrait de 211×191 pixels est posé, étiré,
dans un cadre de 69×58 pt, par-dessus un rectangle rouge de même taille.
`insert_image` garde par défaut les proportions des pixels : le portrait
ressortait plus étroit et le rouge dépassait de chaque côté (9.2).
Ce que ce test défend :
  - la pose rendue occupe exactement le cadre de l'original ;
  - aucun pixel du fond ne dépasse au bord de l'image ;
  - même chose pour une image découpée (clip) et pour une image posée deux fois.

Exécution :  cd backend && venv/Scripts/python.exe tests/test_pdf_image_etiree.py
"""
from __future__ import annotations
import os
import shutil
import sys
import tempfile

import racine  # noqa: F401  -- met backend/ sur le chemin

import fitz                                                    # noqa: E402
from engines.pdf.engine import PDFObjectEngine                 # noqa: E402

CADRE = fitz.Rect(100, 100, 169, 158)         # 69×58 pt, comme le portrait
CADRE_2 = fitz.Rect(200, 100, 269, 158)       # même image, deuxième place
CADRE_CLIP = fitz.Rect(100, 200, 169, 258)    # découpé par un clip plus large


def _pdf_synthetique(path: str) -> None:
    blanc = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 211, 191), False)
    blanc.clear_with(255)
    doc = fitz.open()
    p = doc.new_page(width=300, height=300)
    for r in (CADRE, CADRE_2, CADRE_CLIP):
        p.draw_rect(r, color=None, fill=(1, 0, 0))
    x = p.insert_image(CADRE, pixmap=blanc, keep_proportion=False)
    p.insert_image(CADRE_2, xref=x, keep_proportion=False)
    # Découpe : un clip rectangulaire plus large que le cadre.
    p.insert_image(CADRE_CLIP, xref=x, keep_proportion=False)
    doc.save(path)
    doc.close()
    # Encadre la dernière pose d'un clip (q re W n … Q).
    doc = fitz.open(path)
    pg = doc[0]
    dernier = pg.get_contents()[-1]
    corps = doc.xref_stream(dernier)
    h = pg.rect.height
    clip = (f"q {CADRE_CLIP.x0 - 5} {h - CADRE_CLIP.y1 - 5} "
            f"{CADRE_CLIP.width + 10} {CADRE_CLIP.height + 10} re W n\n")
    doc.update_stream(dernier, clip.encode() + corps + b"\nQ\n")
    doc.saveIncr()
    doc.close()


def _rendre(src: str, out: str) -> None:
    eng = PDFObjectEngine()
    d = fitz.open(src)
    o = fitz.open()
    data = {"pages": [], "fonts": eng._extract_fonts(d)}
    eng._build_fonts(data)
    pd = eng.extract_page_data(d, 0, d[0], embed_images=True)
    eng.render_page_into(o, pd)
    o.save(out)
    o.close()
    d.close()


def _rouge_au_bord(page: fitz.Page, cadre: fitz.Rect) -> int:
    """Pixels rouges à l'intérieur du cadre (l'image blanche doit tout couvrir)."""
    pix = page.get_pixmap(dpi=144, clip=cadre)
    n = 0
    for xx in range(pix.width):
        for yy in range(pix.height):
            r, g, b = pix.pixel(xx, yy)[:3]
            if r > 200 and g < 80 and b < 80:
                n += 1
    return n


def run() -> int:
    checks = []

    def ok(nom, cond, detail=""):
        checks.append((nom, bool(cond), detail))

    tmp = tempfile.mkdtemp(prefix="imgetiree_")
    try:
        src = os.path.join(tmp, "original.pdf")
        out = os.path.join(tmp, "rendu.pdf")
        _pdf_synthetique(src)
        _rendre(src, out)
        with fitz.open(src) as o, fitz.open(out) as t:
            po, pt = o[0], t[0]
            for nom, cadre in (("cadre", CADRE), ("deuxième pose", CADRE_2),
                               ("pose découpée", CADRE_CLIP)):
                ok(f"TÉMOIN  original sans rouge visible ({nom})",
                   _rouge_au_bord(po, cadre) == 0)
                rouges = _rouge_au_bord(pt, cadre)
                ok(f"rendu sans rouge au bord de l'image ({nom})",
                   rouges == 0, f"{rouges} px rouges")
            poses = sorted(tuple(round(v, 1) for v in b["bbox"])
                           for b in pt.get_image_info())
            attendu = sorted(tuple(round(v, 1) for v in r)
                             for r in (CADRE, CADRE_2, CADRE_CLIP))
            ok("poses aux dimensions exactes de l'original", poses == attendu,
               f"{poses}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    for nom, cond, detail in checks:
        print(f"  {'OK  ' if cond else 'ECHEC'}  {nom}"
              + (f"   [{detail}]" if detail and not cond else ""))
    passe = sum(1 for _, c, _ in checks if c)
    print(f"\n  {passe}/{len(checks)}\n")
    return 0 if passe == len(checks) else 1


if __name__ == "__main__":
    sys.exit(run())
