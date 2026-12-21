"""Scénarios de charge (etude-tenue-en-charge §7). Choisir les classes en ligne de commande.

S1 Bibliotheque · S2 Traducteur (+ Bibliotheque) · S3 GrosEnvoi · S6 Martele (+ Bibliotheque)
"""
import itertools
import json
import time
from pathlib import Path

from locust import HttpUser, between, constant, events, task

ICI = Path(__file__).resolve().parent
_data = json.loads((ICI / "jetons.json").read_text(encoding="utf-8"))
_tours = itertools.cycle(_data["jetons"])
API_KEY = _data["api_key"]


class Base(HttpUser):
    abstract = True

    def on_start(self):
        self.jeton = next(_tours)
        self.client.headers.update({"Authorization": f"Bearer {self.jeton}", "X-API-Key": API_KEY})

    def traduire(self, fichier="petit.pdf", nom="trad"):
        with open(ICI / fichier, "rb") as f:
            r = self.client.post("/api/translate", files={"file": (fichier, f, "application/pdf")},
                                 data={"target_lang": "fr", "quality": "fast"}, name=f"{nom} lancer")
        return r.json() if r.status_code == 200 else None

    def suivre(self, job_id, limite=600):
        """Suit le job en direct (SSE) jusqu'à la fin ; renvoie la durée ou None."""
        t0 = time.time()
        try:
            with self.client.get(f"/api/translate/events/{job_id}?token={self.jeton}", stream=True,
                                 name="suivi SSE", timeout=limite, catch_response=True) as r:
                for ligne in r.iter_lines(decode_unicode=True):
                    if ligne and '"type": "done"' in ligne:
                        r.success()
                        return time.time() - t0
                    if ligne and ('"type": "error"' in ligne or '"type": "stopped"' in ligne):
                        r.failure(ligne[:200])
                        return None
                    if time.time() - t0 > limite:
                        r.failure("suivi trop long")
                        return None
                r.success()
        except Exception as e:  # coupure = serveur tombé ou gelé
            events.request.fire(request_type="SSE", name="suivi coupé", response_time=0,
                                response_length=0, exception=e, context={})
        return time.time() - t0


class Bibliotheque(Base):
    wait_time = between(1, 3)

    @task
    def bibliotheque(self):
        self.client.get("/api/documents", name="bibliotheque")


class Traducteur(Base):
    """Une traduction suivie en direct, puis l'utilisateur reste inactif."""
    fixed_count = 10
    wait_time = constant(3600)

    @task
    def une_traduction(self):
        j = self.traduire()
        if j:
            d = self.suivre(j["job_id"])
            events.request.fire(request_type="JOB", name="traduction complète", response_time=(d or 0) * 1000,
                                response_length=0, exception=None, context={})


class GrosEnvoi(Base):
    """Envoi de 100 Mo puis lancement ; 503 + Retry-After attendu au-delà de la capacité."""
    wait_time = constant(3600)

    @task
    def envoi(self):
        with open(ICI / "gros.pdf", "rb") as f:
            r = self.client.post("/api/upload?nom=gros.pdf", data=f, name="envoi 100 Mo",
                                 headers={"Content-Type": "application/octet-stream"}, timeout=600)
        if r.status_code != 200:
            return
        with self.client.post("/api/translate", data={"upload_id": r.json()["upload_id"], "target_lang": "fr",
                                                      "quality": "fast"},
                              name="gros lancer", catch_response=True, timeout=600) as rr:
            if rr.status_code == 503 and rr.headers.get("Retry-After"):
                rr.success()  # refus propre = comportement voulu
                events.request.fire(request_type="REFUS", name="503 + Retry-After", response_time=0,
                                    response_length=0, exception=None, context={})


class Martele(Base):
    """Un script appelle l'aperçu en boucle, sans pause."""
    wait_time = constant(0)
    fixed_count = 1
    doc_id = None

    def on_start(self):
        super().on_start()
        j = self.traduire(nom="martele")
        if j:
            self.suivre(j["job_id"])
            self.doc_id = j["document_id"]

    @task
    def apercu(self):
        if not self.doc_id:
            time.sleep(1)
            return
        with self.client.get(f"/api/documents/{self.doc_id}/preview?page=1", name="apercu en boucle",
                             catch_response=True) as r:
            if r.status_code == 429:
                r.success()
                events.request.fire(request_type="REFUS", name="429", response_time=0,
                                    response_length=0, exception=None, context={})
