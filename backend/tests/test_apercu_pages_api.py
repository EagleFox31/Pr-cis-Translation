"""Aperçu page à page : routes `/partial/{job}/pages` et `/partial/{job}/pages/{n}`.

Mesure, sur les vraies routes : la fiche (total, format, pages prêtes, pages
filigranées), le PDF d'une page en clair pour un plan payant, rastérisé (aucun
texte extractible) pour un plan gratuit, le cache `{n}.wm.pdf` (créé, réutilisé,
régénéré si la page change), et les gardes (page non prête, job d'autrui, job
sans aperçu page à page, visiteur).

Exécution :  backend/venv/Scripts/python.exe backend/tests/test_apercu_pages_api.py
Requiert la base PostgreSQL (comme le reste du backend).
"""
from __future__ import annotations
import asyncio
import os
import shutil
import sys
import tempfile
import uuid

import racine  # noqa: F401  -- met backend/ sur le chemin

import fitz                                              # noqa: E402
from fastapi.testclient import TestClient                # noqa: E402
from sqlalchemy.ext.asyncio import (                     # noqa: E402
    create_async_engine, async_sessionmaker, AsyncSession,
)
from sqlalchemy.pool import NullPool                     # noqa: E402
from app.core.database import DATABASE_URL               # noqa: E402
from app.models import User                              # noqa: E402
from app.core.security import create_access_token        # noqa: E402
from app import config as cfg                            # noqa: E402
from app import create_app                               # noqa: E402
from app.services.jobs import jobs                       # noqa: E402

# Moteur DÉDIÉ à connexions non poolées (voir test_verrous_plan).
_eng = create_async_engine(DATABASE_URL, poolclass=NullPool)
async_session = async_sessionmaker(_eng, class_=AsyncSession,
                                   expire_on_commit=False)

SECRET = "PAGE-CONFIDENTIELLE-XYZZY"


def _pdf_page(secret: str = SECRET) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=720, height=405)
    page.insert_text((40, 100), f"{secret} contenu traduit", fontsize=16)
    data = doc.tobytes()
    doc.close()
    return data


def _texte(data: bytes) -> str:
    d = fitz.open(stream=data, filetype="pdf")
    t = "".join(p.get_text() for p in d)
    d.close()
    return t


def _mk_user(plan: str) -> User:
    return User(email=f"pages-{plan}-{uuid.uuid4().hex[:10]}@example.com",
                plan=plan, email_verified=True)


async def run():
    checks = []

    def ok(nom, cond, detail=""):
        checks.append((nom, bool(cond), detail))

    libre, payant = _mk_user("free"), _mk_user("starter")
    async with async_session() as db:
        db.add_all([libre, payant])
        await db.commit()
    dossier_tmp = tempfile.mkdtemp(prefix="_test_apercu_pages_")
    ids = []
    try:
        partiel = os.path.join(dossier_tmp, "partial.pdf")
        pages = partiel + ".pages"
        os.makedirs(pages)
        for n in (1, 2):
            with open(os.path.join(pages, f"{n}.pdf"), "wb") as f:
                f.write(_pdf_page())

        def creer(user_id, apercu=True):
            jid = jobs.create()
            champs = dict(state="running", partial_path=partiel,
                          partial_pages=[1, 2], user_id=user_id, pages=None)
            if apercu:
                champs["apercu_pages"] = {"total": 5, "taille": [720.0, 405.0]}
            jobs.set(jid, **champs)
            ids.append(jid)
            return jid

        j_libre = creer(libre.id)
        j_payant = creer(payant.id)
        j_sans = creer(libre.id, apercu=False)

        jeton_libre = create_access_token(libre.id, libre.email)
        jeton_payant = create_access_token(payant.id, payant.email)
        h_libre = {"X-API-Key": cfg.FRONTEND_API_KEY,
                   "Authorization": f"Bearer {jeton_libre}"}
        h_payant = {"X-API-Key": cfg.FRONTEND_API_KEY,
                    "Authorization": f"Bearer {jeton_payant}"}
        base = "/api/translate/partial"

        # Contexte UNIQUE : voir test_verrous_plan (le lifespan s'exécute).
        with TestClient(create_app()) as client:
            # ── Fiche ──────────────────────────────────────────────────────
            r = client.get(f"{base}/{j_libre}/pages", headers=h_libre)
            f = r.json() if r.status_code == 200 else {}
            ok("FICHE  free : 200", r.status_code == 200, f"status={r.status_code}")
            ok("FICHE  total, largeur, hauteur, prêtes",
               f.get("total") == 5 and f.get("largeur") == 720.0
               and f.get("hauteur") == 405.0 and f.get("pretes") == [1, 2], f)
            ok("FICHE  Cache-Control: no-store",
               r.headers.get("cache-control") == "no-store")
            ok("FICHE  free : pages 1 et 2 filigranées",
               f.get("filigranees") == [1, 2], f)
            v0 = f.get("versions") or {}
            ok("FICHE  versions pour les pages 1 et 2 (entiers)",
               sorted(v0) == ["1", "2"]
               and all(isinstance(x, int) for x in v0.values()), f)
            r = client.get(f"{base}/{j_payant}/pages", headers=h_payant)
            f = r.json() if r.status_code == 200 else {}
            ok("FICHE  payant : aucune page filigranée",
               r.status_code == 200 and f.get("filigranees") == [], f"{r.status_code} {f}")

            # ── Page, compte payant : le clair ─────────────────────────────
            r = client.get(f"{base}/{j_payant}/pages/1", headers=h_payant)
            ok("PAGE  payant : 200 application/pdf, private no-cache + ETag",
               r.status_code == 200
               and r.headers.get("content-type") == "application/pdf"
               and r.headers.get("cache-control") == "private, no-cache"
               and (r.headers.get("etag") or "").startswith('"'),
               f"{r.status_code} {r.headers}")
            etag = r.headers.get("etag") or ""
            r2 = client.get(f"{base}/{j_payant}/pages/1",
                            headers={**h_payant, "If-None-Match": etag})
            ok("PAGE  payant : revalidation inchangée -> 304 sans corps",
               r2.status_code == 304 and r2.content == b""
               and r2.headers.get("etag") == etag, f"{r2.status_code}")
            r2 = client.get(f"{base}/{j_payant}/pages/1",
                            headers={**h_payant, "If-None-Match": "W/" + etag})
            ok("PAGE  payant : étiquette faible (proxy) -> 304", r2.status_code == 304,
               f"{r2.status_code}")
            r2 = client.get(f"{base}/{j_payant}/pages/1",
                            headers={**h_payant, "If-None-Match": '"autre"'})
            ok("PAGE  payant : autre étiquette -> 200 avec corps",
               r2.status_code == 200 and r2.content == r.content, f"{r2.status_code}")
            r2 = client.get(f"{base}/{j_payant}/pages/1",
                            headers={**h_libre, "If-None-Match": etag})
            ok("PAGE  job d'autrui avec l'étiquette : pas de 304",
               r2.status_code in (403, 404), f"{r2.status_code}")
            ok("PAGE  payant : texte lisible en clair",
               r.status_code == 200 and SECRET in _texte(r.content))
            ok("PAGE  payant : aucun .wm.pdf créé",
               not os.path.exists(os.path.join(pages, "1.wm.pdf")))

            # ── Page, compte free : rastérisée ─────────────────────────────
            wm = os.path.join(pages, "1.wm.pdf")
            r = client.get(f"{base}/{j_libre}/pages/1", headers=h_libre)
            ok("PAGE  free : 200 application/pdf, private no-cache",
               r.status_code == 200
               and r.headers.get("content-type") == "application/pdf"
               and r.headers.get("cache-control") == "private, no-cache",
               f"{r.status_code} {r.headers.get('content-type')}")
            etag_wm = r.headers.get("etag") or ""
            ok("PAGE  free : étiquette distincte du clair", etag_wm and etag_wm != etag)
            ok("PAGE  free : AUCUN mot extractible",
               r.status_code == 200 and SECRET not in _texte(r.content))
            ok("PAGE  free : 1.wm.pdf créé", os.path.isfile(wm))
            m1 = os.path.getmtime(wm) if os.path.isfile(wm) else 0
            r = client.get(f"{base}/{j_libre}/pages/1", headers=h_libre)
            ok("PAGE  free : 2e appel sans régénération",
               r.status_code == 200 and os.path.getmtime(wm) == m1)
            # La page est réécrite (mtime plus récent) : le filigrané est refait.
            with open(os.path.join(pages, "1.pdf"), "wb") as fh:
                fh.write(_pdf_page("AUTRE-TEXTE"))
            os.utime(os.path.join(pages, "1.pdf"), (m1 + 10, m1 + 10))
            rf = client.get(f"{base}/{j_libre}/pages", headers=h_libre)
            v1 = (rf.json().get("versions") or {}) if rf.status_code == 200 else {}
            ok("FICHE  versions['1'] change après réécriture de 1.pdf, "
               "versions['2'] inchangée",
               v1.get("1") != v0.get("1") and v1.get("2") == v0.get("2"),
               f"{v0} -> {v1}")
            r = client.get(f"{base}/{j_libre}/pages/1",
                           headers={**h_libre, "If-None-Match": etag_wm})
            ok("PAGE  free : page refaite -> 200 et nouvelle étiquette malgré If-None-Match",
               r.status_code == 200 and r.headers.get("etag") not in ("", None, etag_wm),
               f"{r.status_code}")
            ok("PAGE  free : régénérée après réécriture de la page",
               r.status_code == 200 and os.path.getmtime(wm) != m1
               and SECRET not in _texte(r.content)
               and "AUTRE-TEXTE" not in _texte(r.content))

            # ── Pages absentes ─────────────────────────────────────────────
            r = client.get(f"{base}/{j_libre}/pages/3", headers=h_libre)
            ok("PAGE  non prête (3) : 404", r.status_code == 404,
               f"status={r.status_code}")
            r = client.get(f"{base}/{j_libre}/pages/99", headers=h_libre)
            ok("PAGE  hors document (99) : 404", r.status_code == 404,
               f"status={r.status_code}")
            os.remove(os.path.join(pages, "2.pdf"))
            r = client.get(f"{base}/{j_payant}/pages/2", headers=h_payant)
            ok("PAGE  annoncée mais absente du disque : 404",
               r.status_code == 404, f"status={r.status_code}")

            # ── Propriété ──────────────────────────────────────────────────
            r = client.get(f"{base}/{j_libre}/pages", headers=h_payant)
            ok("PROPRIÉTÉ  fiche du job d'autrui : 404", r.status_code == 404,
               f"status={r.status_code}")
            r = client.get(f"{base}/{j_libre}/pages/1", headers=h_payant)
            ok("PROPRIÉTÉ  page du job d'autrui : 404", r.status_code == 404,
               f"status={r.status_code}")

            # ── Job sans aperçu page à page ────────────────────────────────
            r = client.get(f"{base}/{j_sans}/pages", headers=h_libre)
            ok("SANS APERÇU  fiche : 404", r.status_code == 404,
               f"status={r.status_code}")
            r = client.get(f"{base}/{j_sans}/pages/1", headers=h_libre)
            ok("SANS APERÇU  page : 404", r.status_code == 404,
               f"status={r.status_code}")

            # ── Visiteur ───────────────────────────────────────────────────
            sans = {"X-API-Key": cfg.FRONTEND_API_KEY}
            r = client.get(f"{base}/{j_libre}/pages", headers=sans)
            ok("VISITEUR  fiche sans session refusée (401)",
               r.status_code == 401, f"status={r.status_code}")
            r = client.get(f"{base}/{j_libre}/pages/1", headers=sans)
            ok("VISITEUR  page sans session refusée (401)",
               r.status_code == 401, f"status={r.status_code}")

            # ── Déconnexion : les pages gardées par le navigateur partent ──
            r = client.post("/api/auth/logout", headers=h_payant)
            ok("DECONNEXION  Clear-Site-Data: \"cache\"",
               r.status_code == 200 and r.headers.get("clear-site-data") == '"cache"',
               f"{r.status_code} {r.headers.get('clear-site-data')}")
    finally:
        for jid in ids:
            jobs.forget(jid)
        shutil.rmtree(dossier_tmp, ignore_errors=True)
        async with async_session() as db:
            for u in (libre, payant):
                obj = await db.get(User, u.id)
                if obj:
                    await db.delete(obj)
            await db.commit()

    # ── Rapport ─────────────────────────────────────────────────────────────
    print()
    for nom, cond, detail in checks:
        print(f"  {'OK  ' if cond else 'ECHEC'}  {nom}"
              + (f"   [{detail}]" if detail and not cond else ""))
    passe = sum(1 for _, c, _ in checks if c)
    print(f"\n  {passe}/{len(checks)}\n")
    return 0 if passe == len(checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
