"""
Aperçu d'ESSAI — ce qu'un plan gratuit a le droit de recevoir.

POURQUOI CE MODULE EXISTE
-------------------------
Le verrou d'essai n'a longtemps vécu que dans le navigateur : le serveur
envoyait le PDF traduit EN CLAIR et le client le repeignait
(`filter: brightness(15%)`). Mesuré : un compte `free` appelant /partial
recevait « 200, 454 882 octets, application/pdf — 1 page, 782 mots
EXTRACTIBLES, 31 dessins ». Autrement dit, pas « il peut copier le texte » :
il repartait avec LE FICHIER, identique à celui d'un client payant, en trois
clics dans l'onglet Réseau. Repeindre une image ne protège rien quand
l'original est déjà dans la mémoire de l'onglet.

CE QUE ÇA PROTÈGE, ET CE QUE ÇA NE PROTÈGE PAS
----------------------------------------------
Le pixel est copiable par nature : une capture d'écran restera toujours
possible, aucune technologie web n'y peut rien. On ne protège donc PAS le fait
de REGARDER — on protège le fait de REPARTIR AVEC UN DOCUMENT EXPLOITABLE :
texte sélectionnable, mise en page réutilisable, fichier propre.

Après rastérisation, le document n'est plus que des pixels : aucun mot du texte
traduit n'est extractible (mesuré : 782 -> 0). AUCUNE couche texte ne subsiste,
pas même le filigrane : il est FONDU dans les pixels du contenu, donc
on ne le retire pas en supprimant des objets texte. Plus de polices, plus de
vecteurs. Pour en tirer un document, il faudrait l'OCR —
c'est-à-dire refaire soi-même, en moins bien, le travail qu'on vend. Le vol
devient plus cher que l'abonnement : c'est le seul niveau de protection honnête
pour du contenu affiché dans un navigateur.

Le projecteur au survol continue de fonctionner : il a besoin de pixels nets en
local, et il en a. C'est ce qui a fait écarter l'assombrissement côté serveur,
qui l'aurait tué.
"""
from __future__ import annotations

import functools
import hashlib
import html
import io
import math
import logging
import os
import threading
import time

import fitz
import PIL
from PIL import Image, ImageChops

from app.config import (BACKEND_DIR, BRAND_NAME, FILIGRANE_CACHE_DIR,
                        FILIGRANE_CACHE_MAX_BYTES, PUBLIC_SITE)
from app.services.cache_images import _ecrire_atomique

logger = logging.getLogger(__name__)

# CACHE DES PAGES FILIGRANÉES (étude lot 4, G5). Le client recharge l'aperçu
# après chaque page traduite : sans cache, les 75 pages d'un deck étaient
# refondues à chaque fois (21 s par appel, mesuré), pour une seule page neuve.
# Une entrée = un PDF d'UNE page qui ne contient que l'image filigranée : le
# cache ne garde jamais de texte.
# La clé = l'empreinte des PIXELS rendus (`cle_pixels`), pas du PDF : exacte par
# construction (calques, groupes de transparence, ressources partagées entre
# pages), et le rendu, qu'il faut faire de toute façon, sert à la fabrication.
# Elle comprend le COMPTE : sans lui, une réponse rapide apprendrait à un compte
# qu'un autre a prévisualisé le même document.
DOSSIER = FILIGRANE_CACHE_DIR
# Les suites de tests le coupent (tests/racine.py) ; test_cache_filigrane
# l'active dans un dossier temporaire.
ACTIF = os.getenv("PRECIS_CACHE_FILIGRANE", "1") != "0"
# À changer quand `_fondre`, `_fabriquer` ou `_calque` changent de rendu :
# les anciennes entrées ne sont plus lues. Les constantes du décor, elles,
# entrent d'office dans la clé (`_signature`).
VERSION = "2"
PURGE_TOUS_S = 600
_derniere_purge = 0.0
_purge = threading.Lock()
# Disque presque plein : un avertissement par période, pas un par page.
_dernier_refus = 0.0

# Résolution de l'aperçu d'essai. Assez pour juger la mise en page et lire au
# projecteur ; pas de quoi produire une réimpression propre. Ce n'est pas un
# réglage de qualité, c'est le curseur du teaser.
TRIAL_DPI = 110

# Filigrane = le DÉCOR de l'application, figé : les quatre bandes de mots
# multilingues qui défilent derrière les sections (`hero/LanguageMarquee`),
# ici immobiles et répétées sur toute la page. Garder ces listes alignées sur
# `BANDES` du composant. La marque et le site sont glissés dans chaque bande : le décor
# rend toute fuite IDENTIFIABLE, et cuit dans les pixels (voir plus bas) il
# n'est plus une couche de texte qu'on détache.
_BANDES: tuple[tuple[str, ...], ...] = (
    ("Translation", "Traduction", "Traducción", "Übersetzung", "Traduzione",
     "Overzetting", "翻訳", "번역", "翻译", "ترجمة", "Перевод"),
    ("Documents", "Actes", "Certificats", "Contrats", "Diplômes",
     "書類", "문서", "文档", "عقود", "Справки"),
    ("Precision", "Précision", "Precisión", "Präzision", "Precisione",
     "Precisie", "精度", "정밀도", "精确", "دقة", "Точность"),
    ("AI & Human", "IA & Humain", "IA y Humano", "KI & Mensch", "IA & Umano",
     "AI & Mens", "AI & 人間", "AI & 인간", "AI & 人类", "ذكاء بشري واصطناعي"),
)
_MARK_ENSEIGNE = f"{BRAND_NAME} · {PUBLIC_SITE}"
# Serif italique, au plus près de la police d'affichage du site (Cormorant
# Garamond, non embarquée). CJK, arabe et cyrillique passent par le repli de
# polices de MuPDF (`insert_htmlbox`), qui met aussi l'arabe en forme.
_MARK_FONT = BACKEND_DIR / "fonts" / "ptserif-Italic.ttf"
# Géométrie = celle du décor du site (`index.css`, `.hero-lang-lines` et
# `.lang-line`), évaluée comme si la page était le viewport (1 pt = 1 px CSS) :
# QUATRE bandes centrées, `rotate(-10deg) scale(1.15)`, corps
# `clamp(1.8rem, 4vw, 3.6rem)`, écart `clamp(24px, 4vw, 48px)`. Une page couverte
# de bandes serrées noyait le document ; le site, lui, n'en pose que quatre.
_MARK_ANGLE = 10          # inclinaison, en degrés (sens anti-horaire, comme -10deg)
_MARK_ECHELLE = 1.15
_MARK_INTERLIGNE = 1.2    # `line-height: normal` de la police d'affichage
_MARK_COLOR = "#0d1b3e"   # rgba(13, 27, 62) du décor
# Plus léger qu'avant (0.16) : le décor passe désormais SOUS le contenu
# (fusion « produit », voir `_fondre`), il n'a plus à traverser le texte.
_MARK_OPACITY = 0.08


def _clamp(bas: float, val: float, haut: float) -> float:
    return max(bas, min(val, haut))


def rasterize_for_trial(pdf_bytes: bytes, pages=None,
                        dpi: int = TRIAL_DPI, portee: str | None = None) -> bytes:
    """Rend en IMAGES filigranées les pages TRADUITES de `pdf_bytes`.

    `pages` : numéros 1-basés des pages effectivement traduites. None = toutes.

    On ne rastérise QUE ce qu'on a produit. Les autres pages du PDF partiel sont
    des copies conformes de l'original, que l'utilisateur possède déjà : les
    protéger n'a aucun sens, et coûte cher. Mesuré sur un document de 84 pages :
    5 544 ms et 9,6 Mo à tout rastériser, contre ~190 ms pour la seule page
    traduite — or le client recharge le partiel APRÈS CHAQUE PAGE. Un compte
    `free` n'a droit qu'à 1 page traduite : le cas courant est donc une page.

    Les pages gardent leurs dimensions d'origine : le viewer, la pagination et
    le zoom du client n'ont rien à savoir de tout ceci.

    En cas d'échec, on RELÈVE : renvoyer le PDF clair « pour ne pas casser
    l'aperçu » transformerait un bug en fuite silencieuse. L'appelant décide.

    Chaque page filigranée est gardée sur disque (voir `DOSSIER`), cloisonnée
    par `portee` (le compte) : un appel suivant du même compte la reprend
    telle quelle au lieu de la refondre. Sans `portee`, aucun cache : un appel
    qui l'oublie perd du temps, il ne partage jamais une page entre comptes.
    """
    src = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        cibles = None if pages is None else {int(p) for p in pages}
        visees = [i for i in range(len(src)) if cibles is None or (i + 1) in cibles]
        ecrit = False
        for i in visees:
            rect = src[i].rect
            pix = src[i].get_pixmap(dpi=dpi, alpha=False)
            cle = cle_pixels(pix, rect, dpi, portee) if ACTIF and portee else None
            fragment = _lire(cle, rect) if cle else None
            if fragment is None:
                fragment = _fabriquer(pix, rect)
                if cle:
                    ecrit |= _garder(cle, fragment)
            del pix
            # La page d'origine part ENTIÈRE (texte, polices, vecteurs ; ce qui
            # n'est plus référencé disparaît à l'écriture, garbage=3) : seule
            # son image filigranée prend sa place.
            with fitz.open(stream=fragment, filetype="pdf") as frag:
                src.delete_page(i)
                src.insert_pdf(frag, start_at=i)
        if visees:
            _purger(src)
        # Dernier verrou, cache ou pas : une page visée qui garderait une
        # police ou du texte ne part pas, ni un habillage du document.
        for i in visees:
            if src[i].get_fonts() or src[i].get_text().strip():
                raise RuntimeError(f"Aperçu d'essai : texte resté en page {i + 1}")
        if visees and _habille(src):
            raise RuntimeError("Aperçu d'essai : signets, champs ou métadonnées restés")
        sortie = src.tobytes(garbage=3, deflate=True)
    finally:
        src.close()
    if ecrit:
        _borner_parfois()
    return sortie


def _purger(doc: fitz.Document) -> None:
    """Retire ce qui vit hors des pages : signets, métadonnées Info et XMP,
    formulaire. Un PDF venu d'un DOCX traduit porte les titres TRADUITS en
    signets ; les valeurs de champs et le titre peuvent l'être aussi. Les
    pages non visées gardent leurs annotations, mais le formulaire du
    document disparaît : les valeurs de la page remplacée ne sont plus
    référencées et partent à l'écriture (garbage=3)."""
    doc.set_toc([])
    doc.set_metadata({})
    doc.del_xml_metadata()
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm", "null")


def _habille(doc: fitz.Document) -> bool:
    infos = any(v for k, v in doc.metadata.items() if k not in ("format", "encryption"))
    return bool(doc.get_toc() or infos or doc.get_xml_metadata().strip() or doc.is_form_pdf)


def _fabriquer(pix: fitz.Pixmap, rect: fitz.Rect) -> bytes:
    """Le rendu `pix` en image filigranée, seul dans un PDF d'une page `rect`.

    Les dimensions sont celles de la page affichée (rotation comprise) : le
    viewer, la pagination et le zoom du client n'ont rien à savoir de tout ceci.
    """
    # CUISSON DU FILIGRANE, en ARRIÈRE-PLAN : fusionné dans les pixels du
    # contenu (voir `_fondre`), il n'est jamais une couche détachable.
    png = _fondre(pix, rect)
    doc = fitz.open()
    try:
        neuve = doc.new_page(width=rect.width, height=rect.height)
        neuve.insert_image(neuve.rect, stream=png)
        return doc.tobytes(garbage=3, deflate=True)
    finally:
        doc.close()


@functools.lru_cache(maxsize=1)
def _signature() -> str:
    """Tout ce qui, hors de la page, change son image filigranée."""
    try:
        with open(_MARK_FONT, "rb") as f:
            police = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        police = "absente"
    elements = (VERSION, TRIAL_DPI, _BANDES, _MARK_ENSEIGNE, police, _MARK_ANGLE,
                _MARK_ECHELLE, _MARK_INTERLIGNE, _MARK_COLOR, _MARK_OPACITY,
                fitz.VersionBind, PIL.__version__)
    return hashlib.sha256(repr(elements).encode("utf-8")).hexdigest()


def cle_pixels(pix: fitz.Pixmap, rect: fitz.Rect, dpi: int, portee: str) -> str:
    """Empreinte d'une page rendue : ses pixels, son format exact, la
    résolution, le décor et le compte. Même clé ⇒ même image filigranée, pour
    le même compte (l'inverse n'est pas promis : on refait parfois pour rien)."""
    h = hashlib.sha256()
    h.update(repr((pix.width, pix.height, pix.n, tuple(rect), int(dpi),
                   portee, _signature())).encode("utf-8"))
    h.update(pix.samples_mv)
    return h.hexdigest()


def cle_page(page: fitz.Page, dpi: int = TRIAL_DPI, portee: str | None = None) -> str:
    """`cle_pixels` d'une page, rendue ici (outil des tests)."""
    return cle_pixels(page.get_pixmap(dpi=dpi, alpha=False), page.rect, dpi, portee)


def _chemin(cle: str) -> str:
    return os.path.join(DOSSIER, cle + ".pdf")


def _lire(cle: str, rect: fitz.Rect) -> bytes | None:
    """L'entrée `cle` si elle est saine, sinon None (et elle est effacée).

    Saine = un PDF d'une page, aux dimensions attendues, SANS police ni texte.
    Une entrée qui contiendrait du texte n'est jamais servie : on refait la
    page plutôt que de risquer une fuite.
    """
    chemin = _chemin(cle)
    try:
        with open(chemin, "rb") as f:
            contenu = f.read()
    except OSError:
        return None
    try:
        with fitz.open(stream=contenu, filetype="pdf") as d:
            p = d[0] if len(d) == 1 else None
            if (p is not None and abs(p.rect.width - rect.width) < 0.5
                    and abs(p.rect.height - rect.height) < 0.5
                    and not p.get_fonts() and not p.get_text().strip()):
                try:
                    os.utime(chemin)          # servie : reste en tête du cache
                except OSError:
                    pass
                return contenu
    except Exception:  # noqa: BLE001  -- illisible = absente
        pass
    logger.warning("Cache du filigrane : entrée abîmée %s, refaite.", cle[:12])
    try:
        os.remove(chemin)
    except OSError:
        pass
    return None


def _garder(cle: str, fragment: bytes) -> bool:
    """Écrit l'entrée ; un échec ne fait jamais échouer l'aperçu.

    Rien n'est écrit sous la réserve de disque (`DISQUE_LIBRE_MIN_MO`) : le
    cache ne doit pas faire refuser les nouveaux envois."""
    global _dernier_refus
    from app.services.stockage import disque_insuffisant
    if (libre := disque_insuffisant(magasin=os.path.dirname(DOSSIER) or ".")) is not None:
        if time.time() - _dernier_refus >= PURGE_TOUS_S:
            _dernier_refus = time.time()
            logger.warning("Cache du filigrane : %s Mo libres, rien n'est gardé.", libre)
        return False
    try:
        os.makedirs(DOSSIER, exist_ok=True)
        _ecrire_atomique(_chemin(cle), fragment)
        return True
    except OSError as e:
        logger.warning("Cache du filigrane : écriture impossible (%s).", e)
        return False


def borner(max_octets: int | None = None, dossier: str | None = None) -> int:
    """Efface les pages les moins récemment servies au-delà du plafond.

    Renvoie le nombre d'entrées effacées. Plafond None = aucune limite.
    """
    from app.services.stockage import limiter_apercus
    plafond = FILIGRANE_CACHE_MAX_BYTES if max_octets is None else max_octets
    if plafond is None:
        return 0
    return limiter_apercus(plafond, dossier or DOSSIER)


def _borner_parfois() -> None:
    """La borne, au plus une fois par `PURGE_TOUS_S` et par un seul fil.

    Entre deux passages, le cache peut dépasser son plafond de ce qu'on y
    écrit en 10 minutes ; la purge le ramène dessous."""
    global _derniere_purge
    if time.time() - _derniere_purge < PURGE_TOUS_S or not _purge.acquire(blocking=False):
        return
    try:
        _derniere_purge = time.time()
        if n := borner():
            logger.info("Cache du filigrane : %s page(s) effacée(s) (plafond).", n)
    except OSError as e:
        logger.warning("Cache du filigrane : purge impossible (%s).", e)
    finally:
        _purge.release()


def _fondre(pix: fitz.Pixmap, rect: fitz.Rect) -> bytes:
    """Fond le décor SOUS le contenu de la page rendue `pix` ; renvoie un PNG.

    Fusion « produit » (multiply) : chaque pixel est multiplié par la teinte du
    décor. Sur le blanc du papier, le décor apparaît ; sur une encre plus
    sombre que lui (texte, traits, photos), il ne change presque rien. Le
    filigrane passe donc DERRIÈRE tout le contenu, au lieu d'un voile posé
    par-dessus qui grisait le texte.

    Un échec RELÈVE, comme le reste de `rasterize_for_trial` : l'avaler
    servirait un aperçu d'essai sans filigrane, donc exploitable tel quel.
    `_calque` ne met pas les échecs en cache : l'appel suivant réessaie.
    """
    fond = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    deco = Image.open(io.BytesIO(_calque(round(rect.width), round(rect.height))))
    deco = deco.convert("RGBA").resize(fond.size, Image.LANCZOS)
    # Teinte = le décor posé sur du blanc (son alpha porte déjà l'opacité).
    teinte = Image.new("RGB", fond.size, (255, 255, 255))
    teinte.paste(deco, mask=deco.getchannel("A"))
    sortie = io.BytesIO()
    ImageChops.multiply(fond, teinte).save(sortie, format="PNG", optimize=True)
    return sortie.getvalue()


def prechauffer() -> None:
    """Construit d'avance le décor des formats courants (A4, Letter).

    Le premier calque d'un processus coûte ~5 s (chargement des polices de
    repli CJK/arabe) : sans ça, c'est le premier aperçu d'essai après chaque
    déploiement qui les paierait.
    """
    for largeur, hauteur in ((595, 842), (612, 792)):
        try:
            _calque(largeur, hauteur)
        except Exception as e:
            # Pas bloquant ici (le premier aperçu le reconstruira), mais un
            # calque qui ne se construit pas doit se voir dans le journal.
            logger.warning("Préchauffage du filigrane %sx%s impossible : %s",
                           largeur, hauteur, e)


@functools.lru_cache(maxsize=16)
def _calque(largeur: int, hauteur: int) -> bytes:
    """Le décor pour UN format de page, en PNG transparent, construit une fois.

    MESURÉ (A4) : composé en PDF, le calque embarque les polices de repli
    entières — 35 Mo, et ~0,5 s à re-rastériser à CHAQUE page. Figé en image à
    la résolution d'essai : 125 Ko, ~50 ms. Il finit de toute façon cuit dans
    les pixels de la page. Mis en cache en OCTETS : un Document fitz partagé
    entre threads n'est pas sûr.
    """
    corps_css = _clamp(28.8, 0.04 * largeur, 57.6)
    corps = corps_css * _MARK_ECHELLE
    ecart = _clamp(24, 0.04 * largeur, 48) * _MARK_ECHELLE
    # Gouttière de 30 px entre un mot et sa puce, en espaces typographiques
    # (insert_htmlbox n'a pas de `gap`) : cadratin ou demi-cadratin au plus près.
    blanc = " " if 30 / corps_css > 0.75 else " "
    sep = f"{blanc}•{blanc}"

    # Les bandes sont composées À PLAT sur une planche carrée qui couvre la page
    # quelle que soit l'inclinaison, puis la planche est posée tournée, centrée.
    cote = math.hypot(largeur, hauteur) + 2 * corps
    planche = fitz.open()
    feuille = planche.new_page(width=cote, height=cote)
    archive = fitz.Archive()
    archive.add(fitz.Font(fontfile=str(_MARK_FONT)).buffer, "deco.ttf")
    css = ("@font-face {font-family: deco; src: url(deco.ttf);}"
           f"p {{font-family: deco, serif; font-style: italic; margin: 0;"
           f" font-size: {corps:.2f}px; color: {_MARK_COLOR};"
           " white-space: nowrap;}")
    pas = corps * _MARK_INTERLIGNE
    n = len(_BANDES)
    y = (cote - (n * pas + (n - 1) * ecart)) / 2
    for i, bande in enumerate(_BANDES):
        mots = bande[:3] + (_MARK_ENSEIGNE,) + bande[3:]
        ligne = html.escape(sep.join(mots * 3))
        # Décalage propre à chaque bande : figer le défilement, c'est figer
        # des bandes qui ne sont pas alignées entre elles.
        dx = -float((i * 137) % 400) * corps / 30
        feuille.insert_htmlbox(fitz.Rect(dx, y, dx + 40 * cote, y + pas),
                               f"<p>{ligne}</p>", css=css, archive=archive,
                               opacity=_MARK_OPACITY)
        y += pas + ecart

    doc = fitz.open()
    page = doc.new_page(width=largeur, height=hauteur)
    a = math.radians(_MARK_ANGLE)
    emprise = cote * (math.cos(a) + math.sin(a))
    cx, cy = largeur / 2, hauteur / 2
    page.show_pdf_page(fitz.Rect(cx - emprise / 2, cy - emprise / 2,
                                 cx + emprise / 2, cy + emprise / 2),
                       planche, 0, rotate=_MARK_ANGLE)
    try:
        return page.get_pixmap(dpi=TRIAL_DPI, alpha=True).tobytes("png")
    finally:
        doc.close()
        planche.close()
