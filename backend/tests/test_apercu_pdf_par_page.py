"""Aperçu PDF page par page, et fin de l'assemblage PPTX à chaque diapositive.

Ce que la suite verrouille
--------------------------
- MOTEUR : `translate_pdf_progressive(on_page_written=…)` livre chaque page
  traduite SEULE (1..n), identique à la page du fichier final, et n'écrit plus
  le partiel entier ; une page refaite par la passe de cohérence est livrée de
  nouveau, elle seule.
- ASSEMBLAGE : `assembler_depuis_dossier` (modes pdf et pptx, formats, pages
  absentes) et son cache : un second appel sans page nouvelle ne reconstruit
  rien.
- PPTX : le job ne ré-assemble plus l'aperçu à chaque diapositive ; seul le
  rendu final l'assemble, une fois.
- ROUTES : fiche, page, `/partial` et `/preview` d'un job PDF (assemblage à la
  demande, cache, plan d'essai filigrané).

PDF et PPTX SYNTHÉTIQUES, modèle FACTICE (aucun appel réseau).

Exécution :  backend/venv/Scripts/python.exe backend/tests/test_apercu_pdf_par_page.py
Requiert la base PostgreSQL pour la partie routes (comme le reste du backend).
"""
from __future__ import annotations
import asyncio
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid

import racine  # noqa: F401  -- met backend/ sur le chemin

import fitz                                                    # noqa: E402
from pptx import Presentation                                  # noqa: E402
from fastapi.testclient import TestClient                      # noqa: E402
from sqlalchemy.ext.asyncio import (                           # noqa: E402
    create_async_engine, async_sessionmaker, AsyncSession,
)
from sqlalchemy.pool import NullPool                           # noqa: E402

from engines import translation_ai                             # noqa: E402
from engines.pdf import stream                                 # noqa: E402
from app.core.database import DATABASE_URL                     # noqa: E402
from app.models import User, Document                          # noqa: E402
from app.core.security import create_access_token              # noqa: E402
from app import config as cfg                                  # noqa: E402
from app import create_app                                     # noqa: E402
from app.api.documents import STORAGE_BASE                     # noqa: E402
from app.services import progressive_preview as pp             # noqa: E402
from app.services import translation_runner as tr             # noqa: E402
from app.services.jobs import jobs                             # noqa: E402

_eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
async_session = async_sessionmaker(_eng, class_=AsyncSession,
                                   expire_on_commit=False)

# ── Faux traducteur du moteur PDF (même principe que test_coherence_pdf) ─────
LEXIQUE = {"ambassade": "Embassy", "l'ambassade": "the Embassy",
           "de": "of", "la": "the", "est": "is", "ouverte": "open",
           "suisse": "Switzerland", "fermee": "closed", "le": "the",
           "consulat": "consulate", "aujourd'hui": "today",
           "adresse": "address", "nouvelle": "new", "une": "a"}
mode = {"fautif": None}


def _mot(m):
    return LEXIQUE.get(m.group(0).lower(), m.group(0))


def _traduire(texte: str, consigne: bool) -> str:
    oublie = bool(mode["fautif"] and mode["fautif"] in texte.lower()
                  and not consigne)

    def seg(m):
        if m.group(1):
            return m.group(1)
        out = re.sub(r"[\w']+", _mot, m.group(2))
        if oublie:
            out = out.replace("Embassy", "Ambassade")
        return out
    return re.sub(r"(\[\[/?\d+\]\])|([^\[]+)", seg, texte)


def _batch(self, batch, target_lang, progress_callback, *a, **k):
    for b in batch:
        b["translated_text"] = _traduire(
            b["text"], "COHÉRENCE" in (b.get("consigne") or ""))


translation_ai.TranslatorAI.__init__ = lambda self: None
translation_ai.TranslatorAI._translate_batch = _batch
translation_ai.TranslatorAI.fiche_document = lambda self, *a, **k: ""


def _pdf_source(chemin: str, pages: list[list[str]]) -> None:
    doc = fitz.open()
    for textes in pages:
        pg = doc.new_page(width=400, height=400)
        for i, t in enumerate(textes):
            pg.insert_text((30, 60 + 140 * i), t, fontsize=12)
    doc.save(chemin)
    doc.close()


def _texte(donnees, n: int = 0) -> str:
    d = (fitz.open(donnees) if isinstance(donnees, str)
         else fitz.open(stream=donnees, filetype="pdf"))
    try:
        return d[n].get_text()
    finally:
        d.close()


def _nb_pages(donnees: bytes) -> int:
    with fitz.open(stream=donnees, filetype="pdf") as d:
        return d.page_count


def _tailles(donnees: bytes) -> list[tuple[float, float]]:
    with fitz.open(stream=donnees, filetype="pdf") as d:
        return [(round(p.rect.width), round(p.rect.height)) for p in d]


def _page_pdf(chemin: str, mot: str, largeur=400, hauteur=300) -> None:
    doc = fitz.open()
    doc.new_page(width=largeur, height=hauteur).insert_text((40, 100), mot, fontsize=13)
    doc.save(chemin)
    doc.close()


# ── 1 et 2. Moteur ───────────────────────────────────────────────────────────
def test_moteur(ok, tmp: str) -> None:
    src = os.path.join(tmp, "cinq.pdf")
    _pdf_source(src, [[f"Le consulat est ouverte {i}."] for i in range(5)])
    out = os.path.join(tmp, "cinq_out.pdf")
    partiel = os.path.join(tmp, "cinq_partiel.pdf")
    recus: list[tuple[int, bytes]] = []
    mode["fautif"] = None
    stream.translate_pdf_progressive(
        src, out, target_lang="en", cache_path=os.path.join(tmp, "cinq.json"),
        partial_path=partiel, on_event=lambda e: None,
        on_page_written=lambda n, octets: recus.append((n, octets)))
    ok("MOTEUR  pages livrées 1..5, chacune une fois",
       [n for n, _ in recus] == [1, 2, 3, 4, 5], str([n for n, _ in recus]))
    ok("MOTEUR  chaque livraison est une page seule",
       all(_nb_pages(o) == 1 for _, o in recus))
    ok("MOTEUR  texte de chaque page = page du fichier final",
       all(_texte(o).strip() == _texte(out, n - 1).strip() and "consulate" in _texte(o)
           for n, o in recus))
    ok("MOTEUR  le partiel entier n'est plus écrit", not os.path.exists(partiel))

    # Sans rappel : le partiel entier reste écrit comme avant.
    partiel2 = os.path.join(tmp, "ancien_partiel.pdf")
    stream.translate_pdf_progressive(
        src, os.path.join(tmp, "ancien_out.pdf"), target_lang="en",
        cache_path=os.path.join(tmp, "ancien.json"), partial_path=partiel2,
        on_event=lambda e: None)
    ok("MOTEUR  sans rappel : partiel entier écrit (comportement d'origine)",
       os.path.isfile(partiel2) and _nb_pages(open(partiel2, "rb").read()) == 5)

    # Cohérence : seule la page reprise est livrée une seconde fois.
    src3 = os.path.join(tmp, "trois.pdf")
    _pdf_source(src3, [["L'Ambassade est ouverte aujourd'hui.", "Le consulat est fermee."],
                       ["Une nouvelle adresse.", "Ambassade de la Suisse."],
                       ["Le consulat est ouverte."]])
    out3 = os.path.join(tmp, "trois_out.pdf")
    recus3: list[tuple[int, bytes]] = []
    mode["fautif"] = "suisse"
    try:
        stream.translate_pdf_progressive(
            src3, out3, target_lang="en", cache_path=os.path.join(tmp, "trois.json"),
            partial_path=os.path.join(tmp, "trois_partiel.pdf"),
            on_event=lambda e: None,
            on_page_written=lambda n, octets: recus3.append((n, octets)))
    finally:
        mode["fautif"] = None
    nums = [n for n, _ in recus3]
    ok("COHÉRENCE  la page refaite est livrée de nouveau, elle seule",
       nums == [1, 2, 3, 2], str(nums))
    derniere = [o for n, o in recus3 if n == 2][-1]
    ok("COHÉRENCE  la dernière livraison de la page 2 est la page corrigée",
       "Embassy" in _texte(derniere) and "Ambassade" not in _texte(derniere)
       and _texte(derniere).strip() == _texte(out3, 1).strip())


# ── 3. Assemblage à la demande et cache ──────────────────────────────────────
def test_assemblage(ok, tmp: str) -> None:
    d = os.path.join(tmp, "asm")
    os.makedirs(d)
    for n, (l, h) in {1: (400, 300), 2: (300, 500), 3: (400, 300), 5: (200, 200)}.items():
        _page_pdf(os.path.join(d, f"{n}.pdf"), f"P{n}", l, h)

    a = pp.assembler_depuis_dossier(d, 5, [1, 2, 3, 5], "pdf")
    ok("ASSEMBLAGE pdf  pages 1..k contiguës seulement (trou en 4)",
       a is not None and _nb_pages(a) == 3 and _tailles(a) == [(400, 300), (300, 500), (400, 300)],
       str(_tailles(a) if a else None))
    ok("ASSEMBLAGE pdf  aucune page prête : rien",
       pp.assembler_depuis_dossier(d, 5, [], "pdf") is None)
    ok("ASSEMBLAGE pdf  la page 1 manque : rien",
       pp.assembler_depuis_dossier(d, 5, [2, 3], "pdf") is None)
    ok("ASSEMBLAGE pdf  page annoncée mais absente du disque : tenue pour absente",
       _nb_pages(pp.assembler_depuis_dossier(d, 5, [1, 2, 4], "pdf")) == 2)

    b = pp.assembler_depuis_dossier(d, 5, [1, 3], "pptx", taille=(960.0, 540.0),
                                    tailles=[[400, 300], [300, 500], [400, 300],
                                             [111, 222], [200, 200]])
    ok("ASSEMBLAGE pptx  toutes les pages, absentes en blanc au format de la page",
       b is not None and _tailles(b) == [(400, 300), (300, 500), (400, 300),
                                         (111, 222), (200, 200)], str(_tailles(b)))
    ok("ASSEMBLAGE pptx  les pages rendues portent leur texte, les autres sont vides",
       "P1" in _texte(b, 0) and "P3" in _texte(b, 2) and not _texte(b, 1).strip())
    c = pp.assembler_depuis_dossier(d, 3, [1], "pptx", taille=(960.0, 540.0))
    ok("ASSEMBLAGE pptx  sans formats par page : format de la diapositive",
       _tailles(c) == [(400, 300), (960, 540), (960, 540)], str(_tailles(c)))
    try:
        pp.assembler_depuis_dossier(d, 5, [1], "autre")
        ok("ASSEMBLAGE  mode inconnu refusé", False)
    except ValueError:
        ok("ASSEMBLAGE  mode inconnu refusé", True)

    # Cache : compteur sur la construction.
    vrai, appels = pp._assembler_pages, []

    def _compte(*a, **k):
        appels.append(1)
        return vrai(*a, **k)
    pp._assembler_pages = _compte
    try:
        cd = os.path.join(tmp, "asm_cache")
        os.makedirs(cd)
        for n in (1, 2):
            _page_pdf(os.path.join(cd, f"{n}.pdf"), f"C{n}")
        r1 = pp.assembler_depuis_dossier(cd, 4, [1, 2], "pdf")
        r2 = pp.assembler_depuis_dossier(cd, 4, [1, 2], "pdf")
        ok("CACHE  second appel sans page nouvelle : rien reconstruit",
           len(appels) == 1 and r1 == r2, str(len(appels)))
        _page_pdf(os.path.join(cd, "3.pdf"), "C3")
        r3 = pp.assembler_depuis_dossier(cd, 4, [1, 2, 3], "pdf")
        ok("CACHE  page nouvelle : reconstruit", len(appels) == 2 and _nb_pages(r3) == 3)
        time.sleep(0.05)
        _page_pdf(os.path.join(cd, "2.pdf"), "C2-refaite")
        r4 = pp.assembler_depuis_dossier(cd, 4, [1, 2, 3], "pdf")
        ok("CACHE  page réécrite : reconstruit, contenu à jour",
           len(appels) == 3 and "C2-refaite" in _texte(r4, 1))
        pp.assembler_depuis_dossier(cd, 4, [1, 2, 3], "pdf")
        ok("CACHE  puis de nouveau stable", len(appels) == 3)
        for i in range(pp._CACHE_ASSEMBLAGES_MAX + 3):
            di = os.path.join(tmp, f"asm_borne_{i}")
            os.makedirs(di)
            _page_pdf(os.path.join(di, "1.pdf"), f"B{i}")
            pp.assembler_depuis_dossier(di, 1, [1], "pdf")
        ok("CACHE  borné", len(pp._cache_assemblages) <= pp._CACHE_ASSEMBLAGES_MAX,
           str(len(pp._cache_assemblages)))
    finally:
        pp._assembler_pages = vrai


# ── 4. PPTX : plus d'assemblage à chaque diapositive ─────────────────────────
TEXTES = ["Premier texte", "Deuxieme texte", "Troisieme texte", "Quatrieme texte"]


class _Traducteur:
    def fiche_document(self, *_a, **_k):
        return ""

    def translate_json(self, chemin, target_lang, progress_callback=None, **_):
        with open(chemin, encoding="utf-8") as f:
            data = json.load(f)
        for sd in data["slides"]:
            for el in tr._elements_de(sd):
                el["translated_text"] = el["text"].replace("]]", "]]T:", 1)
        sortie = chemin + ".out.json"
        with open(sortie, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return True, sortie

    def _translate_batch(self, *a, **k):
        return None


def test_pptx(ok, tmp: str) -> None:
    d = os.path.join(tmp, "pptx")
    os.makedirs(d)
    source = os.path.join(d, "source.pptx")
    prs = Presentation()
    for t in TEXTES:
        prs.slides.add_slide(prs.slide_layouts[5]).shapes.title.text = t
    prs.save(source)
    with open(source, "rb") as f:
        octets = f.read()

    def _convertir(donnees, *_a, **_k):
        n = len(Presentation(io.BytesIO(donnees)).slides)
        doc = fitz.open()
        for i in range(n):
            doc.new_page(width=720, height=405).insert_text((40, 100), f"rendu {i}")
        out = doc.tobytes()
        doc.close()
        return out

    vrais = (tr.convert_to_pdf_bytes, tr.ai_translator, tr.ai_active,
             tr.render_cache.store_render, pp.ApercuParPage.assembler,
             pp.ApercuParPage.rendre)
    assemblages: list[int] = []
    rendus: list[int] = []
    gardes: list[bytes] = []

    def _assembler(self):
        assemblages.append(1)
        return vrais[4](self)

    def _rendre(self, pages):
        rendus.append(len(assemblages))
        return vrais[5](self, pages)

    tr.convert_to_pdf_bytes = _convertir
    tr.ai_translator, tr.ai_active = _Traducteur(), True
    tr.render_cache.store_render = lambda data, *a, **k: gardes.append(data)
    pp.ApercuParPage.assembler = _assembler
    pp.ApercuParPage.rendre = _rendre
    try:
        job_id = jobs.create()
        partiel = os.path.join(d, "partial.pdf")
        tr.run_pptx_progressive_job(
            job_id, octets, os.path.join(d, "original.pptx"),
            os.path.join(d, "render.pptx"), "deck.pptx", partiel,
            os.path.join(d, "translated.json"), "en")
        job = jobs.get(job_id) or {}
        ok("PPTX  le job aboutit", job.get("state") == "done", str(job.get("state")))
        ok("PPTX  chaque diapositive est rendue", len(rendus) >= 1 and
           job.get("partial_pages") == [1, 2, 3, 4], str(job.get("partial_pages")))
        ok("PPTX  aucun assemblage pendant la traduction",
           all(n == 0 for n in rendus), str(rendus))
        ok("PPTX  un seul assemblage : le rendu final", len(assemblages) == 1,
           str(assemblages))
        ok("PPTX  le rendu final est complet",
           len(gardes) == 1 and _nb_pages(gardes[0]) == len(TEXTES))
        ok("PPTX  le partiel entier n'est plus écrit", not os.path.exists(partiel))
        ok("PPTX  la fiche annonce l'aperçu page à page",
           (job.get("apercu_pages") or {}).get("total") == len(TEXTES))
        # Le même dossier se sert à la demande.
        data = pp.partiel_du_job(job, job.get("partial_pages"))
        ok("PPTX  /partial assemblable à la demande depuis les pages",
           data is not None and _nb_pages(data) == len(TEXTES))
        jobs.forget(job_id)
    finally:
        (tr.convert_to_pdf_bytes, tr.ai_translator, tr.ai_active,
         tr.render_cache.store_render, pp.ApercuParPage.assembler,
         pp.ApercuParPage.rendre) = vrais


# ── 5. Routes ────────────────────────────────────────────────────────────────
async def test_routes(ok, tmp: str) -> None:
    orig = os.path.join(tmp, "original.pdf")
    _page_pdf(orig, "ORIGINAL-SECRET")
    partiel = os.path.join(tmp, "partial.pdf")          # n'existe jamais
    pages = partiel + ".pages"
    os.makedirs(pages)
    formats = [(400, 300), (300, 500), (400, 300), (400, 300), (400, 300)]
    for n in (1, 2, 3):
        _page_pdf(os.path.join(pages, f"{n}.pdf"), f"TRADUIT-{n}", *formats[n - 1])

    payant = User(email=f"pdfpp-{uuid.uuid4().hex[:10]}@example.com",
                  plan="starter", email_verified=True)
    libre = User(email=f"pdfpp-{uuid.uuid4().hex[:10]}@example.com",
                 plan="free", email_verified=True)
    async with async_session() as db:
        db.add_all([payant, libre])
        await db.commit()
        doc = Document(user_id=payant.id, original_name="doc.pdf",
                       source_lang="auto", target_lang="en", original_path=orig,
                       translated_path=None, size_bytes=1, status="pending")
        db.add(doc)
        await db.commit()
        doc_id = doc.id

    def entetes(u):
        return {"X-API-Key": cfg.FRONTEND_API_KEY,
                "Authorization": f"Bearer {create_access_token(u.id, u.email)}"}

    fiche = {"total": 5, "taille": [400.0, 300.0],
             "tailles": [[float(l), float(h)] for l, h in formats], "mode": "pdf"}

    def creer(user, **plus):
        jid = jobs.create()
        jobs.set(jid, state="running", partial_path=partiel, partial_pages=[1, 2, 3],
                 user_id=user.id, pages=None, apercu_pages=fiche, **plus)
        return jid

    j_payant, j_libre = creer(payant, document_id=doc_id), creer(libre)
    vrai, appels = pp._assembler_pages, []

    def _compte(*a, **k):
        appels.append(1)
        return vrai(*a, **k)
    pp._assembler_pages = _compte
    ids = [j_payant, j_libre]
    try:
        with TestClient(create_app()) as client:
            async with async_session() as db:
                (await db.get(Document, doc_id)).status = "translating"
                await db.commit()
            base = "/api/translate/partial"
            r = client.get(f"{base}/{j_payant}/pages", headers=entetes(payant))
            f = r.json() if r.status_code == 200 else {}
            ok("ROUTE fiche  total, prêtes, formats par page",
               r.status_code == 200 and f.get("total") == 5 and f.get("pretes") == [1, 2, 3]
               and f.get("tailles") == fiche["tailles"], str(f))
            r = client.get(f"{base}/{j_payant}/pages/2", headers=entetes(payant))
            ok("ROUTE page 2  servie seule, au bon format",
               r.status_code == 200 and _nb_pages(r.content) == 1
               and "TRADUIT-2" in _texte(r.content) and _tailles(r.content) == [(300, 500)])

            r = client.get(f"{base}/{j_payant}", headers=entetes(payant))
            ok("ROUTE /partial  assemblé à la demande : pages 1..3 en clair",
               r.status_code == 200 and _nb_pages(r.content) == 3
               and "TRADUIT-3" in _texte(r.content, 2),
               f"{r.status_code} {len(r.content)}")
            n1 = len(appels)
            r = client.get(f"{base}/{j_payant}", headers=entetes(payant))
            ok("ROUTE /partial  second appel : servi du cache, rien reconstruit",
               r.status_code == 200 and len(appels) == n1 and n1 == 1, str(appels))
            jobs.set(j_payant, partial_pages=[1, 2, 3, 5])
            r = client.get(f"{base}/{j_payant}", headers=entetes(payant))
            ok("ROUTE /partial  page 5 prête mais pas la 4 : toujours 3 pages",
               r.status_code == 200 and _nb_pages(r.content) == 3)
            jobs.set(j_payant, partial_pages=[])
            r = client.get(f"{base}/{j_payant}", headers=entetes(payant))
            ok("ROUTE /partial  aucune page prête : 202", r.status_code == 202,
               str(r.status_code))
            jobs.set(j_payant, partial_pages=[1, 2, 3])

            r = client.get(f"{base}/{j_libre}", headers=entetes(libre))
            ok("ROUTE /partial  plan d'essai : pages filigranées, aucun texte extractible",
               r.status_code == 200 and _nb_pages(r.content) == 3
               and not _texte(r.content, 0).strip()
               and "TRADUIT" not in "".join(_texte(r.content, i) for i in range(3)),
               f"{r.status_code}")

            url = f"/api/documents/{doc_id}/preview?page=1"
            r = client.get(url, headers=entetes(payant))
            ok("ROUTE /preview  en cours : partiel assemblé à la demande",
               r.status_code == 200 and r.headers.get("X-Render") == "partial"
               and _nb_pages(r.content) == 3 and "TRADUIT-1" in _texte(r.content, 0)
               and "ORIGINAL-SECRET" not in _texte(r.content, 0),
               f"{r.status_code} {r.headers.get('X-Render')}")
            jobs.set(j_payant, partial_pages=[])
            r = client.get(url, headers=entetes(payant))
            ok("ROUTE /preview  aucune page prête : 202 pending",
               r.status_code == 202 and r.headers.get("X-Render") == "pending",
               f"{r.status_code} {r.headers.get('X-Render')}")
    finally:
        pp._assembler_pages = vrai
        for j in ids:
            jobs.forget(j)
        async with async_session() as db:
            doc_obj = await db.get(Document, doc_id)
            if doc_obj:
                await db.delete(doc_obj)
            for u in (payant, libre):
                obj = await db.get(User, u.id)
                if obj:
                    await db.delete(obj)
            await db.commit()


def run() -> int:
    checks: list[tuple[str, bool, str]] = []

    def ok(nom, cond, detail=""):
        checks.append((nom, bool(cond), detail))

    tmp = tempfile.mkdtemp(prefix="apercu_pdf_pages_")
    os.makedirs(STORAGE_BASE, exist_ok=True)
    try:
        test_moteur(ok, tmp)
        test_assemblage(ok, tmp)
        test_pptx(ok, tmp)
        routes = os.path.join(tmp, "routes")
        os.makedirs(routes)
        asyncio.run(test_routes(ok, routes))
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
