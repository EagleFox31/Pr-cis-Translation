"""M3 : la clé du cache d'aperçu suit le moteur qui a produit le rendu.

Une mise à jour du moteur PDF ne doit plus effacer les aperçus PPTX/DOCX, et
une mise à jour du moteur PPTX doit rendre ses aperçus introuvables.

Exécution :  cd backend && venv/Scripts/python.exe -X utf8 tests/test_cle_rendu_moteur.py
"""
from __future__ import annotations
import os
import shutil
import sys
import tempfile
import time

import racine  # noqa: F401  -- met backend/ sur le chemin

from app.services import render_cache                          # noqa: E402
from engines.docx import version as v_docx                     # noqa: E402
from engines.pdf.version import ENGINE_VERSION                 # noqa: E402
from engines.pptx import version as v_pptx                     # noqa: E402


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    def ok(nom, cond, detail=""):
        checks.append((nom, bool(cond), detail))

    tmp = tempfile.mkdtemp(prefix="cle_rendu_")
    vrai_pdf, vrai_pptx = render_cache.ENGINE_VERSION, v_pptx.__version__
    try:
        trad = os.path.join(tmp, "translated.json")
        with open(trad, "w", encoding="utf-8") as f:
            f.write("{}")
        ancien = time.time() - 60
        os.utime(trad, (ancien, ancien))

        ok("NOM  un PDF garde le nom de toujours (aucun rendu PDF perdu)",
           render_cache.cache_path_for(trad, "pdf") == f"{trad}.render.{ENGINE_VERSION}.pdf")
        ok("NOM  un PPTX porte la version du moteur PPTX",
           render_cache.cache_path_for(trad, "pptx")
           == f"{trad}.render.pptx-{v_pptx.__version__}.pdf")
        ok("NOM  un DOCX porte la version du moteur DOCX",
           render_cache.cache_path_for(trad, "docx")
           == f"{trad}.render.docx-{v_docx.__version__}.pdf")
        versions = render_cache.versions_rendu()
        ok("TABLE  chaque moteur versionné a sa version de rendu",
           versions.get("pdf") == ENGINE_VERSION
           and versions.get("pptx") == f"pptx-{v_pptx.__version__}"
           and versions.get("docx") == f"docx-{v_docx.__version__}", str(versions))
        try:
            render_cache.cache_path_for(trad, "../x")
            ok("FORMAT  un format invalide est refusé", False)
        except ValueError:
            ok("FORMAT  un format invalide est refusé", True)
        try:
            render_cache.cache_path_for(trad, "txt")
            ok("FORMAT  un format sans moteur est refusé (ValueError)", False)
        except ValueError:
            ok("FORMAT  un format sans moteur est refusé (ValueError)", True)

        render_cache.store_render(b"%PDF pptx", trad, render_cache.marque_polices(),
                                  ext="pptx")
        ok("PPTX  le rendu est écrit et relu sous sa clé",
           render_cache.cache_valid(trad, "pptx") is not None)

        render_cache.ENGINE_VERSION = "v99.0.0"
        ok("PDF MIS À JOUR  l'aperçu PPTX reste valide",
           render_cache.cache_valid(trad, "pptx") is not None)
        render_cache.ENGINE_VERSION = vrai_pdf

        v_pptx.__version__ = "99.0.0"
        ok("PPTX MIS À JOUR  l'ancien aperçu PPTX est introuvable",
           render_cache.cache_valid(trad, "pptx") is None)
        v_pptx.__version__ = vrai_pptx
        vrai_docx = v_docx.__version__
        v_docx.__version__ = "99.0.0"
        ok("DOCX MIS À JOUR  l'aperçu PPTX reste valide",
           render_cache.cache_valid(trad, "pptx") is not None)
        v_docx.__version__ = vrai_docx
        ok("PPTX  revenu à la même version, l'aperçu est retrouvé",
           render_cache.cache_valid(trad, "pptx") is not None)

        render_cache.invalider(trad)
        ok("INVALIDER  sans format, un aperçu PPTX est écarté",
           render_cache.cache_valid(trad, "pptx") is None)
    finally:
        render_cache.ENGINE_VERSION, v_pptx.__version__ = vrai_pdf, vrai_pptx
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    for nom, cond, detail in checks:
        print(f"  {'OK  ' if cond else 'ECHEC'}  {nom}"
              + (f"   [{detail}]" if detail and not cond else ""))
    passe = sum(1 for _, c, _ in checks if c)
    print(f"\n  {passe}/{len(checks)}\n")
    return 0 if passe == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
