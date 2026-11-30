"""Environnement isolé de la mesure de charge : base precis_charge, port 8012."""
import os
from pathlib import Path

ICI = Path(__file__).resolve().parent
# .env du backend dont on copie la configuration (base, clés), sauf ce qui est
# remplacé plus bas pour isoler la mesure.
ENV_SOURCE = Path(os.getenv("CHARGE_ENV", ICI.parents[1] / ".env"))
# Port et base fixés exprès, sans variable : la mesure ne doit jamais pouvoir
# viser le service ou la base réels.
PORT = 8012
BASE = "precis_charge"
DOSSIER = ICI / "donnees"
NB_COMPTES = 20


def _mot_de_passe() -> str:
    """Mot de passe des comptes de la base jetable : CHARGE_MDP, sinon tiré au
    hasard une fois et gardé dans `donnees/` (exclu du dépôt)."""
    if os.getenv("CHARGE_MDP"):
        return os.environ["CHARGE_MDP"]
    fichier = DOSSIER / "mdp.txt"
    if not fichier.exists():
        import secrets
        DOSSIER.mkdir(parents=True, exist_ok=True)
        fichier.write_text(secrets.token_urlsafe(16) + "!", encoding="utf-8")
    return fichier.read_text(encoding="utf-8").strip()


MDP = _mot_de_passe()


def lire_env() -> dict:
    env = {}
    for ligne in ENV_SOURCE.read_text(encoding="utf-8").splitlines():
        ligne = ligne.strip()
        if ligne and not ligne.startswith("#") and "=" in ligne:
            k, v = ligne.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def env_serveur() -> dict:
    env = lire_env()
    url = env["DATABASE_URL"].rsplit("/", 1)[0] + "/" + BASE
    env.update({
        "DATABASE_URL": url,
        "TRANSLATIONS_DIR": str(DOSSIER / "translations"),
        "DEEPSEEK_BASE_URL": "http://127.0.0.1:9099",
        "EMAIL_ENABLED": "false",
        "ADMIN_EMAIL": "",
        "PYTHONUTF8": "1",
    })
    return env


def comptes() -> list[str]:
    return [f"charge{i:02d}@example.com" for i in range(NB_COMPTES)]


def comptes_libres() -> list[str]:
    """Visiteurs gratuits de S4 (plan free, sans crédits)."""
    return [f"libre{i:02d}@example.com" for i in range(10)]
