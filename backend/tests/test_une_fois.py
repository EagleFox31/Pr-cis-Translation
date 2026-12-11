"""Exécution unique par clé (`app.services.une_fois`) et son usage dans le
téléchargement : trois demandes simultanées du même fichier ne lancent qu'un
seul rendu.

Exécution :  python -X utf8 tests/test_une_fois.py   (depuis backend/)
Requiert PostgreSQL (partie intégration).
"""
from __future__ import annotations
import asyncio
import sys
import threading
import time

import racine  # noqa: F401  -- met backend/ sur le chemin

from app.services.une_fois import UneFois  # noqa: E402

checks: list[tuple[str, bool, str]] = []


def ok(nom, cond, detail=""):
    checks.append((nom, bool(cond), detail))


async def unitaires():
    # 1. Trois appels simultanés : une seule exécution, même résultat.
    u, n = UneFois(), [0]

    async def lente():
        n[0] += 1
        await asyncio.sleep(0.1)
        return object()
    res = await asyncio.gather(*(u.executer("k", lente) for _ in range(3)))
    ok("UNITAIRE  3 appels simultanés → 1 exécution", n[0] == 1, f"n={n[0]}")
    ok("UNITAIRE  même résultat pour tous", res[0] is res[1] is res[2])
    ok("UNITAIRE  clé retirée à la fin", u.en_cours() == 0, f"{u.en_cours()}")

    # 2. Nouvel appel après la fin : nouvelle exécution.
    await u.executer("k", lente)
    ok("UNITAIRE  appel après la fin → nouvelle exécution", n[0] == 2, f"n={n[0]}")

    # 3. Clés différentes : exécutions séparées.
    n[0] = 0
    await asyncio.gather(u.executer("a", lente), u.executer("b", lente))
    ok("UNITAIRE  clés différentes → 2 exécutions", n[0] == 2, f"n={n[0]}")

    # 4. Exception partagée, puis clé libérée.
    m = [0]

    async def echoue():
        m[0] += 1
        await asyncio.sleep(0.05)
        raise ValueError("rendu impossible")
    res = await asyncio.gather(*(u.executer("e", echoue) for _ in range(2)),
                               return_exceptions=True)
    ok("UNITAIRE  exception partagée (1 exécution, 2 ValueError)",
       m[0] == 1 and all(isinstance(r, ValueError) for r in res), f"m={m[0]} {res}")
    ok("UNITAIRE  clé libérée après une exception", u.en_cours() == 0)

    # 5. Un demandeur annulé n'interrompt pas les autres.
    n[0] = 0
    t1 = asyncio.ensure_future(u.executer("c", lente))
    t2 = asyncio.ensure_future(u.executer("c", lente))
    await asyncio.sleep(0.02)
    t1.cancel()
    r2 = await t2
    ok("UNITAIRE  annulation d'un demandeur : l'autre reçoit le résultat",
       t1.cancelled() and r2 is not None and n[0] == 1, f"n={n[0]}")


async def integration():
    import test_download_format_integrity as modele
    from app.api import documents as appmod
    from app.models import User

    n, verrou = [0], threading.Lock()

    def rendu_lent(*a, **k):
        with verrou:
            n[0] += 1
        time.sleep(0.6)
        return modele._real_pptx_bytes()
    vrai = appmod.render_translation_bytes
    appmod.render_translation_bytes = rendu_lent
    ctx = await modele._monter("pptx")
    try:
        async def telecharger():
            async with modele.async_session() as db:
                user = await db.get(User, ctx["user_id"])
                res = await racine.lu(await appmod.download_document(
                    ctx["doc_id"], user=user, db=db))
                return bytes(res.body)
        corps = await asyncio.gather(*(telecharger() for _ in range(3)))
        ok("INTÉGR.  3 téléchargements simultanés → 1 rendu", n[0] == 1, f"n={n[0]}")
        ok("INTÉGR.  les 3 reçoivent le même PPTX natif",
           all(c[:2] == b"PK" for c in corps) and corps[0] == corps[1] == corps[2])
        await telecharger()
        ok("INTÉGR.  téléchargement ultérieur → nouveau rendu", n[0] == 2, f"n={n[0]}")
    finally:
        await modele._demonter(ctx)
        appmod.render_translation_bytes = vrai


async def run():
    await unitaires()
    await integration()
    for nom, cond, detail in checks:
        print(("  OK  " if cond else " FAIL ") + f"  {nom}"
              + (f"   [{detail}]" if not cond and detail else ""))
    n_ok = sum(c for _, c, _ in checks)
    print(f"\n{n_ok}/{len(checks)}")
    return n_ok == len(checks)


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(run()) else 1)
