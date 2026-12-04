"""Configuration : tout ce que l'environnement décide, lu en UN seul endroit.

Avant, `os.getenv` était appelé depuis huit modules. Retrouver ce qu'une
variable pilotait supposait de fouiller le dépôt, et une valeur par défaut
pouvait différer d'un appel à l'autre sans que rien ne le signale.

Les chemins sont dérivés de l'emplacement de ce fichier, jamais du répertoire
courant : l'application doit se comporter pareil qu'on la lance depuis la
racine du dépôt, depuis `backend/`, ou via un service système.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

# `backend/` — deux crans au-dessus de `backend/app/config.py`.
BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_DIR.parent

# Charger .env depuis le dossier backend/, quel que soit le cwd
load_dotenv(BACKEND_DIR / ".env")

logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(message)s")
logger = logging.getLogger("backend_app")

# Sous `uvicorn --reload`, le module applicatif est importé DEUX fois : dans le
# process parent (qui appelle load_app() pour échouer vite) et dans le worker.
# Les messages d'init sont donc empilés ici puis émis dans le lifespan, que seul
# le worker traverse — sinon chaque ligne apparaît en double au démarrage.
STARTUP_NOTES: list[tuple[int, str]] = []


def note(level: int, message: str) -> None:
    """Empile un message d'initialisation, affiché au démarrage du worker."""
    STARTUP_NOTES.append((level, message))


# ── Accès ────────────────────────────────────────────────────────────────────
# Clé RÉVOQUÉE le 27/07/2026. Elle a vécu dans `.env.example` et dans le bundle
# du frontend, donc dans neuf commits : elle est publique. Elle n'est plus une
# valeur de repli — la garder comme défaut, c'était laisser le dépôt contenir
# une clé qui marche. Elle ne subsiste ICI que pour être REFUSÉE, afin qu'un
# vieux `.env` recopié ne la ressuscite pas en silence.
DEFAUT_FRONTEND_API_KEY = "precis_frontend_secure_key_2026_xK9mP2vL"
FRONTEND_API_KEY = os.getenv("FRONTEND_API_KEY", "")

_DEV_ORIGINS = [
    "http://localhost:5173", "http://localhost:3000", "http://localhost:3001",
    "http://127.0.0.1:5173", "http://127.0.0.1:3000", "http://127.0.0.1:3001",
]
_origins_str = os.getenv(
    "ALLOWED_ORIGINS",
    "http://localhost:5173,http://localhost:8000,http://127.0.0.1:5173,"
    "http://127.0.0.1:8000,http://localhost:3000,http://localhost:3001,"
    "http://127.0.0.1:3001")
# Les origines DÉCLARÉES par l'exploitant, avant tout ajout de confort : c'est
# cette liste-là — et elle seule — qui dit si l'on sert un domaine public.
DECLARED_ORIGINS = [o.strip() for o in _origins_str.split(",") if o.strip()]


# ── Sommes-nous en production ? ──────────────────────────────────────────────
# Question posée ICI, avant de composer ALLOWED_ORIGINS, parce que la réponse
# décide de sa composition.
#
# DEUX SIGNAUX, dont un qu'on ne peut pas oublier. Si l'on ne s'appuyait que sur
# `PRECIS_ENV=production`, oublier cette variable — l'oubli même que tout ceci
# rattrape — désarmerait la protection. Or servir une interface depuis un vrai
# domaine OBLIGE à déclarer son origine ci-dessus. Une origine déclarée qui
# n'est ni `localhost` ni `127.0.0.1`, c'est un déploiement, quoi qu'en dise
# `PRECIS_ENV`.
#
# Le faux positif est sans danger (on réclame un vrai secret à un développeur,
# ce qui est le bon conseil) ; le faux négatif met un service en ligne avec un
# secret connu de tous. D'où un test qui penche du côté strict.

def _est_locale(origine: str) -> bool:
    hote = (urlparse(origine).hostname or "").lower()
    return hote in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "")


IS_PRODUCTION = (
    os.getenv("PRECIS_ENV", "").strip().lower() in ("prod", "production")
    or any(not _est_locale(o) for o in DECLARED_ORIGINS)
)

# Les six origines de développement étaient ajoutées INCONDITIONNELLEMENT, y
# compris en ligne : un service en production autorisait `http://localhost:5173`
# à l'appeler. Ce n'est pas anodin — une page servie depuis la machine d'un
# visiteur (un outil local, une extension, un serveur de développement laissé
# ouvert) se voyait accorder l'accès complet à l'API de production, clé d'API
# comprise puisqu'elle voyage dans le bundle.
#
# En production, on ne garde donc QUE ce que l'exploitant a déclaré. En
# développement, le confort reste : les six adresses habituelles marchent sans
# rien configurer.
ALLOWED_ORIGINS = list(set(
    DECLARED_ORIGINS if IS_PRODUCTION else DECLARED_ORIGINS + _DEV_ORIGINS))


# ── Base de données ──────────────────────────────────────────────────────────
# Lue ICI et non dans `core/database.py`, qui appelait `load_dotenv` sur
# `app/core/.env` — un chemin qui n'existe pas. Ce module ne voyait donc le
# `.env` que par l'effet de bord de l'import de `config`, et retombait sinon
# SILENCIEUSEMENT sur l'URL de démonstration ci-dessous.
DEFAUT_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@localhost:5432/precis"
DATABASE_URL = os.getenv("DATABASE_URL", DEFAUT_DATABASE_URL)


# ── Authentification ─────────────────────────────────────────────────────────
# Idem : `core/security.py` lisait ces variables de son côté. Le garde-fou de
# production doit vérifier la valeur qui SIGNE réellement les jetons — s'il
# contrôlait une autre lecture, il pourrait donner un feu vert sur un secret que
# personne n'utilise.
DEFAUT_JWT_SECRET = "change-me-in-production-64-chars-minimum!!"
JWT_SECRET = os.getenv("JWT_SECRET", DEFAUT_JWT_SECRET)
JWT_EXPIRY_MINUTES = int(os.getenv("JWT_EXPIRY_MINUTES", "60"))
REFRESH_TOKEN_EXPIRY_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRY_DAYS", "30"))

# ── Envois ───────────────────────────────────────────────────────────────────
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100 Mo
ALLOWED_EXTENSIONS = {"txt", "pdf", "docx", "pptx", "xlsx"}

# ── Stockage ─────────────────────────────────────────────────────────────────
# Surchargeable : une suite de tests peut travailler dans un magasin jetable.
TRANSLATIONS_DIR = os.getenv("TRANSLATIONS_DIR") or str(BACKEND_DIR / "translations")
os.makedirs(TRANSLATIONS_DIR, exist_ok=True)
# Cache des polices téléchargées par le moteur PDF : même racine que le reste.
os.environ.setdefault("PRECIS_FONTS_CACHE", os.path.join(TRANSLATIONS_DIR, "_polices"))

# L'aperçu côte-à-côte s'appuie sur pdf.js : pour obtenir un rendu EXACT des
# formats non-PDF (DOCX, PPTX, TXT), on les convertit en PDF via LibreOffice
# headless. La conversion ne sert QUE l'aperçu — le téléchargement garde le
# format d'origine. Résultats mis en cache disque (clé = hash du contenu).
PREVIEW_CACHE_DIR = os.path.join(TRANSLATIONS_DIR, "_previews")
# Plafond de ce cache : au-delà, les conversions les moins récemment servies
# sont effacées (elles se refont à la demande). Sans borne, il ne faisait que
# grossir.
PREVIEW_CACHE_MAX_BYTES = int(os.getenv("PREVIEW_CACHE_MAX_MB", "500")) * 1024 * 1024
# Pages filigranées des aperçus d'essai, gardées toutes prêtes (étude lot 4, G5).
# Au-delà du plafond, les moins récemment servies sont effacées (elles se
# refont à la demande). « none » ou 0 = pas de plafond.
FILIGRANE_CACHE_DIR = os.path.join(TRANSLATIONS_DIR, "_filigranes")
# Mo ; `none` ou 0 = aucune limite. Une valeur mal écrite arrête le démarrage :
# l'ignorer laisserait le cache grossir sans borne, sans que personne le sache.
_filig_max = (os.getenv("FILIGRANE_CACHE_MAX_MO") or "300").strip().lower()
if _filig_max != "none" and not _filig_max.isdigit():
    raise RuntimeError(f"FILIGRANE_CACHE_MAX_MO={_filig_max!r} : un nombre de Mo (ou none).")
FILIGRANE_CACHE_MAX_BYTES: int | None = (None if _filig_max == "none"
                                         else (int(_filig_max) * 1024 * 1024) or None)
# Aperçus entiers assemblés depuis les pages (mémoire du processus) : total en
# Mo des assemblages gardés. Le nombre seul (8) laissait 8 partiels de plusieurs
# dizaines de Mo en mémoire. `none` ou 0 = aucune limite de taille.
_assembles_max = (os.getenv("APERCU_ASSEMBLES_MAX_MO") or "64").strip().lower()
if _assembles_max != "none" and not _assembles_max.isdigit():
    raise RuntimeError(f"APERCU_ASSEMBLES_MAX_MO={_assembles_max!r} : un nombre de Mo (ou none).")
APERCU_ASSEMBLES_MAX_BYTES: int | None = (None if _assembles_max == "none"
                                          else (int(_assembles_max) * 1024 * 1024) or None)
# Une traduction que plus aucun Document ne cite est effacée au démarrage passé
# ce délai : le temps qu'une relance après échec reprenne les pages déjà
# traduites (et payées en appels IA) au lieu de tout refaire.
TRADUCTION_ORPHELINE_GRACE_S = int(os.getenv("TRADUCTION_ORPHELINE_GRACE_JOURS", "7")) * 86400
# Espace disque gardé libre : en dessous, les nouveaux envois sont refusés (507)
# et les admins alertés. La base partage ce disque : pleine, elle s'arrête et
# tout le site avec. « none » ou 0 = pas de garde.
_disque_min = (os.getenv("DISQUE_LIBRE_MIN_MO") or "2048").strip().lower()
DISQUE_LIBRE_MIN_MO: int | None = (int(_disque_min) or None) if _disque_min.isdigit() else None

# ── Rétention des jobs ───────────────────────────────────────────────────────
# Un job terminé reste consultable (partiel/résultat) pendant cette durée, puis
# est oublié et son PDF partiel effacé. Le commentaire d'origine promettait ce
# ménage (« nettoyés après 30 minutes ») mais RIEN ne l'implémentait : les jobs
# s'accumulaient en mémoire et les partial_*.pdf sur le disque, sans borne.
JOB_RETENTION_SECONDS = 30 * 60
# Un job encore « en vie » au-delà de cette durée a perdu son worker (plantage
# sans job_error) : on l'oublie aussi.
JOB_MAX_AGE_SECONDS = 24 * 3600
# Intervalle minimal entre deux écritures d'avancement en base.
PROGRESS_EVERY_S = 3.0

# ── Ordonnanceur de traduction ───────────────────────────────────────────────
# Nombre de traductions menées EN PARALLÈLE. Au-delà, les demandes attendent
# dans une file de PRIORITÉ (le plan décide de l'ordre : admin > pro > starter >
# gratuit). C'est ce qui donne corps à la vitesse vendue sur la carte de tarifs.
#
# Le coût dominant d'une traduction est le CPU de rendu : trop de workers sur
# une seule machine se marchent dessus et RALENTISSENT tout le monde. 2 est un
# défaut prudent pour un mono-serveur ; à monter avec le nombre de cœurs.
TRANSLATION_WORKERS = max(1, int(os.getenv("TRANSLATION_WORKERS", "2")))

# Diapositives menées de front DANS un job PPTX. Chaque fil garde en mémoire sa
# diapositive, ses images et les réponses du modèle : sur un hôte à mémoire
# comptée (conteneur plafonné), le baisser évite que le noyau tue le processus
# en pleine traduction.
PPTX_SLIDE_WORKERS = max(1, int(os.getenv("PPTX_SLIDE_WORKERS", "4")))

# ── Lecture des scans (OCR) ──────────────────────────────────────────────────
# Documents scannés : un second ordonnanceur, à part, pour que leur attente
# devant le guichet OCR n'occupe jamais les workers des documents à texte.
OCR_SCAN_WORKERS = max(1, int(os.getenv("OCR_SCAN_WORKERS", "3")))

# Budget mémoire (voir services/memoire.py) : nombre de travaux simultanés =
# (plafond du conteneur − socle − détection d'image) ÷ part d'un travail.
# À 1 Go : (1024 − 300 − 284) ÷ 150 = 2 places. 0 = pas de budget.
MEMOIRE_TRAVAIL_MO = max(0, int(os.getenv("MEMOIRE_TRAVAIL_MO", "150")))
MEMOIRE_SOCLE_MO = max(0, int(os.getenv("MEMOIRE_SOCLE_MO", "300")))
# File d'attente affichée : au-delà de ce seuil, l'écran écrit « plus de N min »
# au lieu d'un chiffre (none/0 = toujours le chiffre). Durée supposée d'un
# travail tant qu'aucun n'a été mesuré depuis le démarrage (PPTX TSA ≈ 150 s).
_seuil_file = (os.getenv("FILE_ATTENTE_SEUIL_MIN") or "15").strip().lower()
FILE_ATTENTE_SEUIL_MIN: int | None = (int(_seuil_file) or None) if _seuil_file.isdigit() else None
FILE_ATTENTE_DUREE_DEFAUT_S = max(1, int(os.getenv("FILE_ATTENTE_DUREE_DEFAUT_S", "150")))
# Admission bornée : au-delà de ce nombre de travaux EN ATTENTE (tous comptes),
# ou de ce nombre par compte, une nouvelle traduction est refusée (503 +
# Retry-After) AVANT tout débit. none/0 = aucune limite.
_attente_max = (os.getenv("FILE_ATTENTE_MAX") or "20").strip().lower()
FILE_ATTENTE_MAX: int | None = (int(_attente_max) or None) if _attente_max.isdigit() else None
_attente_compte = (os.getenv("FILE_ATTENTE_MAX_PAR_COMPTE") or "3").strip().lower()
FILE_ATTENTE_MAX_PAR_COMPTE: int | None = (int(_attente_compte) or None) if _attente_compte.isdigit() else None
# Compartiments (voir services/memoire.py) : nombre de travaux lourds hors
# traduction menés en même temps. « rendus » = reconstruction d'un document
# traduit (téléchargement, aperçu, rendu de fond) ; « rasterisation » = pages
# filigranées des comptes d'essai. none/0 = aucune limite.
_rendus_max = (os.getenv("COMPARTIMENT_RENDUS_MAX") or "2").strip().lower()
COMPARTIMENT_RENDUS_MAX: int | None = (int(_rendus_max) or None) if _rendus_max.isdigit() else None
_raster_max = (os.getenv("COMPARTIMENT_RASTER_MAX") or "2").strip().lower()
COMPARTIMENT_RASTER_MAX: int | None = (int(_raster_max) or None) if _raster_max.isdigit() else None
# File des conversions LibreOffice en attente : au-delà, une conversion
# « préparée à l'avance » (après un envoi) est ignorée et se refera à la
# demande. none/0 = aucune limite.
_lo_max = (os.getenv("LIBREOFFICE_FILE_MAX") or "20").strip().lower()
LIBREOFFICE_FILE_MAX: int | None = (int(_lo_max) or None) if _lo_max.isdigit() else None
# Rendus de FOND (aucun écran n'attend) en attente d'une place : au-delà, le plus
# ancien est écarté (il se refera à la demande). none/0 = aucune limite.
_fond_max = (os.getenv("RENDUS_FOND_ATTENTE_MAX") or "8").strip().lower()
RENDUS_FOND_ATTENTE_MAX: int | None = (int(_fond_max) or None) if _fond_max.isdigit() else None
# Limites de débit par compte (sinon par adresse IP), au format slowapi
# (« 10/minute »). Vide ou « none » = aucune limite. Au-delà : 429 + Retry-After.
# Une valeur mal écrite arrête le démarrage : sinon slowapi l'ignorait en
# silence et la route restait sans limite.
def _limite(nom: str) -> str | None:
    v = (os.getenv(nom) or "").strip()
    if v.lower() in ("", "none", "0"):
        return None
    try:
        from limits import parse_many
    except ImportError:  # slowapi absent : aucune limite ne s'applique de toute façon
        return v
    try:
        parse_many(v)
    except ValueError:
        raise RuntimeError(f"{nom}={v!r} : format attendu « 10/minute » (ou none).") from None
    return v
LIMITE_ENVOI = _limite("LIMITE_ENVOI")              # /upload et /upload/document
LIMITE_APERCU_PDF = _limite("LIMITE_APERCU_PDF")    # /preview/pdf et /translate/analyse
LIMITE_TRADUCTION = _limite("LIMITE_TRADUCTION")    # /translate (y compris l'envoi direct)
LIMITE_SUIVI = _limite("LIMITE_SUIVI")              # /partial, /result et pages d'aperçu
LIMITE_DOCUMENTS = _limite("LIMITE_DOCUMENTS")      # téléchargement, original, aperçu, images
# Budget des lectures de fichiers reçus (aperçu, analyse, traduction) : mémoire
# totale (Mo) que les lectures simultanées peuvent retenir. Vide/none/0 = aucune
# limite (seule la mémoire mesurée du conteneur borne alors). Une lecture qui
# n'entre pas attend au plus LECTURES_ATTENTE_MAX_S secondes, puis 503.
_lect_max = (os.getenv("LECTURES_MAX_MO") or "").strip().lower()
LECTURES_MAX_MO: int | None = (int(_lect_max) or None) if _lect_max.isdigit() else None
_lect_att = (os.getenv("LECTURES_ATTENTE_MAX_S") or "30").strip()
LECTURES_ATTENTE_MAX_S: float = float(_lect_att) if _lect_att.replace(".", "", 1).isdigit() else 30.0
# Mémoire estimée retenue par un travail des compartiments (voir services/memoire.py).
MEMOIRE_RENDU_MO = max(1, int(os.getenv("MEMOIRE_RENDU_MO", "200")))
MEMOIRE_RASTER_MO = max(1, int(os.getenv("MEMOIRE_RASTER_MO", "100")))
# Attente maximale, en secondes, de la mémoire par la détection d'une image :
# au-delà, la page échoue proprement au lieu d'attendre sans fin. none/0 = aucune limite.
_ocr_mem = (os.getenv("OCR_ATTENTE_MEMOIRE_MAX_S") or "120").strip().lower()
OCR_ATTENTE_MEMOIRE_MAX_S: int | None = (int(_ocr_mem) or None) if _ocr_mem.isdigit() else None
# Temps accordé à la lecture d'UNE page (le délai ne court qu'une fois le tour
# obtenu au guichet).
OCR_DELAI_PAGE_S = max(5, int(os.getenv("OCR_DELAI_PAGE_S", "90")))
# Attente au guichet OCR au-delà de laquelle un ticket passe devant les autres.
OCR_FILE_ANTI_FAMINE_S = max(1, int(os.getenv("OCR_FILE_ANTI_FAMINE_S", "300")))
# Attente maximale au guichet pour une image de l'extension (au-delà : 503,
# le client réessaie).
OCR_DELAI_EXTENSION_S = max(5, int(os.getenv("OCR_DELAI_EXTENSION_S", "120")))
# Offre payante de l'extension (Starter, Pro) mise en avant quand la limite
# d'une page est atteinte : fermée pendant la bêta ("1" pour l'ouvrir).
EXTENSION_OFFRE = os.getenv("EXTENSION_OFFRE", "0") == "1"

# ── Modèles de traduction ────────────────────────────────────────────────────
# Deux modes, choisis par requête via le paramètre `quality` :
#  • "fast"    → modèle non-raisonnant, ~secondes/page, version stable (défaut) ;
#  • "precise" → modèle à raisonnement, alignement id↔texte fiable sur les pages
#                complexes (numéros + formules), ~2,5× plus lent que fast.
# Banc du 16/10/2026 (scripts/banc_deepseek.py, 7 pages CV / essai / brochure) :
#   flash 0,0015 $/p · flash:high 0,0032 $/p · v4-pro 0,0065 $/p ·
#   v4-pro:high 0,026 $/p et ~95 s/p. flash:high corrige les contresens de
#   flash (« Probatoire » → « Probationary ») ; v4-pro sans réflexion traduit
#   les noms d'établissements ; v4-pro:high, meilleur, coûte 8× flash:high.
# Noms surchargeables via .env ; le suffixe « :low|high|max » active la
# réflexion (cf. engines.translation_ai.decouper_modele), sans suffixe elle est
# COUPÉE. DeepSeek l'active par défaut : depuis la suppression de l'alias
# non-raisonnant `deepseek-chat` (24/07/2026), le mode « rapide » payait donc
# un raisonnement que personne n'avait demandé.
FAST_MODEL = os.getenv("DEEPSEEK_MODEL_FAST", "deepseek-flash")
PRECISE_MODEL = os.getenv("DEEPSEEK_MODEL_PRECISE", "deepseek-flash:high")


# ── Marque publique ──────────────────────────────────────────────────────────
# Nom et adresse du service, tels qu'ils apparaissent DANS l'aperçu d'essai
# (filigrane = mini-publicité). Configurables : au changement de domaine, on ne
# recompile pas le moteur d'aperçu. Le filigrane est cuit dans les pixels, donc
# ces valeurs se figent au moment du rendu — un aperçu ancien garde l'ancien
# libellé, ce qui est sans conséquence.
BRAND_NAME = os.getenv("BRAND_NAME", "PRÉCIS")
BRAND_TAGLINE = os.getenv("BRAND_TAGLINE", "Professional Translation")
PUBLIC_SITE = os.getenv("PUBLIC_SITE", "precis-translator.trigenys.com")


# ── Anti-robots à l'inscription (Cloudflare Turnstile) ───────────────────────
# Clé secrète du widget ; la clé de site va dans `frontend/.env` sous le nom
# VITE_TURNSTILE_SITE_KEY. Vide = contrôle désactivé (développement, tests).
TURNSTILE_SECRET_KEY = os.getenv("TURNSTILE_SECRET_KEY", "")

# ── Journal des erreurs ──────────────────────────────────────────────────────
# Au-delà de ce nombre de logs NON traités, l'admin reçoit une alerte e-mail —
# une seule à la fois (throttle), pour signaler qu'il y a du grain à moudre sans
# noyer sa boîte. Puis il traite (exporte) et supprime : la table ne gonfle que
# tant qu'on ne s'en occupe pas.
ERROR_LOG_ALERT_COOLDOWN = int(os.getenv("ERROR_LOG_ALERT_COOLDOWN", "3600"))  # s
# Destinataire de repli si AUCUN compte n'a le plan `admin` en base (bootstrap).
ADMIN_ALERT_EMAIL = os.getenv("ADMIN_ALERT_EMAIL") or None


# ── Garde-fou de production ──────────────────────────────────────────────────
# Tous les secrets de ce projet ont une valeur par défaut, et l'application
# démarrait avec elles sans un mot. Trois d'entre elles sont PUBLIQUES : elles
# figurent dans `.env.example`, donc dans le dépôt, donc dans tout clone. Avec
# le `JWT_SECRET` par défaut, n'importe qui forge un jeton d'accès admin ; avec
# la `FRONTEND_API_KEY` par défaut, n'importe qui déclenche nos conversions.
#
# Le garde s'appuie sur `IS_PRODUCTION`, défini plus haut — deux signaux, dont
# un qu'on ne peut pas oublier. Voir l'explication à cet endroit.

# Valeurs qu'un secret n'a JAMAIS le droit de porter en production. On y met les
# défauts du code ET les gabarits de `.env.example` : les deux diffèrent, et
# c'est le gabarit qu'un exploitant copie. `test_garde_secrets.py` vérifie
# l'accord — si `.env.example` change de gabarit sans que cette liste suive, la
# suite échoue plutôt que de laisser passer un secret public.
SECRETS_INTERDITS = {
    DEFAUT_JWT_SECRET,
    "change-me-in-production-64-chars-minimum-long-random-string",
    DEFAUT_FRONTEND_API_KEY,
    DEFAUT_DATABASE_URL,
    "your_deepseek_api_key_here",
}
# Marqueurs de gabarit : attrapent les variantes non listées (« your_x_here »,
# « changeme », « à remplacer »…) sans qu'on ait à les énumérer.
_MARQUEURS_GABARIT = ("change-me", "changeme", "change-in-", "change_in_",
                      "your_", "_here", "remplacer", "xxx", "todo",
                      # Un secret qui s'annonce PROVISOIRE est un gabarit, même
                      # sans « change-me » et même assez long pour passer le
                      # plancher. C'est le cas qui a traversé les trois
                      # contrôles : `dev-secret-key-change-in-production-…`,
                      # 64 caractères, aucun marqueur connu. Il aurait signé
                      # les jetons en production, et quiconque ayant lu ce
                      # fichier aurait pu forger un jeton d'administrateur.
                      "dev-secret", "dev_secret", "development",
                      "not-for-production", "notforproduction",
                      "insecure", "placeholder", "exemple", "example",
                      "sample", "specimen", "dummy", "factice",
                      "local-only", "local_only", "localonly")

# Longueur minimale d'un secret de signature. En dessous, HS256 se force.
JWT_SECRET_MIN_LEN = 32


def _est_gabarit(valeur: str) -> bool:
    v = (valeur or "").strip()
    if not v:
        return True
    if v in SECRETS_INTERDITS:
        return True
    bas = v.lower()
    return any(m in bas for m in _MARQUEURS_GABARIT)


def defauts_de_production() -> list[str]:
    """Liste des réglages qui interdisent une mise en ligne. Vide = bon pour le
    service. Toujours calculée, même hors production : c'est ce qui permet de
    l'AFFICHER en avertissement en développement, et de la tester."""
    fautes: list[str] = []

    if _est_gabarit(JWT_SECRET):
        fautes.append(
            "JWT_SECRET porte encore une valeur de gabarit (publique) — "
            "quiconque lit le dépôt peut forger un jeton admin. "
            "Générer : python -c \"import secrets;print(secrets.token_urlsafe(48))\"")
    elif len(JWT_SECRET) < JWT_SECRET_MIN_LEN:
        fautes.append(
            f"JWT_SECRET fait {len(JWT_SECRET)} caractères, minimum "
            f"{JWT_SECRET_MIN_LEN}.")

    if _est_gabarit(FRONTEND_API_KEY):
        fautes.append(
            "FRONTEND_API_KEY porte encore la valeur de gabarit (publique) — "
            "n'importe quelle page peut déclencher nos conversions.")

    if _est_gabarit(DATABASE_URL):
        fautes.append(
            "DATABASE_URL est l'URL de démonstration (postgres:postgres) — "
            "base sans mot de passe propre.")

    if _est_gabarit(os.getenv("DEEPSEEK_API_KEY", "")):
        fautes.append(
            "DEEPSEEK_API_KEY absente ou gabarit — aucune traduction ne "
            "pourra aboutir.")

    # FRONTEND_URL n'est pas un secret, et c'est pour cela qu'on l'oublie :
    # l'application démarre très bien sans lui et sa valeur par défaut a l'air
    # anodine. Mais c'est l'adresse mise DANS les e-mails de vérification et
    # dans la redirection de retour de Google. Restée sur `localhost`, elle
    # envoie chaque nouvel inscrit sur sa propre machine : aucun compte ne
    # s'active, et rien ne le signale.
    _front = os.getenv("FRONTEND_URL", "").strip()
    if not _front or _front.startswith(("http://localhost",
                                        "http://127.0.0.1",
                                        "https://localhost")):
        fautes.append(
            f"FRONTEND_URL vaut {_front or '(vide, donc localhost)'} — les "
            "liens de vérification de compte et le retour de connexion Google "
            "pointeraient vers la machine de l'utilisateur : aucune "
            "inscription ne pourrait aboutir. Poser l'adresse publique du "
            "site (ex. https://precis-translator.com).")

    if os.getenv("EMAIL_ENABLED", "true").lower() == "true" and not os.getenv(
            "SMTP_PASSWORD", "").strip():
        fautes.append(
            "EMAIL_ENABLED=true sans SMTP_PASSWORD — aucune vérification de "
            "compte ne partira. Poser le mot de passe, ou EMAIL_ENABLED=false.")

    return fautes


def verifier_configuration() -> None:
    """Refuse de démarrer si un secret public traîne en production.

    Appelée par `create_app()`. En développement, les mêmes défauts sont
    seulement signalés : on ne bloque pas le travail local, on le documente."""
    fautes = defauts_de_production()
    if not fautes:
        return
    if IS_PRODUCTION:
        detail = "\n".join(f"  • {f}" for f in fautes)
        raise RuntimeError(
            "Configuration de production refusée — "
            f"{len(fautes)} réglage(s) à corriger dans backend/.env :\n"
            f"{detail}\n"
            "(Ce contrôle s'arme dès qu'une origine publique est déclarée dans "
            "ALLOWED_ORIGINS, ou que PRECIS_ENV=production.)")
    for f in fautes:
        note(logging.WARNING, f"Attention (config de developpement) : {f}")


def resolve_quality(quality: str) -> tuple[str, int]:
    """(model, max_tokens) selon le mode demandé. Le mode précis a besoin d'un
    gros budget de tokens car le raisonnement en consomme avant la réponse."""
    if quality == "precise":
        return PRECISE_MODEL, 65536
    return FAST_MODEL, 8192
