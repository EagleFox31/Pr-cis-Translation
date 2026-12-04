"""Recrée la base precis_charge, applique les migrations du backend donné, crée 20 comptes.

Usage (python du venv backend, cwd = <backend>) : python preparer.py <backend_dir>
"""
import asyncio
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import commun  # noqa: E402

backend = os.path.abspath(sys.argv[1])
env = commun.env_serveur()
os.environ.update(env)
sys.path.insert(0, backend)


async def recreer_base():
    import asyncpg
    url = env["DATABASE_URL"].replace("postgresql+asyncpg", "postgresql")
    admin = url.rsplit("/", 1)[0] + "/postgres"
    c = await asyncpg.connect(admin)
    assert commun.BASE == "precis_charge"
    await c.execute(f'DROP DATABASE IF EXISTS "{commun.BASE}" WITH (FORCE)')
    await c.execute(f'CREATE DATABASE "{commun.BASE}"')
    await c.close()


async def creer_comptes():
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.models.user import User
    from app.core.security import hash_password
    eng = create_async_engine(env["DATABASE_URL"])
    h = hash_password(commun.MDP)
    async with async_sessionmaker(eng)() as s:
        for mail in commun.comptes():
            s.add(User(email=mail, password_hash=h, email_verified=True, plan="enterprise",
                       storage_limit=214748364800, page_credits=100000))
        for mail in commun.comptes_libres():
            s.add(User(email=mail, password_hash=h, email_verified=True, plan="free",
                       page_credits=0))
        await s.commit()
    await eng.dispose()


asyncio.run(recreer_base())
shutil.rmtree(commun.DOSSIER, ignore_errors=True)
(commun.DOSSIER / "translations").mkdir(parents=True)
subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=backend, env=os.environ,
               check=True, stdout=subprocess.DEVNULL)
asyncio.run(creer_comptes())
print("base prête,", len(commun.comptes()), "comptes")
