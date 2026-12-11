"""Joue S1, S2, S3, S6 contre le serveur 8012 et résume. Usage : python jouer.py <etiquette> [S1 S2 ...]

Python système (psutil) ; Locust vient du venv isolé.
"""
import csv
import os
import subprocess
import sys
import time
from pathlib import Path

ICI = Path(__file__).resolve().parent
# Locust dans un venv à part (il fige ses propres versions de gevent) : $CHARGE_LOCUST.
LOCUST = os.getenv("CHARGE_LOCUST", "locust")
SCENARIOS = {
    "S1": (["Bibliotheque"], 20, "60s"),
    "S2": (["Traducteur", "Bibliotheque"], 30, "180s"),
    "S3": (["GrosEnvoi"], 10, "180s"),
    "S6": (["Martele", "Bibliotheque"], 21, "90s"),
}
etiquette = sys.argv[1]
choix = sys.argv[2:] or list(SCENARIOS)
sortie = ICI / "resultats" / etiquette
sortie.mkdir(parents=True, exist_ok=True)

for nom in choix:
    classes, users, duree = SCENARIOS[nom]
    mem = subprocess.Popen([sys.executable, str(ICI / "memoire.py"), str(sortie / f"{nom}-memoire.csv")],
                           stdout=subprocess.PIPE, text=True)
    time.sleep(1)
    subprocess.run([str(LOCUST), "-f", str(ICI / "locustfile.py"), "--headless", "-u", str(users), "-r", "10",
                    "-t", duree, "-H", "http://127.0.0.1:8012", "--csv", str(sortie / nom), "--only-summary",
                    "--stop-timeout", "5", *classes],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    mem.terminate() if sys.platform != "win32" else subprocess.run(["taskkill", "/PID", str(mem.pid), "/F"],
                                                                   capture_output=True)
    lignes = (sortie / f"{nom}-memoire.csv").read_text(encoding="utf-8").splitlines()
    pic = max((int(l.split(";")[1]) for l in lignes if l and l[0].isdigit()), default=0)
    vivant = subprocess.run(["curl", "-s", "-o", "NUL", "-w", "%{http_code}", "--max-time", "5",
                             "http://127.0.0.1:8012/health"], capture_output=True, text=True).stdout
    print(f"\n== {etiquette} {nom} : pic mémoire {pic} Mo, /health après = {vivant}")
    with open(sortie / f"{nom}_stats.csv", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["Name"] == "Aggregated":
                continue
            print(f"  {r['Type']:5} {r['Name'][:28]:28} n={r['Request Count']:>5} échecs={r['Failure Count']:>4} "
                  f"p50={r['50%']:>6} p95={r['95%']:>6} max={float(r['Max Response Time']):8.0f} ms")
    err = sortie / f"{nom}_failures.csv"
    if err.exists():
        for r in list(csv.DictReader(open(err, encoding="utf-8")))[:4]:
            print(f"  ! {r['Name'][:24]} x{r['Occurrences']} : {r['Error'][:110]}")
    time.sleep(5)
