"""Joue S4, S5, S7 (rendus et filigrane) contre le serveur 8012. Usage : python rendus.py <etiquette> [S4 S5 S7]

Ces scénarios suivent des documents précis (pages filigranées, fichiers de rendu
créés) : des threads simples conviennent mieux que Locust. Python système
(requests, psutil, PyMuPDF).
  S4 : 10 visiteurs gratuits suivent la traduction d'un PPTX de 75 diapositives ;
       chaque événement de page relance /partial, comme le site.
  S5 : 5 gros PDF traduits, rendus effacés, puis 4 téléchargements simultanés par document.
  S7 : PPTX et DOCX traduits et ouverts une fois (rendu en cache), puis le
       lendemain d'une mise à jour des moteurs PPTX et DOCX (rendus renommés) :
       10 ouvertures. Depuis M3, une mise à jour du moteur PDF ne les touche plus.
"""
import glob
import json
import os
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import fitz
import requests

ICI = Path(__file__).resolve().parent
URL = "http://127.0.0.1:8012"
TRAD = ICI / "donnees" / "translations"
_data = json.loads((ICI / "jetons.json").read_text(encoding="utf-8"))
API_KEY = _data["api_key"]
TYPES = {"pdf": "application/pdf",
         "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
         "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


def entetes(jeton):
    return {"Authorization": f"Bearer {jeton}", "X-API-Key": API_KEY}


def traduire(jeton, fichier):
    ext = fichier.rsplit(".", 1)[1]
    with open(ICI / fichier, "rb") as f:
        r = requests.post(f"{URL}/api/translate", headers=entetes(jeton),
                          files={"file": (fichier, f, TYPES[ext])},
                          data={"target_lang": "fr", "quality": "fast"}, timeout=600)
    if r.status_code != 200:
        raise RuntimeError(f"translate {r.status_code} {r.text[:200]}")
    return r.json()


def suivre(jeton, job_id, a_chaque_page=None, limite=1800):
    """Flux SSE jusqu'à la fin ; appelle `a_chaque_page` sur page done/copied et partial."""
    t0 = time.time()
    with requests.get(f"{URL}/api/translate/events/{job_id}?token={jeton}", headers=entetes(jeton),
                      stream=True, timeout=limite) as r:
        for ligne in r.iter_lines(decode_unicode=True):
            if not ligne or not ligne.startswith("data:"):
                continue
            msg = json.loads(ligne[5:])
            t = msg.get("type")
            if a_chaque_page and (t == "partial" or (t == "page" and msg.get("status") in ("done", "copied"))):
                a_chaque_page()
            if t == "done":
                return time.time() - t0
            if t in ("error", "stopped"):
                raise RuntimeError(f"job {job_id} : {ligne[:200]}")
    raise RuntimeError(f"flux coupé {job_id}")


class Partiel:
    """Comme le site : un /partial à la fois, un seul en attente."""

    def __init__(self, jeton, job_id):
        self.jeton, self.job_id = jeton, job_id
        self.sale, self.fin = threading.Event(), False
        self.appels, self.durees, self.pages, self.statuts = 0, [], 0, {}
        self.fil = threading.Thread(target=self._boucle, daemon=True)
        self.fil.start()

    def demander(self):
        self.sale.set()

    def _boucle(self):
        while True:
            self.sale.wait()
            if self.fin and not self.sale.is_set():
                return
            self.sale.clear()
            t0 = time.time()
            r = requests.get(f"{URL}/api/translate/partial/{self.job_id}", headers=entetes(self.jeton),
                             timeout=300)
            self.durees.append(time.time() - t0)
            self.appels += 1
            self.statuts[r.status_code] = self.statuts.get(r.status_code, 0) + 1
            if r.status_code == 200:
                # Pages rastérisées par cet appel : tout le PDF renvoyé (plan gratuit).
                self.pages += fitz.open(stream=r.content, filetype="pdf").page_count
            if self.fin and not self.sale.is_set():
                return

    def finir(self):
        self.fin = True
        self.sale.set()
        self.fil.join()


def p(vals, q):
    if not vals:
        return 0
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(q * len(vals)))]


def ms(v):
    return f"{v * 1000:.0f}"


class Memoire:
    def __init__(self, chemin):
        self.chemin = chemin
        self.proc = subprocess.Popen([sys.executable, str(ICI / "memoire.py"), str(chemin)],
                                     stdout=subprocess.PIPE, text=True)
        time.sleep(1)

    def arreter(self):
        subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/F"], capture_output=True)
        self.proc.wait(10)
        lignes = Path(self.chemin).read_text(encoding="utf-8").splitlines()
        vals = [int(l.split(";")[1]) for l in lignes if l and l[0].isdigit()]
        return (vals[0] if vals else 0), max(vals, default=0)


def rendus_presents():
    return glob.glob(str(TRAD / "**" / "*.render.*.pdf"), recursive=True)


def s4(sortie):
    jetons = _data["jetons_libres"]
    mem = Memoire(sortie / "S4-memoire.csv")

    def visiteur(jeton):
        j = traduire(jeton, "diapos.pptx")
        part = Partiel(jeton, j["job_id"])
        d = suivre(jeton, j["job_id"], part.demander)
        part.finir()
        return d, part

    with ThreadPoolExecutor(len(jetons)) as ex:
        res = list(ex.map(visiteur, jetons))
    base, pic = mem.arreter()
    durees = [d for _, pt in res for d in pt.durees]
    statuts = {}
    for _, pt in res:
        for k, v in pt.statuts.items():
            statuts[k] = statuts.get(k, 0) + v
    print(f"== S4 : {len(res)} visiteurs, traduction p50 {statistics.median(d for d, _ in res):.0f} s")
    print(f"  /partial : {sum(pt.appels for _, pt in res)} appels {statuts}, p50 {ms(p(durees, .5))} "
          f"p95 {ms(p(durees, .95))} max {ms(max(durees, default=0))} ms")
    print(f"  pages filigranées produites : {sum(pt.pages for _, pt in res)} "
          f"(minimum utile {len(res) * 75})")
    print(f"  mémoire : départ {base} Mo, pic {pic} Mo")


def s5(sortie):
    jetons = _data["jetons"][:5]
    with ThreadPoolExecutor(5) as ex:
        jobs = list(ex.map(lambda jt: (jt, traduire(jt, "lourd.pdf")), jetons))
        list(ex.map(lambda x: suivre(x[0], x[1]["job_id"]), jobs))
    for f in rendus_presents():
        os.remove(f)
    mem = Memoire(sortie / "S5-memoire.csv")
    t0 = time.time()

    def telecharger(x):
        jt, j = x
        t = time.time()
        r = requests.get(f"{URL}/api/documents/{j['document_id']}/download", headers=entetes(jt),
                         timeout=600)
        return r.status_code, time.time() - t, len(r.content)

    with ThreadPoolExecutor(20) as ex:
        res = list(ex.map(telecharger, [x for x in jobs for _ in range(4)]))
    total = time.time() - t0
    base, pic = mem.arreter()
    durees = [d for _, d, _ in res]
    print(f"== S5 : 20 téléchargements ({len(jobs)} documents x 4) en {total:.1f} s, "
          f"statuts {sorted(set(s for s, _, _ in res))}")
    print(f"  durée p50 {ms(p(durees, .5))} p95 {ms(p(durees, .95))} max {ms(max(durees))} ms")
    print(f"  fichiers de rendu après : {len(rendus_presents())} (attendu {len(jobs)})")
    print(f"  mémoire : départ {base} Mo, pic {pic} Mo")


def s7(sortie):
    jetons = _data["jetons"][5:15]
    fichiers = ["diapos.pptx" if i % 2 == 0 else "rapport.docx" for i in range(len(jetons))]
    with ThreadPoolExecutor(10) as ex:
        jobs = list(ex.map(lambda x: (x[0], traduire(*x)), zip(jetons, fichiers)))
        list(ex.map(lambda x: suivre(x[0], x[1]["job_id"]), jobs))

    def ouvrir(x):
        jt, j = x
        t = time.time()
        r = requests.get(f"{URL}/api/documents/{j['document_id']}/preview?page=1", headers=entetes(jt),
                         timeout=600)
        return r.status_code, time.time() - t

    with ThreadPoolExecutor(10) as ex:
        premiere = list(ex.map(ouvrir, jobs))
        chaud = list(ex.map(ouvrir, jobs))
    # Mise à jour des moteurs PPTX et DOCX : la version dans le nom des rendus
    # change (depuis M3, celle du moteur PDF n'entre plus dans leur nom).
    rendus = rendus_presents()
    for f in rendus:
        os.replace(f, f.replace(".render.", ".render.ancien-"))
    mem = Memoire(sortie / "S7-memoire.csv")
    with ThreadPoolExecutor(10) as ex:
        apres = list(ex.map(ouvrir, jobs))
    base, pic = mem.arreter()
    for nom, res in (("1re ouverture", premiere), ("cache chaud", chaud), ("après mise à jour", apres)):
        d = [x for _, x in res]
        print(f"  {nom:18} statuts {sorted(set(s for s, _ in res))} p50 {ms(p(d, .5))} "
              f"max {ms(max(d))} ms")
    print(f"== S7 : {len(rendus)} rendus invalidés ; mémoire pendant la reprise : départ {base} Mo, "
          f"pic {pic} Mo (fichiers {', '.join(sorted(set(fichiers)))})")


if __name__ == "__main__":
    etiquette = sys.argv[1]
    sortie = ICI / "resultats" / etiquette
    sortie.mkdir(parents=True, exist_ok=True)
    for nom in sys.argv[2:] or ["S4", "S5", "S7"]:
        globals()[nom.lower()](sortie)
