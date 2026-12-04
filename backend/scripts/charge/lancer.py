"""Lance le backend donné sur 8012 avec l'environnement isolé. Usage : python lancer.py <backend_dir>"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import commun  # noqa: E402

backend = os.path.abspath(sys.argv[1])
os.environ.update(commun.env_serveur())
os.chdir(backend)
sys.path.insert(0, backend)
import uvicorn  # noqa: E402

uvicorn.run("main:app", host="127.0.0.1", port=commun.PORT, log_level="warning")
