"""
Cache disque du RENDU d'APERÇU d'une traduction — TOUJOURS un PDF.

⚠ CE CACHE NE CONTIENT QUE DES PDF, et ne sert QU'À ACCÉLÉRER LA PRÉVISUALISATION.
Le viewer affiche tout en PDF (un PPTX/DOCX est converti en PDF avant affichage) :
le cache tient donc cette conversion. Pour un document PDF, ce rendu est aussi le
fichier téléchargeable — le téléchargement peut le réutiliser. Pour un PPTX/DOCX,
le cache est une IMAGE D'APERÇU, pas le document natif : le téléchargement ne doit
JAMAIS le servir (sinon on livre un PDF déguisé en .pptx que l'application Office
refuse). Cette règle est appliquée dans `download_document` (routes/documents.py),
qui ne consulte le cache que pour `ext == "pdf"`.

Le modèle « on ne conserve pas le rendu, on le reconstruit à la demande »
était honnête mais aveugle au coût : mesuré sur un document de 285 pages,
280 s le rendu complet, ~12 s la moindre page seule. Chaque changement de page
de l'aperçu relançait 12 s de calcul, et le téléchargement d'un document déjà
traduit repayait les 280 s entières. Or le worker de traduction PRODUIT déjà
ce rendu complet — on le jetait (fichier transitoire, GC 30 min).

Ce module le conserve, sous une clé qui dit la vérité :

    <translation>.render.<version du moteur>.pdf   à côté de la traduction

  (`v1.0.17` pour un PDF, `pptx-1.0.1` ou `docx-1.0.0` pour un document
  Office : voir `version_rendu`)

- **À côté de la traduction** : le magasin par empreinte gère déjà la vie et
  la purge de ce dossier — le rendu suit sa traduction, y compris à la
  suppression.
- **La version du moteur dans le NOM** : un correctif de moteur rend le fichier
  simplement introuvable, jamais resservi périmé. C'est la leçon chèrement
  apprise du cache précédent (cf. pdf_engine_v2/version.py) : la sortie ne
  dépend pas que de l'entrée, elle dépend du code qui la produit.
- **mtime(cache) >= mtime(traduction)** : une traduction complétée après coup
  (pages payées en plus) invalide le rendu sans qu'on y pense.

La reconstruction à la demande reste le REPLI : un cache absent dégrade en
lenteur, jamais en erreur.
"""
from __future__ import annotations

import asyncio
import contextlib
import glob
import logging
import os
import re
import sys
import threading

# `pdf_engine_v2` vit à la RACINE du dépôt, pas dans backend/ — même détour
# que dans app.py (l.373), reproduit ici pour que le module s'importe aussi
# seul (tests, scripts).
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
from engines.pdf import polices
from engines.pdf.version import ENGINE_VERSION

from app.services import memoire
from app.services.file_libreoffice import ConversionAbandonnee, FileConversions

# Priorité des conversions LibreOffice lancées en fond (aucun écran n'attend).
A_L_AVANCE = FileConversions.A_L_AVANCE

logger = logging.getLogger(__name__)


def version_rendu(ext: str) -> str:
    """Version du moteur qui PRODUIT le rendu d'un document de ce format (M3).

    Un PDF est rendu par le moteur PDF : son nom reste `v<version>`, celui de
    toujours, pour qu'aucun rendu PDF déjà en cache ne soit perdu. Un PPTX ou un
    DOCX est réinjecté par SON moteur puis converti par LibreOffice : le moteur
    PDF n'y touche pas, sa mise à jour ne doit pas effacer ces rendus, et une
    mise à jour du moteur PPTX doit, elle, les rendre introuvables.
    """
    if ext == "pdf":
        return ENGINE_VERSION
    import importlib
    if not re.fullmatch(r"[a-z]+", ext or ""):
        raise ValueError(f"Format de rendu inconnu : {ext!r}")
    try:
        module = importlib.import_module(f"engines.{ext}.version")
    except ImportError as e:
        raise ValueError(f"Format de rendu inconnu : {ext!r}") from e
    return f"{ext}-{module.__version__}"


def versions_rendu() -> dict[str, str]:
    """Version de rendu courante de chaque format ayant un moteur versionné.

    Un dossier de moteur au nom hors norme ou à la version illisible est
    ignoré : il ne doit pas priver tout le ménage du démarrage. Ses rendus
    éventuels, sans version reconnue, partent au balayage."""
    import engines
    racine = os.path.dirname(engines.__file__)
    versions = {}
    for f in sorted(os.listdir(racine)):
        if not os.path.isfile(os.path.join(racine, f, "version.py")):
            continue
        try:
            versions[f] = version_rendu(f)
        except Exception as e:
            logger.warning("Version de rendu illisible pour %s : %s", f, e)
    return versions


def cache_path_for(translation_path: str, ext: str) -> str:
    return f"{translation_path}.render.{version_rendu(ext)}.pdf"


def cache_valid(translation_path: str, ext: str) -> str | None:
    """Chemin du rendu en cache s'il est utilisable, sinon None."""
    cp = cache_path_for(translation_path, ext)
    try:
        if (os.path.isfile(cp)
                and os.path.getmtime(cp) >= os.path.getmtime(translation_path)):
            return cp
    except OSError:
        pass
    return None


def mtime_de(chemin: str) -> float | None:
    try:
        return os.path.getmtime(chemin)
    except OSError:
        return None


def marque_polices() -> int:
    """À relever AVANT le rendu, puis passer à `store_render`."""
    return polices.degradations()


def store_render(data: bytes, translation_path: str, marque: int,
                 mtime_source: float | None = None, *, ext: str) -> None:
    """Écrit le rendu ATOMIQUEMENT — un lecteur ne voit jamais un demi-PDF.

    `mtime_source` : mtime de la traduction relevé AVANT le rendu. Si un job
    l'a complétée pendant le rendu, il y manque des pages, et il serait
    pourtant plus récent qu'elle donc tenu pour valide : on ne le conserve pas.

    Un rendu fait réseau coupé (police « proche » faute d'identique) n'est pas
    conservé : la clé ne porte que la version du moteur, il serait servi à vie. Le
    suivant retentera le téléchargement."""
    if mtime_source is not None and mtime_de(translation_path) != mtime_source:
        logger.info("Rendu non mis en cache (traduction modifiée pendant le "
                    "rendu) : %s", translation_path)
        return
    if polices.degradations() != marque:
        logger.info("Rendu non mis en cache (polices dégradées) : %s",
                    translation_path)
        return
    cp = cache_path_for(translation_path, ext)
    tmp = cp + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, cp)
    except OSError as e:
        # Le cache est un confort : son échec se journalise, il n'interrompt
        # jamais la requête qui a déjà son résultat en main.
        logger.warning("Cache de rendu non écrit (%s) : %s", cp, e)
        try:
            os.remove(tmp)
        except OSError:
            pass


# ── Un seul constructeur à la fois par document ──────────────────────────────
#
# Deux requêtes d'aperçu simultanées sur le même document construisaient le même
# rendu en parallèle : deux réinjections, deux conversions LibreOffice, pour un
# seul résultat. Le verrou sérialise ; le second entrant retrouve le cache déjà
# écrit et ne construit rien. C'est aussi ce qui empêche deux moteurs PPTX de
# travailler en même temps sur le même original.
#
# La clé est le chemin de la TRADUCTION : deux langues du même document ont des
# chemins différents et ne s'attendent pas.

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def build_lock(translation_path: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(translation_path)
        if lock is None:
            lock = threading.Lock()
            _locks[translation_path] = lock
        return lock


_verrous_async: dict[str, list] = {}    # chemin -> [asyncio.Lock, utilisateurs]


@contextlib.asynccontextmanager
async def build_lock_async(translation_path: str):
    """`build_lock` pris depuis une coroutine SANS occuper de thread à
    l'attendre : dix aperçus du même Word en attente ne retiennent aucun thread
    du serveur. Les coroutines d'un même document se suivent sur un verrou
    asynchrone ; celle en tête prend `build_lock` sans bloquer (essais espacés),
    ce qui l'exclut aussi des rendus synchrones (rendu de fond, téléchargement
    PDF) du même document."""
    with _locks_guard:
        entree = _verrous_async.setdefault(translation_path, [asyncio.Lock(), 0])
        entree[1] += 1
    try:
        async with entree[0]:
            verrou = build_lock(translation_path)
            pause = 0.01
            while not verrou.acquire(blocking=False):
                await asyncio.sleep(pause)
                pause = min(pause * 2, 0.2)
            try:
                yield
            finally:
                verrou.release()
    finally:
        with _locks_guard:
            entree[1] -= 1
            if entree[1] == 0:
                _verrous_async.pop(translation_path, None)


# ── Construction en arrière-plan ─────────────────────────────────────────────
#
# Pour les documents traduits AVANT ce cache (leur rendu de job a été jeté),
# la première visite paie encore la page seule (~12 s). On lance alors UNE
# construction complète en tâche de fond : quelques minutes plus tard, tout le
# document navigue et se télécharge instantanément.

_building: set[str] = set()
_building_lock = threading.Lock()


def ensure_background_build(original_path: str, translation_path: str,
                            ext: str, target_lang: str) -> None:
    """Construit le rendu complet dans un thread, une seule fois à la fois.

    Le garde-fou `_building` évite qu'une navigation rapide (une requête par
    page) empile dix constructions du même document de 285 pages.
    """
    cp = cache_path_for(translation_path, ext)
    with _building_lock:
        if cp in _building:
            return
        _building.add(cp)

    def _run():
        try:
            # Import TARDIF et par attribut : les routes de documents nous
            # importent (cycle sinon), et les tests substituent
            # `documents.render_translation_bytes` — passer par l'attribut au
            # moment de l'appel respecte leur substitution.
            from app.api import documents as _app
            # Compartiment « rendus », en travail de FOND : après tout rendu
            # qu'un écran attend, et le plus récemment demandé d'abord. La
            # place se prend AVANT le verrou du document (même ordre que les
            # routes : jamais une place attendue en tenant un verrou). Le
            # nombre de rendus de fond en attente est borné : le plus ancien
            # est écarté (`PlaceEcartee`), il se refera à la demande.
            with memoire.rendus.place(fond=True):
                # Le rendu a pu être construit pendant l'attente de la place :
                # inutile alors d'attendre le verrou du document.
                if cache_valid(translation_path, ext):
                    return
                with build_lock(translation_path):
                    if cache_valid(translation_path, ext):
                        return          # une requête l'a construit entre-temps
                    marque, avant = marque_polices(), mtime_de(translation_path)
                    data = _app.render_translation_bytes(
                        original_path, translation_path, ext, target_lang)
                    if ext != "pdf":
                        # Priorité À L'AVANCE : aucun écran n'attend ce rendu,
                        # il ne doit pas passer devant un aperçu urgent.
                        data = _app.convert_to_pdf_bytes(
                            data, ext, priorite=A_L_AVANCE)
                    store_render(data, translation_path, marque, avant, ext=ext)
            logger.info("Rendu complet mis en cache (PDF) : %s", cp)
        except memoire.PlaceEcartee:
            logger.info("Rendu de fond abandonné (trop en attente) : %s", cp)
        except ConversionAbandonnee as e:
            logger.info("Rendu de fond abandonné (%s) : %s", e, cp)
        except Exception as e:
            logger.warning("Construction du rendu en cache échouée (%s) : %s",
                           cp, e)
        finally:
            with _building_lock:
                _building.discard(cp)

    threading.Thread(target=_run, daemon=True,
                     name=f"render-cache-{os.path.basename(cp)}").start()


def invalider(translation_path: str) -> None:
    """Le rendu en cache date d'avant un changement de la traduction : elle
    devient plus récente que lui (`cache_valid`), et un rendu en cours
    d'écriture est écarté (`store_render` compare la date relevée avant)."""
    import time
    t = time.time()
    # Tous les rendus présents, quel que soit le moteur qui les a produits :
    # l'invalidation ne dépend pas du format.
    for cp in glob.glob(glob.escape(translation_path) + ".render.*.pdf"):
        try:
            t = max(t, os.path.getmtime(cp) + 1)
        except OSError:
            pass
    os.utime(translation_path, (t, t))


# ── Lecture / remplacement d'une traduction ─────────────────────────────────
#
# Un rendu relit le JSON au début et peut le réécrire à la fin (page « à
# améliorer ») : un remplacement fait entre les deux serait écrasé. Les rendus
# se partagent la traduction ; un remplacement attend qu'ils finissent et les
# retient le temps de l'écriture (quelques millisecondes).

class _LectureEcriture:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._lecteurs = 0
        self._ecrivain = False
        # Un écrivain qui attend passe avant les nouveaux lecteurs : sinon des
        # rendus qui se chevauchent le retiendraient indéfiniment.
        self._ecrivains_en_attente = 0

    def lire(self):
        return _Prise(self, False)

    def ecrire(self):
        return _Prise(self, True)


class _Prise:
    def __init__(self, verrou: _LectureEcriture, exclusive: bool) -> None:
        self.v, self.exclusive = verrou, exclusive

    def __enter__(self):
        v = self.v
        with v._cond:
            if self.exclusive:
                v._ecrivains_en_attente += 1
                try:
                    v._cond.wait_for(lambda: not v._ecrivain and not v._lecteurs)
                finally:
                    v._ecrivains_en_attente -= 1
                v._ecrivain = True
            else:
                v._cond.wait_for(lambda: not v._ecrivain and not v._ecrivains_en_attente)
                v._lecteurs += 1
        return self

    def __exit__(self, *_):
        v = self.v
        with v._cond:
            if self.exclusive:
                v._ecrivain = False
            else:
                v._lecteurs -= 1
            v._cond.notify_all()


_traductions: dict[str, _LectureEcriture] = {}


def verrou_traduction(translation_path: str) -> _LectureEcriture:
    with _locks_guard:
        return _traductions.setdefault(os.path.abspath(translation_path), _LectureEcriture())
