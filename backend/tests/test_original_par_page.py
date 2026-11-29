"""Original servi page par page (gros PPTX) : `fiche_original`, conversion en
arrière-plan, purge des dossiers de pages, et routes
`/api/documents/{id}/original/pages[/n]` et `/api/preview/pages[/n]`.

LibreOffice est remplacé par un faux convertisseur (une page par diapositive
visible, portant le texte de la diapositive) : le test mesure le rangement des
pages, pas le rendu, comparé au pixel dans le test navigateur.

Exécution :  backend/venv/Scripts/python.exe backend/tests/test_original_par_page.py
Requiert la base PostgreSQL (comme le reste du backend).
"""
from __future__ import annotations
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from io import BytesIO

import racine  # noqa: F401  -- met backend/ sur le chemin

import fitz                                                     # noqa: E402
from pptx import Presentation                                   # noqa: E402
from pptx.util import Inches, Pt                                # noqa: E402
from fastapi.testclient import TestClient                       # noqa: E402
from sqlalchemy.ext.asyncio import (                            # noqa: E402
    create_async_engine, async_sessionmaker, AsyncSession,
)
from sqlalchemy.pool import NullPool                            # noqa: E402
from app.core.database import DATABASE_URL                      # noqa: E402
from app.core.files import get_file_hash                        # noqa: E402
from app.core.security import create_access_token              # noqa: E402
from app.models import Document, User                           # noqa: E402
from app import config as cfg                                   # noqa: E402
from app import create_app                                      # noqa: E402
from app.services import depots, office, stockage               # noqa: E402
import engines.office as moteur_office                          # noqa: E402

_eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
async_session = async_sessionmaker(_eng, class_=AsyncSession, expire_on_commit=False)


def _deck(n: int, masquees: tuple[int, ...] = (), graine: str = "") -> bytes:
    prs = Presentation()
    prs.slide_width, prs.slide_height = Inches(10), Inches(5.625)
    for i in range(1, n + 1):
        s = prs.slides.add_slide(prs.slide_layouts[6])
        tb = s.shapes.add_textbox(Inches(1), Inches(1), Inches(8), Inches(1))
        tb.text_frame.text = f"Diapo {i} {graine}"
        tb.text_frame.paragraphs[0].runs[0].font.size = Pt(28)
        if i in masquees:
            s._element.set("show", "0")
    out = BytesIO()
    prs.save(out)
    return out.getvalue()


class FauxLibreOffice:
    """Une page par diapositive visible, dans l'ordre, avec son texte."""

    def __init__(self, delai: float = 0.3):
        self.delai, self.appels, self.panne = delai, 0, False
        self.mutex = threading.Lock()

    def __call__(self, data: bytes, ext: str) -> bytes:
        with self.mutex:
            self.appels += 1
        time.sleep(self.delai)
        if self.panne:
            raise RuntimeError("panne simulée")
        with zipfile.ZipFile(BytesIO(data)) as z:
            noms = sorted((n for n in z.namelist()
                           if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                          key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[1]).group(1)))
            xmls = [z.read(n).decode("utf-8") for n in noms]
        doc = fitz.open()
        for x in xmls:
            if re.search(r'<p:sld[^>]*\sshow="0"', x):
                continue
            texte = " ".join(re.findall(r"<a:t>([^<]*)</a:t>", x))
            p = doc.new_page(width=720, height=405)
            p.insert_text((72, 100), texte, fontsize=20)
        octets = doc.tobytes()
        doc.close()
        return octets


def _texte(pdf: bytes) -> str:
    with fitz.open(stream=pdf, filetype="pdf") as d:
        return "".join(p.get_text() for p in d).strip()


def _pixels(pdf: bytes, page: int = 0) -> bytes:
    with fitz.open(stream=pdf, filetype="pdf") as d:
        return d[page].get_pixmap(dpi=40).samples


def _attendre(cond, delai: float = 30.0) -> bool:
    fin = time.time() + delai
    while time.time() < fin:
        if cond():
            return True
        time.sleep(0.05)
    return False


def _fin_conversion(h: str) -> bool:
    return _attendre(lambda: h not in office._conversions)


def test_service(ok, faux: FauxLibreOffice):
    # Petits decks et autres formats : servis d'un bloc.
    ok("SERVICE  docx : None", office.fiche_original(b"x", "docx") is None)
    ok("SERVICE  deck de 20 diapos : None", office.fiche_original(_deck(20), "pptx") is None)
    ok("SERVICE  aucune conversion lancée pour un petit deck", faux.appels == 0, faux.appels)

    deck = _deck(25, masquees=(13,), graine="A")
    h = get_file_hash(deck)
    fiches = []
    t = [threading.Thread(target=lambda: fiches.append(office.fiche_original(deck, "pptx")))
         for _ in range(2)]
    for x in t:
        x.start()
    for x in t:
        x.join()
    f = fiches[0]
    ok("FICHE  total 25, format 720 x 405",
       f["total"] == 25 and round(f["largeur"]) == 720 and round(f["hauteur"]) == 405, f)
    ok("FICHE  aucune page prête au départ", f["pretes"] == [] and f["echec"] is False, f)
    ok("FICHE  empreinte et filigranées", f["empreinte"] == h and f["filigranees"] == [], f)

    # Le premier paquet est servi avant la fin de la conversion.
    premier = _attendre(lambda: office.page_original(h, 10) is not None)
    f = office.fiche_original(deck, "pptx")
    ok("PAQUET  pages 1 à 10 prêtes avant la fin",
       premier and f["pretes"][:10] == list(range(1, 11)) and len(f["pretes"]) < 25, f["pretes"])
    ok("PAQUET  versions entières des pages prêtes",
       sorted(map(int, f["versions"])) == f["pretes"]
       and all(isinstance(v, int) for v in f["versions"].values()))

    ok("FIN  conversion terminée", _fin_conversion(h))
    ok("FIN  une seule conversion pour deux lecteurs (3 paquets)", faux.appels == 3, faux.appels)
    f = office.fiche_original(deck, "pptx")
    ok("FIN  25 pages prêtes", f["pretes"] == list(range(1, 26)), f["pretes"])
    complet = open(os.path.join(office.PREVIEW_CACHE_DIR, f"{h}.pdf"), "rb").read()
    textes = [_texte(office.page_original(h, n)) for n in range(1, 26)]
    ok("FIN  page n = diapositive n",
       all(textes[n - 1] == f"Diapo {n} A" for n in range(1, 26) if n != 13), textes[:3])
    ok("FIN  diapositive masquée : page blanche au même format",
       textes[12] == "" and fitz.open(stream=office.page_original(h, 13), filetype="pdf")[0].rect
       == fitz.open(stream=complet, filetype="pdf")[0].rect)
    ok("FIN  chaque page identique au pixel au PDF entier",
       all(_pixels(office.page_original(h, n)) == _pixels(complet, n - 1) for n in range(1, 26)))
    ok("FIN  fiche relue : aucune nouvelle conversion",
       h not in office._conversions and faux.appels == 3, faux.appels)

    # Sondage : le fichier n'est lu qu'une fois (format + lancement), jamais
    # pendant ni après la conversion (audit, point 4).
    deck_d = _deck(23, graine="D")
    hd = get_file_hash(deck_d)
    lectures = []

    def lire_d():
        lectures.append(1)
        return deck_d
    f = office.fiche_par_empreinte(hd, lire_d)
    ok("SONDAGE  1re fiche : une seule lecture (format et lancement)",
       f["total"] == 23 and len(lectures) == 1, len(lectures))
    for _ in range(5):
        office.fiche_par_empreinte(hd, lire_d)
    ok("SONDAGE  pendant la conversion : aucune lecture", len(lectures) == 1, len(lectures))
    _fin_conversion(hd)
    for _ in range(5):
        f = office.fiche_par_empreinte(hd, lire_d)
    ok("SONDAGE  après la conversion : aucune lecture, 23 pages",
       len(lectures) == 1 and f["pretes"] == list(range(1, 24)), len(lectures))
    lectures_petit = []
    petit = _deck(4, graine="E")
    for _ in range(3):
        office.fiche_par_empreinte(get_file_hash(petit), lambda: lectures_petit.append(1) or petit)
    ok("SONDAGE  petit deck : lu une fois, servi d'un bloc", len(lectures_petit) == 1, len(lectures_petit))

    # PDF en cache mais dossier purgé : découpé sans LibreOffice.
    shutil.rmtree(office.dossier_pages(h))
    avant = faux.appels
    f = office.fiche_original(deck, "pptx")
    _fin_conversion(h)
    f = office.fiche_original(deck, "pptx")
    ok("CACHE  dossier purgé : pages refaites depuis le PDF, sans conversion",
       f["pretes"] == list(range(1, 26)) and faux.appels == avant, f"{faux.appels - avant} {f['pretes'][:3]}")
    ok("CACHE  pages découpées identiques au pixel",
       all(_pixels(office.page_original(h, n)) == _pixels(complet, n - 1) for n in (1, 13, 25)))

    # La conversion lancée par `?as=pdf` range aussi les pages.
    deck_b = _deck(22, graine="B")
    hb = get_file_hash(deck_b)
    office.convert_to_pdf_bytes(deck_b, "pptx")
    ok("AS=PDF  la conversion d'un bloc range aussi les pages",
       sorted(map(int, office.versions_pages(office.dossier_pages(hb)))) == list(range(1, 23)))

    # Échec : signalé, pas relancé à chaque sondage.
    faux.panne = True
    deck_c = _deck(21, graine="C")
    hc = get_file_hash(deck_c)
    avant = faux.appels
    office.fiche_original(deck_c, "pptx")
    _fin_conversion(hc)
    f = office.fiche_original(deck_c, "pptx")
    ok("ECHEC  signalé dans la fiche", f["echec"] is True and f["pretes"] == [], f)
    ok("ECHEC  pas relancé dans la minute", faux.appels == avant + 1, faux.appels - avant)
    faux.panne = False
    office._echecs[hc] -= office._PAUSE_APRES_ECHEC + 1
    office.fiche_original(deck_c, "pptx")
    _fin_conversion(hc)
    f = office.fiche_original(deck_c, "pptx")
    ok("ECHEC  relancé après la pause, puis réussi",
       f["pretes"] == list(range(1, 22)) and f["echec"] is False, f["pretes"])

    # Pause après un échec : le fichier n'est pas relu ; relu une fois ensuite.
    faux.panne = True
    deck_f = _deck(21, graine="F")
    hf = get_file_hash(deck_f)
    lus_f = []

    def lire_f():
        lus_f.append(1)
        return deck_f
    office.fiche_par_empreinte(hf, lire_f)
    _fin_conversion(hf)
    for _ in range(3):
        f = office.fiche_par_empreinte(hf, lire_f)
    ok("SONDAGE  pause après échec : aucune relecture, échec signalé",
       len(lus_f) == 1 and f["echec"] is True, len(lus_f))
    faux.panne = False
    office._echecs[hf] -= office._PAUSE_APRES_ECHEC + 1
    office.fiche_par_empreinte(hf, lire_f)
    _fin_conversion(hf)
    f = office.fiche_par_empreinte(hf, lire_f)
    ok("SONDAGE  pause écoulée : relu une seule fois, puis complet",
       len(lus_f) == 2 and f["pretes"] == list(range(1, 22)), len(lus_f))

    # Diapositive comptée mais jamais rendue : le total suit le PDF obtenu,
    # la conversion n'est pas relancée à chaque sondage.
    w, ht = office._formats[hd][1:]
    office._formats[hd] = (24, w, ht)
    lectures.clear()
    office.fiche_par_empreinte(hd, lire_d)
    _fin_conversion(hd)
    for _ in range(3):
        f = office.fiche_par_empreinte(hd, lire_d)
    ok("ORPHELINE  total recalé sur le PDF, plus de relance",
       f["total"] == 23 and f["pretes"] == list(range(1, 24)) and len(lectures) == 1
       and hd not in office._conversions, f"{f['total']} {len(lectures)}")

    # Par chemin : une seule lecture à la 1re fiche (empreinte, format et
    # lancement), aucune ensuite ; fichier réécrit = nouvelle empreinte.
    dossier = tempfile.mkdtemp(prefix="fiche-")
    chemin = os.path.join(dossier, "x.pptx")
    deck_g, deck_h = _deck(21, graine="G"), _deck(22, graine="H")
    with open(chemin, "wb") as fh:
        fh.write(deck_g)
    lus_c, lire_vrai = [], office.lire_fichier
    office.lire_fichier = lambda p: lus_c.append(p) or lire_vrai(p)
    try:
        f1 = office.fiche_du_chemin(chemin)
        n1 = len(lus_c)
        _fin_conversion(f1["empreinte"])
        office.fiche_du_chemin(chemin)
        n2 = len(lus_c)
        with open(chemin, "wb") as fh:
            fh.write(deck_h)
        f3 = office.fiche_du_chemin(chemin)
        _fin_conversion(f3["empreinte"])
    finally:
        office.lire_fichier = lire_vrai
    ok("CHEMIN  1re fiche : une lecture ; sondage suivant : aucune", n1 == 1 and n2 == 1, f"{n1} {n2}")
    ok("CHEMIN  fichier réécrit : relu, nouvelle empreinte",
       len(lus_c) == 2 and f3["empreinte"] == get_file_hash(deck_h) and f3["total"] == 22,
       f"{len(lus_c)} {f3['total']}")
    shutil.rmtree(dossier, ignore_errors=True)
    return deck


def test_purge(ok, tmp):
    d = os.path.join(tmp, "purge")
    os.makedirs(d)

    def mk(nom, taille, age):
        p = os.path.join(d, nom)
        with open(p, "wb") as f:
            f.write(b"x" * taille)
        os.utime(p, (time.time() - age, time.time() - age))
        return p

    ancien = mk("ancien.pdf", 100, 300)
    os.makedirs(os.path.join(d, "ancien.pages"))
    with open(os.path.join(d, "ancien.pages", "1.pdf"), "wb") as f:
        f.write(b"y" * 1000)
    recent = mk("recent.pdf", 100, 10)
    orphelin = os.path.join(d, "orphelin.pages")
    os.makedirs(orphelin)
    os.utime(orphelin, (time.time() - 7200, time.time() - 7200))
    jeune = os.path.join(d, "jeune.pages")
    os.makedirs(jeune)

    # 1200 octets en tout : seule la paire ancienne (1100) doit partir.
    efface = stockage.limiter_apercus(max_octets=500, dossier=d)
    ok("PURGE  le dossier de pages compte et part avec son PDF",
       efface == 1 and not os.path.exists(ancien)
       and not os.path.exists(os.path.join(d, "ancien.pages")) and os.path.exists(recent),
       f"{efface} {os.listdir(d)}")
    ok("PURGE  orphelin de plus d'une heure effacé", not os.path.exists(orphelin))
    ok("PURGE  orphelin récent (conversion en cours) gardé", os.path.isdir(jeune))


async def test_routes(ok, deck: bytes, tmp):
    from app.api.documents import STORAGE_BASE
    os.makedirs(STORAGE_BASE, exist_ok=True)
    chemin = os.path.join(tmp, "deck.pptx")
    with open(chemin, "wb") as f:
        f.write(deck)
    chemin_docx = os.path.join(tmp, "doc.docx")
    with open(chemin_docx, "wb") as f:
        f.write(b"PK")
    moi = User(email=f"orig-{uuid.uuid4().hex[:10]}@example.com", plan="free", email_verified=True)
    autre = User(email=f"orig-{uuid.uuid4().hex[:10]}@example.com", plan="free", email_verified=True)
    async with async_session() as db:
        db.add_all([moi, autre])
        await db.commit()
        doc = Document(user_id=moi.id, original_name="deck.pptx", source_lang="auto",
                       target_lang="fr", original_path=chemin, translated_path=None,
                       size_bytes=len(deck), status="pending")
        docx = Document(user_id=moi.id, original_name="doc.docx", source_lang="auto",
                        target_lang="fr", original_path=chemin_docx, translated_path=None,
                        size_bytes=2, status="pending")
        db.add_all([doc, docx])
        await db.commit()
        ids = (doc.id, docx.id)

    def entetes(u):
        return {"X-API-Key": cfg.FRONTEND_API_KEY,
                "Authorization": f"Bearer {create_access_token(u.id, u.email)}"}

    depot = depots.creer(moi.id, "deck.pptx", lambda p: open(p, "wb").write(deck))
    try:
        with TestClient(create_app()) as c:
            base = f"/api/documents/{ids[0]}/original/pages"
            r = c.get(base, headers=entetes(moi))
            f = r.json() if r.status_code == 200 else {}
            ok("ROUTE  fiche de l'original : 25 pages, no-store",
               r.status_code == 200 and f.get("total") == 25 and f.get("pretes") == list(range(1, 26))
               and r.headers.get("cache-control") == "no-store", f"{r.status_code} {f}")
            r = c.get(f"{base}/7", headers=entetes(moi))
            ok("ROUTE  page 7 : PDF de la diapositive 7",
               r.status_code == 200 and r.headers.get("content-type") == "application/pdf"
               and _texte(r.content) == "Diapo 7 A", f"{r.status_code}")
            r = c.get(f"{base}/26", headers=entetes(moi))
            ok("ROUTE  page hors deck : 404", r.status_code == 404, r.status_code)
            ok("ROUTE  document d'autrui : 404",
               c.get(base, headers=entetes(autre)).status_code == 404
               and c.get(f"{base}/1", headers=entetes(autre)).status_code == 404)
            ok("ROUTE  visiteur : 401", c.get(base).status_code == 401)
            r = c.get(f"/api/documents/{ids[1]}/original/pages", headers=entetes(moi))
            ok("ROUTE  docx : servi d'un bloc", r.status_code == 200 and r.json() == {"entier": True},
               r.text[:80])

            h = entetes(moi)
            r = c.get(f"/api/preview/pages?upload_id={depot}", headers=h)
            f = r.json() if r.status_code == 200 else {}
            ok("DEPOT  fiche : 25 pages prêtes", f.get("total") == 25 and len(f.get("pretes", [])) == 25,
               f"{r.status_code} {r.text[:80]}")
            r = c.get(f"/api/preview/pages/25?upload_id={depot}", headers=h)
            ok("DEPOT  page 25", r.status_code == 200 and _texte(r.content) == "Diapo 25 A", r.status_code)
            r = c.get(f"/api/preview/pages?upload_id={depot}", headers=entetes(autre))
            ok("DEPOT  dépôt d'autrui : 410", r.status_code == 410, r.status_code)
            r = c.get(f"/api/preview/pages/1?upload_id={depot}", headers=entetes(autre))
            ok("DEPOT  page d'un dépôt d'autrui : 410", r.status_code == 410, r.status_code)
            r = c.get("/api/preview/pages?upload_id=inexistant", headers=h)
            ok("DEPOT  dépôt expiré : 410", r.status_code == 410, r.status_code)
            petit = depots.creer(moi.id, "petit.pptx", lambda p: open(p, "wb").write(_deck(3)))
            r = c.get(f"/api/preview/pages?upload_id={petit}", headers=h)
            ok("DEPOT  petit deck : servi d'un bloc", r.json() == {"entier": True}, r.text[:80])

            # Sondages répétés : ni relecture du fichier ni nouveau hachage.
            import app.api.documents as api_documents
            lus, hachages = [], []
            lire_doc, lire_vrai, hacher = (api_documents._lire, office.lire_fichier,
                                           office.get_file_hash)
            api_documents._lire = lambda p: lus.append(p) or lire_doc(p)
            office.lire_fichier = lambda p: lus.append(p) or lire_vrai(p)
            office.get_file_hash = lambda b: hachages.append(1) or hacher(b)
            try:
                for _ in range(4):
                    a = c.get(base, headers=h)
                    b = c.get(f"/api/preview/pages?upload_id={depot}", headers=h)
                    p = c.get(f"/api/preview/pages/3?upload_id={depot}", headers=h)
                ok("SONDAGE  routes : 4 sondages sans relecture ni hachage",
                   a.status_code == b.status_code == p.status_code == 200
                   and not lus and not hachages, f"{len(lus)} lectures, {len(hachages)} hachages")
                # Nouveau dépôt : lu une seule fois à la 1re fiche (la conversion
                # lancée hache de son côté pour son propre cache : 2 au plus).
                neuf = depots.creer(moi.id, "neuf.pptx",
                                    lambda q: open(q, "wb").write(_deck(21, graine="N")))
                r = c.get(f"/api/preview/pages?upload_id={neuf}", headers=h)
                ok("SONDAGE  1re fiche d'un dépôt : une lecture",
                   r.status_code == 200 and len(lus) == 1 and len(hachages) <= 2,
                   f"{r.status_code} {len(lus)} lectures, {len(hachages)} hachages")
                _fin_conversion(r.json().get("empreinte", ""))
            finally:
                api_documents._lire, office.lire_fichier = lire_doc, lire_vrai
                office.get_file_hash = hacher

            # Dépôt expiré dont l'empreinte est en cache : la page est refusée.
            meta = os.path.join(depots.DOSSIER, depot, "meta.json")
            with open(meta, encoding="utf-8") as fh:
                m = json.load(fh)
            m["cree"] -= depots.CONSERVATION_S + 1
            with open(meta, "w", encoding="utf-8") as fh:
                json.dump(m, fh)
            r = c.get(f"/api/preview/pages/3?upload_id={depot}", headers=h)
            ok("DEPOT  page d'un dépôt expiré (empreinte en cache) : 410", r.status_code == 410,
               r.status_code)
    finally:
        async with async_session() as db:
            for i in ids:
                o = await db.get(Document, i)
                if o:
                    await db.delete(o)
            for u in (moi, autre):
                o = await db.get(User, u.id)
                if o:
                    await db.delete(o)
            await db.commit()


def run() -> int:
    checks: list[tuple[str, bool, str]] = []

    def ok(nom, cond, detail=""):
        checks.append((nom, bool(cond), str(detail)))

    tmp = tempfile.mkdtemp(prefix="original_par_page_")
    cache_vrai, convertir_vrai = office.PREVIEW_CACHE_DIR, moteur_office.convert_to_pdf
    limiter_vrai = stockage.limiter_apercus
    faux = FauxLibreOffice()
    office.PREVIEW_CACHE_DIR = os.path.join(tmp, "previews")
    moteur_office.convert_to_pdf = faux
    stockage.limiter_apercus = lambda *a, **k: 0
    try:
        deck = test_service(ok, faux)
        stockage.limiter_apercus = limiter_vrai
        test_purge(ok, tmp)
        asyncio.run(test_routes(ok, deck, tmp))
    finally:
        office.PREVIEW_CACHE_DIR = cache_vrai
        moteur_office.convert_to_pdf = convertir_vrai
        stockage.limiter_apercus = limiter_vrai
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    for nom, cond, detail in checks:
        print(f"  {'OK  ' if cond else 'ECHEC'}  {nom}"
              + (f"   [{detail[:300]}]" if detail and not cond else ""))
    passe = sum(1 for _, c, _ in checks if c)
    print(f"\n  {passe}/{len(checks)}\n")
    return 0 if passe == len(checks) else 1


if __name__ == "__main__":
    sys.exit(run())
