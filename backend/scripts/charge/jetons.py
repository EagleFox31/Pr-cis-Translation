"""Écrit jetons.json (JWT des 20 comptes) et les fichiers d'essai. cwd = <backend>.

Les jetons sont signés directement : la connexion est limitée à 10/min par IP.
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import commun  # noqa: E402

os.environ.update(commun.env_serveur())
sys.path.insert(0, os.getcwd())


async def main():
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.models.user import User
    from app.core.security import create_access_token
    eng = create_async_engine(os.environ["DATABASE_URL"])
    async with async_sessionmaker(eng)() as s:
        users = (await s.execute(select(User).where(User.email.in_(commun.comptes())))).scalars().all()
        jetons = [create_access_token(u.id, u.email) for u in users]
        libres = (await s.execute(select(User).where(User.email.in_(commun.comptes_libres())))).scalars().all()
        jetons_libres = [create_access_token(u.id, u.email) for u in libres]
    await eng.dispose()
    data = {"jetons": jetons, "jetons_libres": jetons_libres, "api_key": os.environ["FRONTEND_API_KEY"]}
    (commun.ICI / "jetons.json").write_text(json.dumps(data), encoding="utf-8")


def fichiers():
    import fitz
    petit = commun.ICI / "petit.pdf"
    if not petit.exists():
        d = fitz.open()
        for i in range(3):
            p = d.new_page()
            p.insert_text((72, 100), f"Page {i+1}. The quarterly report shows steady growth.", fontsize=12)
            p.insert_text((72, 130), "Revenue increased by twelve percent compared to last year.", fontsize=12)
        d.save(petit)
    gros = commun.ICI / "gros.pdf"
    if not gros.exists():
        d = fitz.open()
        p = d.new_page()
        p.insert_text((72, 100), "Annual report with a large attachment.", fontsize=12)
        d.embfile_add("annexe.bin", os.urandom(99 * 2**20))
        d.save(gros)
    lourd = commun.ICI / "lourd.pdf"   # S5 : 40 pages, une image chacune
    if not lourd.exists():
        d = fitz.open()
        for i in range(40):
            p = d.new_page()
            p.insert_text((72, 80), f"Section {i+1}. Field inspection results and comments.", fontsize=12)
            motif = bytes((i * 37 + x) % 256 for x in range(240))
            pix = fitz.Pixmap(fitz.csRGB, 1200, 900, motif * (1200 * 900 * 3 // 240), False)
            p.insert_image(fitz.Rect(72, 110, 520, 450), pixmap=pix)
        d.save(lourd, deflate=True)
    diapos = commun.ICI / "diapos.pptx"   # S4 et S7 : 75 diapositives
    if not diapos.exists():
        from pptx import Presentation
        from pptx.util import Inches
        pr = Presentation()
        for i in range(75):
            s = pr.slides.add_slide(pr.slide_layouts[1])
            s.shapes.title.text = f"Quarterly review, part {i+1}"
            s.placeholders[1].text = "Sales grew in every region.\nCosts stayed under control."
            s.shapes.add_textbox(Inches(1), Inches(6), Inches(6), Inches(1)).text = "Prepared by the finance team."
        pr.save(diapos)
    rapport = commun.ICI / "rapport.docx"   # S7 : document Word de 12 pages environ
    if not rapport.exists():
        from docx import Document
        doc = Document()
        for i in range(12):
            doc.add_heading(f"Chapter {i+1}", level=1)
            for _ in range(6):
                doc.add_paragraph("The committee reviewed the annual budget and approved the new "
                                  "maintenance plan for the regional offices. " * 3)
            doc.add_page_break()
        doc.save(rapport)


asyncio.run(main())
fichiers()
print("jetons et fichiers prêts")
