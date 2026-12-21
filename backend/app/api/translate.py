"""Routes de traduction : depot, suivi SSE, partiel, resultat, apercu.

Ces routes ne traduisent pas elles-memes. Elles valident la demande, verifient
les droits, ouvrent un job et confient le travail a un THREAD worker
(`app.services.translation_runner`). Tout ce qui bloque -- reseau, LibreOffice,
rendu -- doit rester hors de la boucle asyncio, sinon c'est toute
l'application, flux SSE compris, qui se fige.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import os
import threading
import secrets
import time
import shutil
from typing import Literal

from fastapi import (APIRouter, Depends, File, Form, Header, HTTPException,
                     Query, Request, UploadFile)
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.documents import _may_read_clear
from app.config import ALLOWED_EXTENSIONS, MAX_FILE_SIZE, logger, resolve_quality
from app.core.database import get_db
from app.core.files import (get_file_hash, taille_source, pages_token, parse_page_range,
                            sanitize_filename)
from app.core.security import require_auth, verify_access_token
from app.models import (Document, User, get_plan_page_limit,
                        get_plan_priority, get_plan_storage,
                        get_plan_monthly_pages, is_paid_plan,
                        KIND_CREDITS, KIND_FREE_OFFER, KIND_PLAN)
from app.config import (LIMITE_APERCU_PDF, LIMITE_ENVOI, LIMITE_SUIVI,
                        LIMITE_TRADUCTION)
from app.rate_limit import limite, verify_api_key
from app.services.reponse_page import reponse_page_pdf
from app.services.documents import acces_archive, FORMATS_LIBRES
from app.services.documents import (build_job_paths, cap_pages_for_plan,
                                    count_pages, LectureDisque,
                                    pages_avec_texte, pages_faites,
                                    pages_selectionnees, reglages_de,
                                    translation_path_for)
from app.services import depots, memoire, stockage, usage
from app.services import anti_abus
from app.services import beta
from app.services import avis_document
from app.services.beta_meter import BetaCost, FORMATS as BETA_FORMATS, office_cost
from app.services.images_document import IMAGES_PROPOSABLES, lister as lister_images
from app.services.ocr import OCR_VERSION
from app.services.ocr_v2.detect import Tesseract
from app.services.jobs import STATUTS_ARRET, STATUTS_REPRENABLES, jobs
from app.services.office import (ConversionAbandonnee, convert_to_pdf_bytes,
                                 office_illisible, preparer_apercu_async,
                                 tour_conversion)
from app.services.scheduler import refus_admission, scheduler, scheduler_scans
from app.services.translation_runner import (run_pdf_v2_job,
                                             run_pptx_progressive_job,
                                             run_translation_job,
                                             run_xlsx_progressive_job,
                                             _poser_original, _preparer_original,
                                             _sauver_original)
from app.services.trial_preview import rasterize_for_trial

router = APIRouter(tags=["Traduction"])


# Brouillons d'original écrits pendant une demande de traduction : effacés à la
# fin de la demande quoi qu'il arrive (refus, erreur). Un brouillon déjà renommé
# en original n'existe plus et n'est pas touché.
_BROUILLONS: contextvars.ContextVar[list] = contextvars.ContextVar("brouillons")


def _efface_brouillons(f):
    @functools.wraps(f)
    async def enveloppe(*args, **kwargs):
        jeton = _BROUILLONS.set([])
        try:
            return await f(*args, **kwargs)
        finally:
            for chemin in _BROUILLONS.get():
                try:
                    os.remove(chemin)
                except OSError:
                    pass
            _BROUILLONS.reset(jeton)
    return enveloppe


async def _sur_le_depot(source: "bytes | str", fn, *args):
    """Lance `fn` hors de la boucle. Pour un PDF lu depuis son dépôt (`source`
    est un chemin), avant tout débit : un dépôt purgé entre-temps répond 410
    (le navigateur renvoie alors le fichier), toute autre erreur de lecture ou
    d'écriture du disque 503 — jamais une page facturée au hasard. Par octets,
    les erreurs passent telles quelles."""
    try:
        return await run_in_threadpool(fn, *args)
    except FileNotFoundError:
        if not isinstance(source, str):
            raise
        raise HTTPException(status_code=410, detail="Fichier déposé introuvable ou expiré.")
    except OSError as e:
        if not isinstance(source, str) and not isinstance(e, LectureDisque):
            raise
        logger.warning("Lecture du dépôt impossible : %s", e)
        raise HTTPException(status_code=503,
                            detail="Lecture du fichier momentanément impossible. Réessayez.")


# ── Endpoints ─────────────────────────────────────────────────────────────────

def _selection_normale(pages, nb_pages: int):
    """Sélection comparable : None pour « tout le document »."""
    if not pages or set(pages) == set(range(1, nb_pages + 1)):
        return None
    return set(pages)


class OriginalSurDisque:
    """Renvoi vers l'original d'un job, déjà écrit sur disque.

    La file d'attente garde les arguments du job tant qu'il attend : y mettre
    les octets du fichier retenait jusqu'à 100 Mo par travail en attente. Elle
    ne garde plus que ce renvoi ; les octets sont relus au démarrage du job
    (`_relire_original`)."""
    __slots__ = ("chemin",)

    def __init__(self, chemin: str) -> None:
        self.chemin = chemin

    def lire(self) -> bytes:
        with open(self.chemin, "rb") as f:
            return f.read()

    def __repr__(self) -> str:
        return f"OriginalSurDisque({self.chemin!r})"


def _relire_original(cible):
    """Enveloppe la cible d'un job : au démarrage, remplace l'argument 1
    (`OriginalSurDisque`) par les octets lus sur le disque, puis lance la vraie
    cible.

    Si la relecture échoue, l'exception remonte : le worker de l'ordonnanceur
    la journalise et ferme le job en erreur (`jobs.error`), ce qui rembourse
    exactement comme l'échec d'un runner. Rien n'est avalé."""
    @functools.wraps(cible)
    def lancee(*args):
        original = args[1]
        if isinstance(original, OriginalSurDisque):
            try:
                octets = original.lire()
            except OSError as e:
                logger.error("Job %s : original illisible (%s) : %s",
                             args[0], original.chemin, e)
                raise
            args = (args[0], octets, *args[2:])
        return cible(*args)
    return lancee


@router.options("/api/translate")
async def translate_options():
    return JSONResponse(content={}, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-API-Key",
    })

@router.options("/api/translate/analyse")
async def analyse_options():
    return JSONResponse(content={}, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-API-Key",
    })

@router.options("/api/preview/pdf")
async def preview_pdf_options():
    return JSONResponse(content={}, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-API-Key",
    })

@router.options("/api/upload")
async def upload_options():
    return JSONResponse(content={}, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-API-Key",
    })


_OFFICE_ILLISIBLE = ("Fichier incomplet ou corrompu : il n'a pas pu être ouvert. "
                     "Renvoyez le fichier d'origine depuis votre ordinateur.")

# Taille du tampon d'écriture du dépôt : chaque tampon plein part sur le disque.
_TAMPON_DEPOT = 1024 * 1024

# Garde une référence aux conversions lancées au dépôt (sinon le ramasse-miettes
# peut les couper en route).
_conversions_depot: set = set()
# Dernière conversion préparée à l'avance, par compte (voir `upload_endpoint`).
_conversions_par_compte: dict = {}


@router.post("/api/upload")
@limite(LIMITE_ENVOI)
async def upload_endpoint(
    request: Request,
    nom: str = "",
    x_api_key: str = Header(None),
    current_user: "User" = Depends(require_auth),
):
    """Dépôt unique du fichier, dès qu'il est choisi (corps brut, nom en
    paramètre). L'analyse, l'aperçu et la traduction le relisent ensuite par
    `upload_id` au lieu de le renvoyer.

    La taille est refusée sur l'annonce du navigateur, AVANT de recevoir le
    fichier, puis contrôlée pendant la réception (annonce absente ou fausse)."""
    verify_api_key(x_api_key)
    ext = nom.rsplit(".", 1)[-1].lower() if "." in nom else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Type non supporté : .{ext}")
    await stockage.refuser_si_disque_plein()
    trop_gros = "Fichier trop volumineux (max 100 Mo)."
    try:
        annonce = int(request.headers.get("content-length") or 0)
    except ValueError:
        annonce = 0
    if annonce > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail=trop_gros)

    # Réception en morceaux : l'envoi est coupé dès que la limite est dépassée,
    # même si l'annonce de taille manquait ou mentait. Le contenu est écrit sur
    # le disque au fil de l'eau (par tampons d'environ 1 Mo, hors de la boucle) :
    # un fichier de 100 Mo ne se retrouve jamais en mémoire, ni en double.
    await run_in_threadpool(os.makedirs, depots.DOSSIER, exist_ok=True)
    recu_tmp = os.path.join(depots.DOSSIER, f"_recu_{secrets.token_hex(8)}")
    recu = 0
    sortie = None
    try:
        sortie = await run_in_threadpool(open, recu_tmp, "wb")
        tampon = bytearray()
        async for morceau in request.stream():
            recu += len(morceau)
            if recu > MAX_FILE_SIZE:
                raise HTTPException(status_code=413, detail=trop_gros)
            tampon += morceau
            if len(tampon) >= _TAMPON_DEPOT:
                await run_in_threadpool(sortie.write, bytes(tampon))
                tampon.clear()
        if tampon:
            await run_in_threadpool(sortie.write, bytes(tampon))
        del tampon
        # Fermé ici, de façon synchrone : rien à vider de plus que le reste du
        # tampon du fichier, et la fermeture doit aboutir même si la requête
        # est annulée en route.
        sortie.close()
        sortie = None
        if not recu:
            raise HTTPException(status_code=400, detail="Fichier vide.")
        if await run_in_threadpool(office_illisible, recu_tmp, ext):
            raise HTTPException(status_code=400, detail=_OFFICE_ILLISIBLE)

        def deplacer(chemin: str) -> int:
            os.replace(recu_tmp, chemin)
            return recu

        depot_id = await run_in_threadpool(depots.creer, current_user.id, nom, deplacer)
    except BaseException:
        # Envoi coupé, trop gros, illisible ou annulé : rien ne reste sur le disque.
        if sortie is not None:
            sortie.close()
        try:
            os.remove(recu_tmp)
        except OSError:
            pass
        raise

    # L'aperçu de l'original se prépare pendant que l'utilisateur choisit sa
    # langue : la demande d'aperçu retrouvera la conversion en cache (même
    # contenu, même verrou) au lieu de la lancer au clic. Le contenu est relu
    # DANS le thread depuis le dépôt : la tâche ne retient aucun octet.
    if ext != "pdf":
        chemin_depot = os.path.join(depots.DOSSIER, depot_id, "fichier")

        # Un nouvel envoi du même compte remplace le précédent : la conversion
        # encore en file de l'ancien fichier est abandonnée. Elle l'est aussi
        # si le dépôt a disparu (expiré, supprimé) avant son tour.
        remplace = threading.Event()
        ancien = _conversions_par_compte.get(current_user.id)
        _conversions_par_compte[current_user.id] = remplace
        if ancien is not None:
            ancien.set()

        def abandon() -> bool:
            return remplace.is_set() or not os.path.isfile(chemin_depot)

        async def convertir():
            try:
                await preparer_apercu_async(chemin_depot, ext, abandon)
            except ConversionAbandonnee as e:
                logger.info(f"Aperçu préparé au dépôt : ignoré ({e}).")
            except Exception as e:
                logger.warning(f"Aperçu préparé au dépôt : conversion échouée ({e}).")
            finally:
                if _conversions_par_compte.get(current_user.id) is remplace:
                    del _conversions_par_compte[current_user.id]
        tache = asyncio.create_task(convertir())
        _conversions_depot.add(tache)
        tache.add_done_callback(_conversions_depot.discard)

    return JSONResponse(content={"upload_id": depot_id, "taille": recu})


@router.options("/api/upload/document/{doc_id}")
async def upload_document_options(doc_id: str):
    return JSONResponse(content={}, headers={
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-API-Key",
    })


@router.post("/api/upload/document/{doc_id}")
@limite(LIMITE_ENVOI)
async def upload_document_endpoint(
    doc_id: str,
    request: Request,
    x_api_key: str = Header(None),
    current_user: "User" = Depends(require_auth),
    db: "AsyncSession" = Depends(get_db),
):
    """Dépôt à partir d'un document de la bibliothèque : l'original conservé
    sur le serveur devient un dépôt (`upload_id`), sans repasser par le
    navigateur. « Relancer » et « Traduire à nouveau » partent de là, comme un
    fichier choisi à l'écran."""
    verify_api_key(x_api_key)
    doc = await db.get(Document, doc_id)
    if doc is None or doc.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Document introuvable.")
    original = doc.original_path
    if not original or not await run_in_threadpool(os.path.isfile, original):
        raise HTTPException(status_code=410, detail="Original indisponible.")
    # Le lien dur ne coûte rien, mais la copie de repli et la traduction qui
    # suit, si : même garde que le dépôt d'un fichier choisi à l'écran.
    await stockage.refuser_si_disque_plein()

    taille = {"octets": 0}

    def ecrire(chemin: str) -> int:
        # Lien dur : pas de copie d'un gros fichier ; copie en repli (autre
        # volume, système de fichiers sans liens).
        try:
            os.link(original, chemin)
        except OSError:
            shutil.copyfile(original, chemin)
        taille["octets"] = os.path.getsize(chemin)
        return taille["octets"]

    try:
        depot_id = await run_in_threadpool(
            depots.creer, current_user.id, doc.original_name, ecrire, [doc.id])
    except FileNotFoundError:
        raise HTTPException(status_code=410, detail="Original indisponible.")
    return JSONResponse(content={"upload_id": depot_id, "taille": taille["octets"]})


async def _fichier_recu(file: "UploadFile | None", upload_id: str,
                        user: "User", request: "Request",
                        db, chemin_pdf: bool = False) -> tuple[str, "bytes | str"]:
    """(nom, contenu) du fichier : relu depuis le dépôt (`upload_id`) ou reçu
    avec la requête (ancien envoi direct, gardé en repli). 410 si le dépôt a
    expiré : le navigateur renvoie alors le fichier lui-même.

    Avant de lire, la requête prend sa part du budget des lectures
    (`memoire.lectures`), rendue une fois la réponse envoyée (middleware
    `rendre_lectures`). Si elle doit attendre, elle rend d'abord sa connexion à
    la base (commit : la session n'expire pas ses objets). 503 si l'attente
    dépasse LECTURES_ATTENTE_MAX_S.

    `chemin_pdf` : un PDF déposé est rendu par le CHEMIN du dépôt, sans être
    lu ; l'appelant le lit à la demande (empreinte par morceaux, `fitz`)."""
    upload_id = upload_id if isinstance(upload_id, str) else ""
    scope = getattr(request, "scope", None)
    # Sans portée de requête, la part prise ne serait jamais rendue : on refuse
    # plutôt que de lire hors budget en silence.
    if not isinstance(scope, dict):
        raise RuntimeError("_fichier_recu : requête sans portée, budget de lecture impossible.")
    if upload_id:
        connu = await run_in_threadpool(depots.taille, upload_id, user.id)
        if connu is None:
            raise HTTPException(status_code=410, detail="Fichier déposé introuvable ou expiré.")
        nom, octets = connu
    else:
        nom = getattr(file, "filename", "") or ""
        octets = getattr(file, "size", 0) or 0
    avant = db.commit if db is not None and hasattr(db, "commit") else None
    try:
        rendre = await memoire.lectures.prendre(memoire.besoin_lecture(nom, octets), avant)
    except memoire.SaturationLecture as e:
        raise HTTPException(status_code=503, detail="service_sature",
                            headers={"Retry-After": str(e.attente)})
    scope.setdefault("liberations", []).append(rendre)
    if upload_id and chemin_pdf and nom.lower().endswith(".pdf"):
        trouve = await run_in_threadpool(depots.fichier, upload_id, user.id)
        if trouve is None:
            raise HTTPException(status_code=410, detail="Fichier déposé introuvable ou expiré.")
        return trouve
    if upload_id:
        trouve = await run_in_threadpool(depots.lire, upload_id, user.id)
        if trouve is None:
            raise HTTPException(status_code=410, detail=_DEPOT_PERDU)
        return trouve
    if file is None or not hasattr(file, "read"):
        raise HTTPException(status_code=400, detail="Aucun fichier reçu.")
    await stockage.refuser_si_disque_plein()
    try:
        return file.filename or "", await file.read()
    except Exception:
        raise HTTPException(status_code=400, detail="Impossible de lire le fichier. Vérifiez qu'il n'est pas corrompu et réessayez.")


@router.post("/api/preview/pdf")
@limite(LIMITE_APERCU_PDF)
async def preview_pdf_endpoint(
    request: Request,
    file: UploadFile | None = File(None),
    upload_id: str = Form(""),
    x_api_key: str = Header(None),
    # CONNEXION OBLIGATOIRE : la clé d'API est publique (bundle du frontend),
    # elle ne « protège » rien. Sans JWT, cet endpoint était une ferme de
    # conversion LibreOffice ouverte à n'importe qui sur Internet.
    current_user: "User" = Depends(require_auth),
    db: "AsyncSession" = Depends(get_db),
):
    """Convertit un document (DOCX/PPTX/TXT) en PDF pour l'aperçu côté client.
    Les PDF sont renvoyés tels quels. La conversion ne change pas le fichier
    téléchargeable, elle ne sert qu'à un rendu exact dans le viewer."""
    verify_api_key(x_api_key)

    filename, file_bytes = await _fichier_recu(file, upload_id, current_user, request, db)
    ext = filename.split(".")[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Type non supporté pour l'aperçu : .{ext}")

    if len(file_bytes) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail="Fichier trop volumineux pour l'aperçu.")

    try:
        async with tour_conversion(file_bytes, ext) as tour_pris:
            pdf_bytes = await asyncio.to_thread(
                convert_to_pdf_bytes, file_bytes, ext, tour_pris=tour_pris)
    except Exception as e:
        logger.error(f"Conversion aperçu PDF échouée : {e}")
        raise HTTPException(status_code=500, detail="La conversion du PDF a échoué. Vérifiez que le fichier est un PDF valide et non corrompu.")

    return Response(content=pdf_bytes, media_type="application/pdf")


_DEPOT_PERDU = "Fichier déposé introuvable ou expiré."

# Le lecteur sonde la fiche toutes les 2 s et demande chaque page : le dépôt
# n'est relu et haché qu'une fois (empreinte gardée par chemin, date et
# taille, format du deck par empreinte), le contenu d'un dépôt ne change pas.

async def _depot_pptx(upload_id: str, user: "User") -> str | None:
    """Chemin du dépôt s'il est servi page par page (PPTX), None sinon.
    410 si le dépôt a expiré ou appartient à un autre compte."""
    trouve = await run_in_threadpool(depots.fichier, upload_id, user.id)
    if trouve is None:
        raise HTTPException(status_code=410, detail=_DEPOT_PERDU)
    nom, chemin = trouve
    ext = nom.split(".")[-1].lower() if "." in nom else ""
    try:
        trop_gros = await run_in_threadpool(os.path.getsize, chemin) > MAX_FILE_SIZE
    except OSError:
        raise HTTPException(status_code=410, detail=_DEPOT_PERDU)
    return chemin if ext == "pptx" and not trop_gros else None



async def _fiche_du_depot(chemin: str) -> dict:
    from app.services.office import fiche_du_chemin_bornee
    try:
        fiche = await fiche_du_chemin_bornee(chemin)
    except OSError:   # purgé entre la vérification et la lecture
        raise HTTPException(status_code=410, detail=_DEPOT_PERDU)
    except memoire.SaturationLecture as e:
        raise HTTPException(status_code=503, detail="service_sature",
                            headers={"Retry-After": str(e.attente)})
    return fiche if fiche is not None else {"entier": True}


@router.get("/api/preview/pages")
@limite(LIMITE_SUIVI)
async def preview_pages_fiche(request: Request, upload_id: str = Query(...),
                              x_api_key: str = Header(None),
                              current_user: "User" = Depends(require_auth)):
    """Fiche de l'aperçu d'un fichier déposé, servi page par page (gros PPTX),
    comme `/api/documents/{id}/original/pages`. `{"entier": true}` : le client
    convertit d'un bloc par `/api/preview/pdf`. 410 : dépôt expiré."""
    verify_api_key(x_api_key)
    chemin = await _depot_pptx(upload_id, current_user)
    fiche = {"entier": True} if chemin is None else await _fiche_du_depot(chemin)
    return JSONResponse(fiche, headers={"Cache-Control": "no-store"})


@router.get("/api/preview/pages/{n}")
@limite(LIMITE_SUIVI)
async def preview_page(n: int, request: Request, upload_id: str = Query(...),
                       x_api_key: str = Header(None),
                       current_user: "User" = Depends(require_auth)):
    """PDF d'une page d'un fichier déposé, 404 tant qu'elle n'est pas prête."""
    from app.services.office import empreinte_fichier, page_original
    verify_api_key(x_api_key)
    chemin = await _depot_pptx(upload_id, current_user)
    if chemin is None:
        raise HTTPException(status_code=404, detail="Page introuvable.")
    try:
        empreinte = await run_in_threadpool(empreinte_fichier, chemin)
    except OSError:
        raise HTTPException(status_code=410, detail=_DEPOT_PERDU)
    data = await run_in_threadpool(page_original, empreinte, n)
    if data is None:
        raise HTTPException(status_code=404, detail="Page pas encore prête.")
    return await reponse_page_pdf(request, data)


async def _save_document_for_user(user: "User | None", db: "AsyncSession",
                                  job_id: str, filename: str, target_lang: str,
                                  original_path: str, size: int,
                                  paid: bool = False, page_count: int = 1,
                                  usages: list[tuple[str, int]] = (), beta_charge=None,
                                  reglages: dict | None = None, pages_libres: int = 0):
    """Enregistre un Document pour l'utilisateur connecté.

    La consommation (`usages` : une ligne par titre — quota du plan, pages
    achetées, offre du mois) est consignée dans `usage_records`, dans la
    MÊME transaction : c'est elle que comptent les quotas, et elle survit à la
    suppression du document. Le stockage n'est facturé que si le plan en offre
    ET que le quota le permet ; sinon `charge = 0`.

    Un échec ici LÈVE : le débit du solde de pages est dans cette transaction,
    l'avaler laissait partir une traduction ni enregistrée ni payée."""
    if user is None:
        return
    try:
        plan_storage = get_plan_storage(user.plan)
        charge = size if plan_storage > 0 else 0
        # L'admin n'a AUCUNE limite : son usage est compté, jamais plafonné.
        if (user.plan != "admin" and charge
                and user.storage_used + charge > plan_storage):
            charge = 0                      # quota plein : on journalise sans facturer
        doc = Document(user_id=user.id, original_name=filename, source_lang="auto",
                       target_lang=target_lang, original_path=original_path,
                       size_bytes=size, storage_charged=charge,
                       status="translating", paid=paid, pages_libres=pages_libres,
                       # Le quota mensuel SOMME cette colonne. Laissée à NULL
                       # (son ancien état), elle rendait tout quota de pages
                       # incomptable — donc invendable.
                       page_count=page_count,
                       reglages=json.dumps(reglages) if reglages else None)
        db.add(doc)
        user.storage_used += charge
        if usages or beta_charge:
            await db.flush()                # `doc.id` pour le lien
            for kind, n in usages:
                usage.record(db, user.id, doc.id, kind, n)
            if beta_charge:
                enrollment_id, cost = beta_charge
                beta.record(db, enrollment_id, doc.id, cost)
        await db.commit()
        # Lien job → Document : permet à `jobs.done`/`jobs.error` de reporter
        # `status`/`translated_path` à la fin du traitement (thread worker).
        jobs.set(job_id, document_id=doc.id)
        return doc.id
    except Exception as e:
        await db.rollback()
        logger.error("Document non enregistré pour le job %s : %s", job_id, e)
        raise HTTPException(status_code=500,
                            detail="Impossible d'enregistrer la traduction. Réessayez.")


def qualite_autorisee(quality: str, precise: str, user: "User") -> str:
    """Mode de traduction effectif. Le mode précis (modèle de raisonnement, plus
    coûteux, même quota) est réservé aux admins : le serveur ne se fie pas à
    l'interface, `precise=1` ou `quality=precise` d'un autre compte → rapide."""
    if precise == "1":
        quality = "precise"
    if quality != "precise" or user.plan != "admin":
        return "fast"
    return "precise"
APERCUS_MAX = 50


def _analyse_images(file_bytes: bytes, ext: str):
    """Pages, langue et nombre d'images du document, repérés sans aucune
    lecture : les images à texte sont lues pendant la traduction, avec leur
    page."""
    images = lister_images(file_bytes, ext) if ext in IMAGES_PROPOSABLES else []
    total = sum(1 for i in images if not i.exclusion)
    pages = count_pages(file_bytes, ext)
    from app.services.langue_document import langue_du_document
    return {"pages": pages, "langue": langue_du_document(file_bytes, ext), "images": total, "analysees": 0, "total": total,
            "incomplet": False, "indisponible": False, "apercus": []}


@router.post("/api/translate/analyse")
@limite(LIMITE_APERCU_PDF)
async def analyse_endpoint(
    request: Request,
    file: UploadFile | None = File(None),
    upload_id: str = Form(""),
    x_api_key: str = Header(None),
    current_user: "User" = Depends(require_auth),
    db: "AsyncSession" = Depends(get_db),
):
    """Compte les pages et les images du document, avant le lancement. Aucune
    image n'est lue ici : celles à texte le sont pendant la traduction, puis
    proposées au client (option D1). Ne traduit ni ne débite rien."""
    verify_api_key(x_api_key)

    filename, file_bytes = await _fichier_recu(file, upload_id, current_user, request, db)
    ext = filename.split(".")[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Type non supporté : .{ext}")

    if len(file_bytes) > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail=f"Fichier trop volumineux ({len(file_bytes)/(1024*1024):.1f} Mo, max 100 Mo).")

    try:
        resultat = await run_in_threadpool(_analyse_images, file_bytes, ext)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return JSONResponse(content=resultat)


@router.post("/api/translate")
@limite(LIMITE_TRADUCTION)
@_efface_brouillons
async def translate_endpoint(
    request: Request,
    response: Response,
    file: UploadFile | None = File(None),
    # Fichier déjà déposé par `/api/upload` : relu sur le serveur, pas renvoyé.
    upload_id: str = Form(""),
    target_lang: str = Form("en"),
    format_options: str = Form("{}"),
    quality: str = Form("fast"),
    precise: str = Form(""),
    pages: str = Form(""),
    debug: str = Form(""),
    # « Traduire seulement les pages couvertes » : choix explicite de
    # l'utilisateur après un 402 `need_credits`. Sans lui, un solde insuffisant
    # refuse le document entier — jamais de troncature silencieuse.
    covered_only: str = Form(""),
    # « Traduire jusqu'à la limite » : choix explicite après un 402 où l'aperçu
    # du jour ne suffit pas. Le document s'arrête en pause à la limite et se
    # reprend plus tard (docs/etude-apercu-pages-libres.md, Retour 4).
    jusqu_limite: str = Form(""),
    # Ancienne option « traduire aussi les images » : ignorée depuis l'option D1
    # (images proposées après la traduction), gardée pour les anciens clients.
    images: str = Form(""),  # noqa: ARG001
    use_beta: str = Form("auto"),
    # Reprise d'un document arrêté (serveur coupé, pause, annulation) : ses pages déjà
    # traduites et déjà payées ne sont pas débitées une seconde fois.
    resume_of: str = Form(""),
    x_api_key: str = Header(None),
    # CONNEXION OBLIGATOIRE (décision produit) : un visiteur ne lance aucune
    # traduction. `optional_auth` laissait passer l'anonyme avec 1 page —
    # or la clé d'API est publique (elle est dans le bundle du frontend), donc
    # ce quota ne coûtait qu'un onglet de navigation privée à contourner.
    current_user: "User" = Depends(require_auth),
    db: "AsyncSession" = Depends(get_db),
):
    """Démarre un job de traduction et retourne immédiatement un job_id.
    Le client peut ensuite écouter /api/translate/events/{job_id} (SSE)
    pour suivre la progression, puis télécharger via /api/translate/result/{job_id}."""
    verify_api_key(x_api_key)
    # Appel direct (tests) : le défaut est l'objet `Form`, pas une chaîne.
    resume_of = resume_of if isinstance(resume_of, str) else ""
    jusqu_limite = jusqu_limite if isinstance(jusqu_limite, str) else ""

    # Admission bornée, AVANT de lire le fichier et avant tout débit : une file
    # pleine répond « réessayez dans N secondes » sans rien coûter à personne.
    # Contrôle SOUPLE : il ne réserve pas de place, donc deux demandes
    # simultanées peuvent le franchir ensemble et dépasser légèrement la limite
    # avant leur `submit` ; c'est accepté, la file reste bornée à peu de chose près.
    if current_user.plan != "admin":
        attente = refus_admission(current_user.id)
        if attente is not None:
            logger.info("Traduction refusée (file saturée) : compte %s, "
                        "réessayer dans %s s", current_user.id, attente)
            raise HTTPException(status_code=503, detail="service_sature",
                                headers={"Retry-After": str(attente)})

    quality = qualite_autorisee(quality, precise, current_user)

    # Un PDF déposé reste sur le disque : il est lu à la demande, jamais chargé
    # en entier (empreinte, comptage, original posé par lien dur).
    filename, source = await _fichier_recu(file, upload_id, current_user, request, db,
                                           chemin_pdf=True)
    ext = filename.split(".")[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Type non supporté : .{ext}")

    taille = await _sur_le_depot(source, taille_source, source)
    if taille > MAX_FILE_SIZE:
        raise HTTPException(status_code=400, detail=f"Fichier trop volumineux ({taille/(1024*1024):.1f} Mo, max 100 Mo).")

    try:
        format_opts = json.loads(format_options) if format_options else {}
    except json.JSONDecodeError:
        format_opts = {}

    # Mode STRUCTURE (debug) : aucune traduction. Reproduit exactement
    # test_extract_inject.py — extraction → translated = texte d'origine →
    # injection avec bordures de debug (contours de paragraphes). Sert à vérifier
    # le moteur dans l'interface, à l'identique des tests.
    debug_mode = str(debug).strip().lower() in ("1", "true", "yes", "on")

    # Mode de traduction (rapide vs précis) → modèle + budget de tokens.
    model, max_tokens = resolve_quality(quality)
    # Suffixe de cache : les deux modes produisent des résultats différents, ils
    # ne doivent JAMAIS partager le même translated.json ni le même PDF de sortie.
    qsuffix = "" if quality == "fast" else "_precise"
    if debug_mode:
        qsuffix = "_debug"   # n'écrase jamais une vraie traduction en cache

    # Sélection de pages (PDF/PPTX) : None = tout le document. Le jeton entre
    # dans toutes les clés de cache pour qu'une plage donnée ne réutilise jamais
    # le résultat d'une autre plage (ni du document entier).
    pages_set = parse_page_range(pages) if ext in ("pdf", "pptx") else None

    # ── Pages RÉELLEMENT traduisibles ────────────────────────────────────────
    #
    # Un PDF scanné est une suite d'images : aucun caractère n'y est
    # extractible, le moteur n'en tire rien et rend le document INCHANGÉ. La
    # facturation, elle, comptait les pages du conteneur. MESURÉ sur un scan
    # synthétique de trois pages : 3 pages débitées, 0 élément de texte extrait.
    # L'utilisateur payait, recevait son document tel quel, et son crédit avait
    # disparu — sans un mot, ni pour lui, ni dans le journal.
    #
    # Ce contrôle vient AVANT tout débit. C'est sa seule place utile : après, le
    # crédit est parti et le rembourser demanderait un chemin de compensation
    # qui n'existe pas.
    #
    # Les pages écartées ne sont pas perdues pour autant : `pages` ne découpe
    # pas le document, les pages hors sélection sont COPIÉES telles quelles
    # (cf. `translate_pdf_progressive`). L'utilisateur récupère donc son
    # document entier, ses pages scannées intactes, et ne paye que ce qui a pu
    # être traduit.
    # Compté UNE fois, avant le verrou : relire le conteneur sous le lock
    # retiendrait d'autant les autres requêtes du compte et ses webhooks.
    beta_choice = str(use_beta).strip().lower()
    beta_preview = (await beta.active_enrollment(db, current_user)
                    if beta_choice not in ("0", "false", "off") and ext in BETA_FORMATS else None)
    beta_mode = beta_preview is not None
    # Mode libre d'office (PDF) : ce que le solde ne couvre pas est traduit en
    # aperçu. Jamais en bêta (ses quotas ont leurs propres unités), ni quand le
    # client a choisi de ne traduire que les pages couvertes.
    mode_libre = ext in FORMATS_LIBRES and not beta_mode and covered_only != "1"
    # Hors format bêta, la case n'a pas d'objet : traduction ordinaire.
    if beta_choice in ("1", "true") and not beta_mode and ext in BETA_FORMATS:
        return JSONResponse(status_code=402, content={
            "reason": "beta_inactive",
            "detail": "Votre accès bêta n'est pas actif. Utilisez votre forfait habituel ou consultez votre invitation.",
        })
    # Reprise PLAUSIBLE (document du compte, interrompu, en pause ou annulé) :
    # elle peut ne rien coûter, ses contrôles de solde viennent sous le
    # verrou, une fois le reste connu. Lecture sans verrou : un `resume_of` quelconque ne contourne
    # aucun contrôle préalable (OCR coûteux compris).
    if resume_of:
        _candidat = await db.get(Document, resume_of)
        if (_candidat is None or _candidat.user_id != current_user.id
                or _candidat.status not in STATUTS_REPRENABLES):
            resume_of = ""
    if (not beta_mode and not resume_of and current_user.plan == "free"
            and not current_user.email_verified and current_user.page_credits <= 0):
        raise HTTPException(403, "Vérifiez votre adresse e-mail pour utiliser les pages offertes.")
    try:
        # Les quotas bêta Office ont leurs propres unités ; leur extraction
        # est déjà mesurée ci-dessous. Le comptage normal n'appelle aucune IA.
        nb_pages = (1 if beta_mode and ext in ("docx", "xlsx") else
                    await _sur_le_depot(source, count_pages, source, ext))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if pages_set and any(p < 1 or p > nb_pages for p in pages_set):
        raise HTTPException(400, "La sélection contient une page absente du document.")
    beta_cost = None
    budget = None       # pages traduisibles d'un scan partiellement couvert
    plafond = None      # pages de la sélection traduites avant la pause (limite d'aperçu)
    if beta_mode:
        if pages_set and any(p < 1 or p > nb_pages for p in pages_set):
            raise HTTPException(400, "La sélection contient une page absente du document.")
        try:
            beta_cost = (await run_in_threadpool(office_cost, source, ext)
                         if ext in ("docx", "xlsx") else BetaCost(ext, len(pages_set) if pages_set else nb_pages))
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        try:
            # Une reprise ne paie que son reste, connu sous le verrou
            # seulement : le contrôle qui fait foi est celui de plus bas.
            if not resume_of:
                await beta.check_cost(db, beta_preview, beta_cost)
        except HTTPException as exc:
            remaining = exc.detail["remaining"]
            if covered_only == "1" and ext in ("pdf", "pptx") and remaining > 0:
                selected = sorted(pages_set) if pages_set else range(1, nb_pages + 1)
                pages_set = set(list(selected)[:remaining])
                beta_cost = BetaCost(ext, len(pages_set))
            else:
                return JSONResponse(status_code=402, content={
                    **exc.detail, "detail": exc.detail["message"],
                    "partial_possible": ext in ("pdf", "pptx") and remaining > 0,
                    "pages_available": remaining,
                })
    # Pages sans texte : lues par le moteur, une à une, pendant le travail. Toutes
    # restent visées et réservées ; la clôture rembourse celles qui ne se lisent
    # pas. Seule une panne du service se refuse dès l'envoi.
    lisibles = await _sur_le_depot(source, pages_avec_texte, source, ext)
    scans: set[int] = set()
    if lisibles is not None:
        scans = (pages_set or set(range(1, nb_pages + 1))) - lisibles
        if scans:
            manque = await run_in_threadpool(Tesseract().manquant)
            if manque:
                return JSONResponse(status_code=503, content={
                    "detail": "La reconnaissance des scans est temporairement indisponible.",
                    "reason": "ocr_unavailable",
                    "pages_scanned": len(scans),
                })
            qsuffix += f"_{OCR_VERSION}"

    # ── Images à texte : traduites avec leur page ─────────────────────────
    # Une page part entière, images comprises, pour le prix de la page. Rien
    # n'est lu au dépôt. Partout (bêta, sélection de pages, documents en
    # partie scannés) sauf en mode structure ; une page lue par OCR est déjà
    # lue entière et ne lit pas ses images. Le champ `images` reste accepté
    # pour les anciens clients, sans effet.
    images_actives = ext in IMAGES_PROPOSABLES and not debug_mode

    # ── Limite de pages selon le plan ─────────────────────────────────────
    # On est dans un endpoint ASYNC : la session `db` et l'utilisateur
    # (`optional_auth`) sont déjà résolus par FastAPI. On interroge donc la base
    # par `await` direct — l'ancien code planifiait la coroutine sur la boucle
    # qui l'exécutait puis attendait le résultat en la bloquant (deadlock →
    # timeout 3 s → repli `free`), ce qui rétrogradait tout compte payant.
    plan = current_user.plan
    limit = get_plan_page_limit(plan)
    page_limit = limit if limit is not None else 999_999

    # Toute page couverte par un forfait (pages offertes du Gratuit, abonnement,
    # bêta, pages achetées) est en clair et téléchargeable
    # (docs/etude-traduction-libre.md, règle a).
    doc_is_paid = False
    pages_libres = 0
    deja_libres = 0

    # Signaux anti-abus des pages OFFERTES : lus et enregistrés AVANT le verrou
    # (écritures courtes, validées tout de suite pour qu'un refus ne les perde
    # pas). Bêta et forfaits payants ne passent pas par ce contrôle.
    signals = machine_id = None
    known = True
    if not beta_mode and (current_user.plan == "free" or mode_libre):
        signals = anti_abus.client_signals(request)
        machine_id, known = await anti_abus.resolve_machine(db, signals)
        await db.commit()
        anti_abus.set_cookie(response, signals)

    def avec_cookie(rep):
        # Une JSONResponse renvoyée telle quelle ignore `response` : le cookie
        # de l'appareil doit être posé sur elle.
        if signals is not None:
            anti_abus.set_cookie(rep, signals)
        return rep

    # Empreinte et brouillon de l'original AVANT le verrou du compte : sur un
    # gros fichier, ces deux passes sur les octets tenaient le verrou plusieurs
    # secondes et faisaient attendre les autres demandes du même compte.
    file_hash = await _sur_le_depot(source, get_file_hash, source)
    job_dir, lang_dir = build_job_paths(file_hash, target_lang)
    original_path = os.path.join(job_dir, f"original.{ext}")
    brouillon = await _sur_le_depot(source, _preparer_original, original_path, source, taille)
    if brouillon:
        _BROUILLONS.get().append(brouillon)

    # Verrou pessimiste sur la ligne User : compter puis insérer est un
    # lire-puis-écrire. Sans lock, deux requêtes simultanées du même compte
    # liraient le même solde et passeraient toutes deux. Le lock tient jusqu'au
    # commit de `_save_document_for_user` : la seconde attend, recompte, 402.
    #
    # `populate_existing` : l'authentification a déjà chargé cet utilisateur
    # dans la même session ; sans lui, la requête verrouille la ligne mais
    # rend l'objet en mémoire, avec le solde lu AVANT le verrou (double
    # dépense, ou pages créditées par un webhook écrasées au débit).
    locked = (await db.execute(
        select(User).where(User.id == current_user.id).with_for_update()
        .execution_options(populate_existing=True)
    )).scalar_one()
    # Pages déjà payées par le document arrêté (interrompu, en pause, annulé)
    # que l'on reprend. Lu SOUS
    # le verrou du compte : deux reprises simultanées du même document ne
    # peuvent pas toutes deux profiter de la remise. Le document doit être
    # celui du compte, reprenable, et du MÊME fichier vers la même langue :
    # le cache est partagé par fichier entre comptes, la remise, elle, ne vaut
    # que pour ce qu'on a soi-même payé.
    deja_payees = 0
    faites_reprise = 0      # pages déjà traduites par le document repris
    libres_reprises = 0     # dont pages d'aperçu (libres), non payées
    reprise = None
    if resume_of and not debug_mode:
        reprise = await db.get(Document, resume_of, with_for_update=True)
        # Document archivé (sans stockage, plus de 30 jours) : refus explicite,
        # jamais une traduction neuve facturée en silence (étude Nouveautés §11).
        if (reprise is not None and reprise.user_id == locked.id
                and acces_archive(locked, reprise)):
            raise HTTPException(status_code=403, detail="stockage_requis")
        if (reprise is None or reprise.user_id != locked.id
                or reprise.status not in STATUTS_REPRENABLES
                or reprise.target_lang != target_lang
                or os.path.basename(os.path.dirname(reprise.original_path or "")) != file_hash
                or reglages_de(reprise).get("qsuffix", qsuffix) != qsuffix
                or bool(reglages_de(reprise).get("precise")) != (quality == "precise")
                # Même sélection : le cache d'une autre sélection a pu être
                # rempli par un autre document, il ne prouve rien pour celui-ci.
                or _selection_normale(pages_selectionnees(reprise), nb_pages)
                != _selection_normale(pages_set, nb_pages)):
            reprise = None
        else:
            _job_dir, _lang_dir = build_job_paths(file_hash, target_lang)
            total = len(pages_set) if pages_set else nb_pages
            # Payé par ce document ET par ceux qu'il reprenait déjà.
            payees = (await usage.pages_payees(db, reprise.id)
                      + int(reglages_de(reprise).get("deja") or 0))
            if await beta.office_billed(db, reprise.id):
                payees = total      # DOCX/XLSX bêta payé et écrit : tout est dû
            faites_reprise = await run_in_threadpool(
                pages_faites,
                translation_path_for(_lang_dir, ext, pages_set, qsuffix),
                ext, pages_set, total)
            deja_payees = min(payees, faites_reprise)
            # Pages d'aperçu déjà traduites par le document repris : déjà
            # comptées au plafond, jamais retraduites ni recomptées.
            libres_reprises = max(0, min(reprise.pages_libres or 0,
                                         faites_reprise - deja_payees))
            # Consommé : une seconde reprise du même document paiera plein
            # tarif. Annulé avec la transaction si la reprise est refusée.
            # Sans remise, le document garde son statut d'arrêt : rien n'a été
            # transmis à la reprise.
            if deja_payees > 0 or libres_reprises > 0:
                reprise.status = "resumed"
    beta_charge = None
    libres_nouvelles = 0
    reglages_libres: dict = {}
    if beta_mode:
        enrollment = await beta.active_enrollment(db, locked, lock=True)
        if enrollment is None:
            return JSONResponse(status_code=402, content={
                "reason": "beta_inactive", "detail": "Votre accès bêta a expiré ou a été révoqué.",
            })
        if ext in ("pdf", "pptx"):
            beta_cost = BetaCost(ext, max(0, (len(pages_set) if pages_set else nb_pages)
                                          - deja_payees))
        elif deja_payees:
            beta_cost = BetaCost(ext, 0)        # traduction déjà écrite : rien à refaire
        try:
            await beta.check_cost(db, enrollment, beta_cost)
        except HTTPException as exc:
            return JSONResponse(status_code=402, content={**exc.detail, "detail": exc.detail["message"]})
        beta_charge = (enrollment.id, beta_cost)
        usages = []
        doc_is_paid = True
    else:
        solde = max(0, locked.page_credits)
        gratuit = locked.plan == "free"
        if gratuit:
            reste_plan = await usage.free_pages_remaining(db, locked)
        else:
            monthly = get_plan_monthly_pages(locked.plan)
            reste_plan = (None if monthly is None else
                          max(0, monthly - await usage.pages_used_this_month(db, locked)))
        needed = max(0, (len(pages_set) if pages_set else nb_pages) - deja_payees)
        if (resume_of and needed and gratuit and not locked.email_verified
                and solde <= 0):
            raise HTTPException(403, "Vérifiez votre adresse e-mail pour utiliser les pages offertes.")
        # Pages offertes refusées (abus probable) : seules les pages achetées
        # restent utilisables.
        refus_offert = None
        if gratuit and reste_plan > 0 and signals is not None:
            refus_offert = await anti_abus.free_risk(
                db, locked, signals, machine_id, known, min(needed, reste_plan))
            if refus_offert:
                reste_plan = 0
        couvert = None if reste_plan is None else reste_plan + solde
        # La page couvre ses images : rien ne se paie à part.
        a_couvrir = needed
        # Mode libre : ce que le solde ne couvre pas est traduit en aperçu, dans
        # la limite du plafond ; la sélection reste entière. Une reprise garde
        # en aperçu les pages libres déjà traduites par le document repris.
        libre_actif = False
        libre_limite = False
        limite_info: dict = {}
        if mode_libre and couvert is not None and a_couvrir > couvert:
            plafond_jour = anti_abus.LIBRE_MAX_PAGES
            if plafond_jour is not None:
                deja_libres = await anti_abus.libre_used(db, locked.id, machine_id)
            # Sur le reste à faire : d'abord les pages payées et les libres
            # reprises, puis de nouvelles pages d'aperçu tant que le plafond
            # le permet.
            acquises = max(libres_reprises, couvert)
            nouvelles = max(0, a_couvrir - acquises if plafond_jour is None
                            else min(a_couvrir - acquises, plafond_jour - deja_libres))
            traduites = acquises + nouvelles
            if traduites < a_couvrir:
                heure_reprise = await anti_abus.libre_reprise(
                    db, locked.id, machine_id,
                    min(a_couvrir - acquises, anti_abus.LIBRE_MAX_PAGES))
                # Le document avancerait d'au moins une page avant la pause :
                # « traduire jusqu'à la limite » est possible.
                # Pause (arrêt à la limite) : PDF seul ; Word se traduit d'un bloc.
                avance = ext == "pdf" and deja_payees + traduites > faites_reprise
                limite_info = {"libre_used": deja_libres, "libre_max": anti_abus.LIBRE_MAX_PAGES,
                               "libre_needed": a_couvrir - acquises,
                               "libre_reprise": heure_reprise.isoformat() if heure_reprise else None,
                               "pause_possible": avance}
                if jusqu_limite == "1" and avance:
                    # Traduit jusqu'à la limite, puis pause : le job s'arrête
                    # après les `plafond` premières pages de la sélection.
                    plafond = deja_payees + traduites
                else:
                    libre_limite = True     # encart « limite d'aperçu atteinte »
            if not libre_limite:
                pages_libres = traduites - couvert
                libre_actif = True
                needed = couvert
        if not libre_actif and couvert is not None and a_couvrir > couvert:
            # Pas de reprise tronquée : une autre sélection nommerait un
            # autre cache, et les pages payées ne seraient pas retrouvées.
            # Ni sur un document en pause qui a des pages d'aperçu : il serait
            # consommé et son aperçu perdu.
            partiel = (ext in ("pdf", "pptx") and couvert > 0 and deja_payees == 0
                       and libres_reprises == 0)
            if not (covered_only == "1" and partiel):
                if refus_offert:
                    return avec_cookie(JSONResponse(status_code=402, content={
                        "reason": "free_limit_device", "risk": refus_offert,
                        "detail": "Les pages offertes ne sont pas disponibles pour ce compte "
                                  "sur cet appareil. Vous pouvez acheter des pages pour continuer.",
                        "pages_needed": a_couvrir, "pages_available": couvert,
                        "pages_missing": a_couvrir - couvert, "partial_possible": partiel,
                    }))
                detail = (f"Crédits insuffisants pour traduire tout le document : "
                          f"il demande {a_couvrir} page(s) équivalente(s), {couvert} couverte(s).")
                _debut, repart = usage.quota_period(locked)
                detail += f" Le quota du forfait repart le {repart:%d/%m/%Y}."
                return avec_cookie(JSONResponse(status_code=402, content={
                    "detail": detail, "reason": "need_credits",
                    "pages_needed": a_couvrir, "pages_available": couvert,
                    "pages_missing": a_couvrir - couvert,
                    "partial_possible": partiel,
                    "trial": gratuit and reste_plan > 0,
                    "libre_limit": libre_limite, **limite_info,
                }))
        if not libre_actif and couvert is not None and needed > couvert:
            visees = sorted(pages_set) if pages_set else range(1, nb_pages + 1)
            if ext == "pdf" and scans and deja_payees == 0:
                # Scan : la sélection reste entière et le job s'arrête quand
                # `couvert` pages ont été traduites ; une page illisible ou
                # blanche ne compte pas (étude §11). Le reste est rendu.
                pages_set = set(visees)
                budget = couvert
            else:
                pages_set = set(list(visees)[:couvert])
            needed = couvert

        pages_set = cap_pages_for_plan(pages_set, ext, page_limit)
        if pages_libres and pages_set:
            # La limite du forfait a pu couper la sélection : les pages libres
            # ne comptent que celles qui seront traduites.
            pages_libres = min(pages_libres, max(0, len(pages_set) - deja_payees - needed))
        total_sel = len(pages_set) if pages_set else nb_pages
        if plafond is not None and plafond >= total_sel:
            plafond = None
        # Libres reprises encore non couvertes : déjà comptées au plafond.
        libres_nouvelles = max(0, pages_libres - max(0, libres_reprises - needed))
        if libres_nouvelles:
            # Compté pour le plafond après la borne : seules les pages qui
            # seront traduites. L'attribution est gardée sur le document : une
            # pause rend au plafond les pages libres non traduites.
            attribution = anti_abus.record_libre(db, locked, machine_id, libres_nouvelles)
            reglages_libres["libre_grant"] = attribution.id
        if plafond is not None:
            # Heure à laquelle l'aperçu permet de continuer (le reste, ou une
            # tranche pleine) : affichée sur la carte du document en pause.
            await db.flush()
            heure = await anti_abus.libre_reprise(
                db, locked.id, machine_id, min(total_sel - plafond, anti_abus.LIBRE_MAX_PAGES))
            reglages_libres["plafond"] = plafond
            reglages_libres["reprise_apercu"] = heure.isoformat() if heure else None
        if budget is not None and pages_set and len(pages_set) <= budget:
            budget = None       # la limite du forfait a suffi à tout couvrir
            needed = min(needed, len(pages_set))
        du_plan = needed if reste_plan is None else min(needed, reste_plan)
        achetees = needed - du_plan
        locked.page_credits -= achetees
        if gratuit and du_plan > 0 and signals is not None:
            anti_abus.record_grant(db, locked, signals, machine_id, du_plan)
        # Réservation atomique avant le worker : effacer un document ne rend
        # aucun quota, et le mécanisme existant rembourse un échec une seule fois.
        kind = KIND_FREE_OFFER if gratuit else KIND_PLAN
        usages = [(k, n) for k, n in ((kind, du_plan), (KIND_CREDITS, achetees)) if n > 0]
        # Au moins une page couverte : document payé ; entièrement libre : non.
        doc_is_paid = not (pages_libres and needed == 0)

    # Ce qui sera RÉELLEMENT traduit — enregistré sur le Document, sinon le
    # quota du mois prochain n'aurait rien à compter (`page_count` restait NULL).
    pages_facturees = budget or (len(pages_set) if pages_set else nb_pages)

    ptok = pages_token(pages_set)
    psuffix = f"_{ptok}" if ptok else ""

    safe_name = sanitize_filename(filename)
    os.makedirs(lang_dir, exist_ok=True)

    extraction_path = os.path.join(job_dir, f"extraction{psuffix}.json")
    # LA traduction persistante — la sortie DeepSeek, seule chose coûteuse à
    # reconstituer. Pour le PDF, c'est le JSON du moteur v2 (texte + décisions
    # de page) ; pour DOCX/PPTX, le JSON de traduction. Le PDF/DOCX rendu, lui,
    # n'est PAS conservé : il se recalcule à la demande depuis ces deux-là.
    translation_path = translation_path_for(lang_dir, ext, pages_set, qsuffix)

    output_filename = f"{safe_name}_TRADUIT{qsuffix}{psuffix}.{ext}"
    if debug_mode:
        output_filename = f"{safe_name}_STRUCTURE{psuffix}.{ext}"
    if format_opts.get("mode") and format_opts["mode"] != "preserve":
        output_filename = f"{safe_name}_TRADUIT{qsuffix}{psuffix}_{format_opts['mode']}.{ext}"
    layout_opts = format_opts.get("layout")
    if layout_opts:
        import hashlib as _hl
        layout_sig = _hl.sha1(json.dumps(layout_opts, sort_keys=True).encode()).hexdigest()[:10]
        base, dot, fext = output_filename.rpartition(".")
        output_filename = f"{base}_L{layout_sig}{dot}{fext}"

    job_id = jobs.create()
    # Rendu TRANSITOIRE, propre au job (nettoyé par le GC) : il sert le flux
    # progressif et le téléchargement immédiat, puis disparaît. La source de
    # vérité reste `translation_path`.
    output_path = os.path.join(lang_dir, f"render{qsuffix}{psuffix}_{job_id[:8]}.{ext}")
    # `user_id` : proprietaire, dont /partial et /result se servent.
    # `pages` : pages RÉELLEMENT traduites, les seules à protéger dans
    # l'aperçu d'essai (les autres sont des copies de l'original).
    jobs.set(job_id, user_id=current_user.id,
             pages=set(pages_set) if pages_set else None)
    if ext == "pdf":
        # PDF → moteur v2 PROGRESSIF : page traduite = page affichable.
        # `partial` grandit page à page ; `translation_path` (pages.json) = la
        # traduction persistante, qui sert aussi de cache de reprise.
        partial_path = os.path.join(lang_dir, f"partial{qsuffix}{psuffix}_{job_id[:8]}.pdf")
        target = run_pdf_v2_job
        job_args = (job_id, OriginalSurDisque(original_path), original_path, output_path,
                    output_filename, partial_path, translation_path, target_lang,
                    pages_set, debug_mode,
                    images_actives, current_user.id, budget, plafond)
    elif ext == "pptx":
        # PPTX → moteur progressif slide par slide (comme le PDF v2).
        # Si compte admin : 5 slides traduites en parallèle.
        partial_path = os.path.join(lang_dir, f"partial{qsuffix}{psuffix}_{job_id[:8]}.pdf")
        is_admin = (current_user.plan == "admin")
        target = run_pptx_progressive_job
        job_args = (job_id, OriginalSurDisque(original_path), original_path, output_path,
                    output_filename, partial_path, translation_path, target_lang,
                    pages_set, debug_mode, is_admin,
                    images_actives, current_user.id)
    elif ext == "xlsx":
        # XLSX → aperçu progressif FEUILLE PAR FEUILLE. La traduction, elle,
        # reste d'un bloc : `sharedStrings.xml` est commun à tout le classeur
        # et une même chaîne peut servir dix feuilles, donc aucune ne peut la
        # revendiquer. C'est l'AFFICHAGE qui est progressif, pas la traduction.
        partial_path = os.path.join(lang_dir, f"partial{qsuffix}{psuffix}_{job_id[:8]}.pdf")
        target = run_xlsx_progressive_job
        job_args = (job_id, OriginalSurDisque(original_path), original_path, output_path,
                    output_filename, partial_path, translation_path, target_lang,
                    model, max_tokens, debug_mode,
                    images_actives, current_user.id)
    else:
        target = run_translation_job
        job_args = (job_id, OriginalSurDisque(original_path), filename, ext, target_lang, format_opts,
                    job_dir, lang_dir, original_path, extraction_path,
                    translation_path, output_path, output_filename,
                    model, max_tokens, pages_set, debug_mode,
                    images_actives, current_user.id)
    # ── Document en base AVANT de démarrer le worker ─────────────────────
    # L'ordre est un garde-fou, pas un détail : la ligne Document est la seule
    # référence qui protège les octets partagés du magasin contre la purge d'un
    # autre compte (`_purge_if_orphan` compte les références en base). Insérer
    # après `thread.start()` ouvrait deux fenêtres : (1) A supprime son document
    # pendant que le job de B démarre → les fichiers communs sont purgés sous
    # ses pieds ; (2) un cache-hit terminait le job avant que `document_id` ne
    # soit lié → le Document restait « translating » pour toujours.
    try:
        # L'original est posé ICI, pas par le worker : un job mis en pause ou
        # annulé avant de démarrer doit rester reprenable, donc avoir son
        # original sur disque (la reprise le relit).
        await _sur_le_depot(source, _poser_original, original_path, source, brouillon, taille)
        document_id = await _save_document_for_user(
                                      current_user, db, job_id, filename,
                                      target_lang, original_path, taille,
                                      paid=doc_is_paid, page_count=pages_facturees,
                                      usages=usages, beta_charge=beta_charge,
                                      pages_libres=pages_libres,
                                      reglages={
                                          # Sélection demandée (entière même en
                                          # mode budget) : celle qui nomme le
                                          # cache de reprise.
                                          "pages": ",".join(map(str, sorted(pages_set)))
                                                   if pages_set else "",
                                          "precise": quality == "precise",
                                          "qsuffix": qsuffix,
                                          "beta": bool(beta_charge),
                                          "deja": deja_payees,
                                          # Images à texte traduites avec
                                          # chaque page.
                                          "images": bool(images_actives),
                                          **({"budget": budget} if budget else {}),
                                          **reglages_libres})
    except Exception:
        # Rien ne sera soumis : le job ouvert plus haut resterait « pending »
        # en mémoire, sans document ni worker, jusqu'au ménage.
        jobs.forget(job_id)
        raise
    # Le dépôt vivra autant que ce document : « Relancer » supprime ensuite
    # l'ancien, et les relances suivantes reprennent ce même dépôt.
    if document_id and isinstance(upload_id, str) and upload_id:
        await run_in_threadpool(depots.rattacher, upload_id, current_user.id, document_id)
    # Reposé après l'enregistrement : la suppression par un autre compte d'un
    # document de même empreinte a pu purger l'original entre-temps (sans effet
    # s'il est là). Le premier appel reste nécessaire : s'il échoue, aucun
    # document n'est enregistré. Son échec ici n'arrête plus la demande : le
    # document est déjà débité, et un job jamais soumis le laisserait
    # « translating » pour toujours. Soumis quand même, le job ne trouve pas
    # l'original, se ferme en erreur et rembourse (`_relire_original`).
    try:
        await run_in_threadpool(_sauver_original, original_path, source, taille)
    except Exception as e:
        logger.error("Job %s : original non reposé (%s) : %s", job_id, original_path, e)

    # File de PRIORITÉ, plus de thread lancé à la volée : l'ordonnanceur place le
    # job selon le niveau du plan (admin > pro > starter > gratuit) et le fait
    # démarrer dès qu'un worker se libère. Soumis APRÈS l'insertion du Document,
    # pour la même raison que l'ancien `thread.start()` venait après.
    # Pages de scan encore visées (la couverture a pu réduire la sélection) : file
    # à part, leurs workers attendent surtout le guichet OCR.
    if pages_set:
        scans &= pages_set
    file_travail = scheduler_scans if scans else scheduler
    # La file ne retient que le chemin de l'original (déjà sur disque, posé plus
    # haut) : les octets sont relus quand le job démarre.
    file_travail.submit(job_id, get_plan_priority(current_user.plan),
                        _relire_original(target), job_args)

    logger.info(f"Job {job_id} queued for '{filename}' -> {target_lang} "
                f"(priorité {get_plan_priority(current_user.plan)})")
    reponse = {"job_id": job_id, "document_id": document_id,
               "can_download": doc_is_paid and pages_libres == 0,
               # Pages payées lisibles en clair ; les libres restent filigranées
               # page par page côté serveur.
               "read_clear": doc_is_paid}
    if pages_libres:
        reponse["pages_libres"] = pages_libres
        # Numéros des pages libres (les DERNIÈRES de la sélection, comme
        # `pages_libres_du_document`) : l'aperçu les voile une à une.
        visees = sorted(pages_set) if pages_set else list(range(1, nb_pages + 1))
        if plafond:
            visees = visees[:plafond]
        reponse["pages_libres_numeros"] = visees[-pages_libres:]
        # Ce qu'il reste d'aperçu sur 24 h, annoncé sous l'aperçu.
        if anti_abus.LIBRE_MAX_PAGES is not None:
            reponse["libre_restant"] = max(0, anti_abus.LIBRE_MAX_PAGES - deja_libres - libres_nouvelles)
    if plafond:
        # Pause automatique après `plafond` pages ; reprise possible à cette heure.
        reponse["plafond"] = plafond
        reponse["reprise_apercu"] = reglages_libres.get("reprise_apercu")
    if scans:
        reponse["ocr_pages"] = len(scans)
        reponse["ocr_review_required"] = True
    # Gardé avec la traduction : revu en revenant par « Mes documents ».
    await asyncio.to_thread(avis_document.ajouter, translation_path, "ocr",
                            {"pages": len(scans)} if scans else None)
    return avec_cookie(JSONResponse(reponse))


@router.get("/api/translate/events/{job_id}")
async def translation_events(job_id: str, token: str = "", depuis: int = 0):
    """SSE endpoint : émet les events de progression jusqu'à done/error/stopped.

    EventSource (navigateur) ne supporte pas les headers custom : le JWT passe
    donc en QUERY (`?token=`). S'appuyer sur le seul job_id laissait le flux
    sans AUCUNE authentification — pas d'octets du document, mais le nom du
    fichier et la progression d'autrui, et surtout la file d'événements est à
    consommateur UNIQUE : un tiers branché sur le flux VOLE les événements du
    client légitime. On répond 404 (pas 403) pour ne pas révéler l'existence
    du job. Le middleware ne journalise que le path, jamais la query : le
    token ne fuit pas dans les logs.

    Chaque événement porte son numéro (`id:`). Une reconnexion passe le
    dernier reçu en `?depuis=` et ne reçoit que la suite : rien n'est rejoué,
    rien n'est perdu. Plusieurs connexions au même job lisent chacune tout.
    """
    try:
        payload = verify_access_token(token)
        user_id = payload["sub"]
    except Exception:
        raise HTTPException(status_code=404, detail="Job introuvable.")

    job = jobs.get(job_id)
    if not job or job.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="Job introuvable.")

    async def event_stream():
        journal = job["evenements"]
        curseur = max(0, depuis)
        dernier_signe = time.monotonic()
        while True:
            try:
                # Lecture NON bloquante : la pause se fait par `asyncio.sleep`,
                # qui rend la main aux autres requêtes. Rien n'est retiré du
                # journal : les autres connexions du job lisent la même chose.
                # L'état est lu AVANT le journal : `done`, `error` et `arreter`
                # posent l'état puis ajoutent l'événement final. Un état final
                # lu ici garantit donc que tout ce qui le précède est déjà dans
                # le journal lu juste après ; aucune page n'est sautée.
                etat = job.get("state")
                nouveaux = journal.depuis(curseur)
                if not nouveaux:
                    # Le client se RECONNECTE après la fin : l'événement final
                    # est déjà derrière son curseur. On le reconstitue depuis
                    # l'état du job.
                    if etat in ("done", "error", *STATUTS_ARRET):
                        fin = ({"type": "done", "filename": job.get("result_filename")}
                               if etat == "done" else
                               {"type": "error", "message": job.get("error")}
                               if etat == "error" else
                               {"type": "stopped", "mode": etat,
                                "limite": bool(job.get("pause_limite"))})
                        yield f"data: {json.dumps(fin, ensure_ascii=False)}\n\n"
                        break
                    # Signe de vie au plus toutes les 15 s : assez pour que les
                    # intermédiaires gardent la connexion ouverte.
                    if time.monotonic() - dernier_signe >= 15:
                        dernier_signe = time.monotonic()
                        yield ": keepalive\n\n"
                    await asyncio.sleep(0.2)
                    continue

                dernier_signe = time.monotonic()
                final = False
                for numero, msg in nouveaux:
                    curseur = numero
                    data = json.dumps(msg, ensure_ascii=False)
                    yield f"id: {numero}\ndata: {data}\n\n"
                    if msg.get("type") in ("done", "error", "stopped"):
                        final = True
                        break
                if final:
                    break
            except asyncio.CancelledError:
                break

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


def _job_of(job_id: str, user: "User"):
    """Le job `job_id`, s'il appartient bien à `user`.

    Le contrôle de propriété est INDISPENSABLE : la clé d'API voyage dans le
    bundle du frontend, elle est donc publique. Sans ce garde, un `job_id`
    deviné suffisait à lire le document d'un autre compte. On répond 404 (et
    non 403) pour ne pas révéler l'existence du job.
    """
    job = jobs.get(job_id)
    if not job or job.get("user_id") != user.id:
        raise HTTPException(status_code=404, detail="Job introuvable.")
    return job


@router.post("/api/translate/{job_id}/{mode}")
async def translation_stop(job_id: str, mode: Literal["pause", "cancel"],
                           x_api_key: str = Header(None),
                           current_user: "User" = Depends(require_auth)):
    """DEMANDE de pause ou d'annulation d'une traduction, par son propriétaire.

    La réponse confirme la demande, pas l'état final. Un job encore en file
    s'arrête tout de suite ; un job en cours finit sa page (ou son lot) et
    s'arrête au point de contrôle suivant. Dans les deux cas le flux émet
    `stopped`. Les pages traduites restent débitées, le reste est rendu ; le
    document se reprend sur le cache (« Reprendre » ne débite que le reste)."""
    verify_api_key(x_api_key)
    statut = dict(zip(("pause", "cancel"), STATUTS_ARRET))[mode]
    _job_of(job_id, current_user)
    ou = jobs.demander_arret(job_id, statut)
    if ou is None:
        raise HTTPException(status_code=409,
                            detail="Traduction déjà terminée ou déjà arrêtée.")
    if ou == "en_file":
        # Aucun worker ne le tient : rien à attendre, on le consigne ici.
        await run_in_threadpool(jobs.arreter, job_id, statut)
    return {"job_id": job_id, "status": statut}


async def _droit_au_clair(job: dict, user: "User", db: AsyncSession) -> bool:
    """Ce compte peut-il lire CE job en clair ? Même règle que les routes de
    `documents` (`_may_read_clear`) : l'abonnement OU l'achat de ce document.
    Lire le seul plan refusait le clair à un compte gratuit qui venait de
    payer précisément cette traduction. Des pages libres encore à payer
    verrouillent le document, même pour un abonné."""
    doc_id = job.get("document_id")
    doc = await db.get(Document, doc_id) if doc_id else None
    if doc is None:
        return is_paid_plan(user.plan)
    return doc.user_id == user.id and _may_read_clear(user, doc)


async def _filigrane_du_job(job: dict, user: "User",
                            db: AsyncSession) -> tuple[bool, set | None]:
    """Ce job doit-il être servi filigrané, et pour quelles pages ?

    `cibles` : numéros 1-basés des pages à filigraner ; None = toutes. Même
    règle pour `/partial` et les pages de l'aperçu page à page.
    Liste d'AUTORISATION, pas de refus : un plan inconnu (valeur corrompue,
    plan retiré du barème) est traité comme non payant. Document couvert avec
    des pages libres : seules celles-ci sont filigranées."""
    from app.api.documents import pages_filigranees
    doc_id = job.get("document_id")
    doc = await db.get(Document, doc_id) if doc_id else None
    if doc is None or doc.user_id != user.id:
        return not is_paid_plan(user.plan), job.get("pages")
    return pages_filigranees(user, doc, job.get("pages"))


@router.get("/api/translate/partial/{job_id}")
@limite(LIMITE_SUIVI)
async def translation_partial(job_id: str, x_api_key: str = Header(None),
                              current_user: "User" = Depends(require_auth),
                              db: AsyncSession = Depends(get_db),
                              request: Request = None):
    """PDF PARTIEL d'un job v2 en cours : contient les pages 1..k déjà
    traduites (réécrit atomiquement après chaque page). Le client le recharge
    à chaque événement `page done` pour afficher la traduction au fil de l'eau."""
    verify_api_key(x_api_key)
    job = _job_of(job_id, current_user)
    path = job.get("partial_path")
    # Word : traduit d'un bloc, sans partiel au fil de l'eau. Une fois fini,
    # l'aperçu est la conversion PDF du résultat (filigranée plus bas).
    resultat = job.get("result_path") or ""
    if job.get("apercu_pages") and path:
        # Aperçu page à page : le partiel entier n'existe pas sur disque, il
        # est assemblé ici depuis les pages (gardé tant qu'aucune n'a changé).
        # Liste relevée AVANT l'assemblage : jamais en avance sur lui.
        pages_pretes = list(job.get("partial_pages") or [])
        from app.services.progressive_preview import partiel_du_job_borne
        data = await partiel_du_job_borne(job, pages_pretes)
        if data is None:
            raise HTTPException(status_code=202, detail="Aucune page prête pour l'instant.")
    elif ((not path or not os.path.exists(path)) and job.get("state") == "done"
            and resultat.lower().endswith(".docx") and os.path.exists(resultat)):
        from app.api.documents import _lire
        word = await run_in_threadpool(_lire, resultat)
        async with tour_conversion(word, "docx") as tour_pris:
            data = await run_in_threadpool(convert_to_pdf_bytes, word, "docx",
                                           tour_pris=tour_pris)
        pages_pretes = None
    elif not path or not os.path.exists(path):
        raise HTTPException(status_code=202, detail="Aucune page prête pour l'instant.")
    else:
        # Lue AVANT le fichier : le runner l'écrit après lui, elle ne peut donc
        # qu'être en retard sur le contenu, jamais annoncer une page absente.
        pages_pretes = job.get("partial_pages")
        # Lecture HORS de la boucle : appelé à chaque page du flux, un appel
        # bloquant ici figeait toute l'application, SSE compris.
        from app.api.documents import _lire
        data = await run_in_threadpool(_lire, path)

    # PLAN D'ESSAI : jamais le clair. On envoyait le PDF traduit tel quel et on
    # comptait sur le navigateur pour l'assombrir — mesuré : un compte `free`
    # récupérait le FICHIER (782 mots extractibles) en trois clics dans l'onglet
    # Réseau. Rastériser retire la couche texte : il ne reste que des pixels
    # filigranés, inexploitables sans OCR. Le projecteur au survol, lui, marche
    # toujours (il lui faut des pixels nets, il en a).
    # Liste d'AUTORISATION, pas de refus : un plan inconnu (valeur corrompue,
    # plan retiré du barème) est traité comme non payant. `== FREE_PLAN`
    # donnait l'inverse : tout ce qui n'était pas littéralement "free" passait.
    # Document couvert avec des pages libres : seules celles-ci sont filigranées.
    filigrane, cibles = await _filigrane_du_job(job, current_user, db)
    if filigrane:
        # Place prise avant le thread : l'attente n'en occupe aucun.
        async with memoire.rasterisation.place_async():
            data = await run_in_threadpool(rasterize_for_trial, data, cibles,
                                          portee=str(current_user.id))

    headers = {"Cache-Control": "no-store"}
    if pages_pretes is not None:
        # Pages réellement traduites DANS ce fichier (PPTX) : le client n'a
        # plus à les déduire des événements, qui peuvent se perdre.
        headers["X-Pages-Pretes"] = ",".join(map(str, pages_pretes))
    return Response(content=data, media_type="application/pdf", headers=headers)


def _dossier_pages(job: dict) -> str:
    """Dossier des pages rendues d'un aperçu page à page (convention de
    `ApercuParPage` : `<partiel>.pages/{n}.pdf`). 404 si le job n'en a pas."""
    path = job.get("partial_path")
    if not job.get("apercu_pages") or not path:
        raise HTTPException(status_code=404, detail="Aucun aperçu page à page.")
    return path + ".pages"


def _page_filigranee(pages_pretes: list[int], filigrane: bool,
                     cibles) -> list[int]:
    """Parmi les pages prêtes, celles qui seront servies filigranées."""
    if not filigrane:
        return []
    if cibles is None:
        return list(pages_pretes)
    voulues = {int(p) for p in cibles}
    return [n for n in pages_pretes if n in voulues]


@router.get("/api/translate/partial/{job_id}/pages")
@limite(LIMITE_SUIVI)
async def translation_partial_pages(job_id: str, request: Request, x_api_key: str = Header(None),
                                    current_user: "User" = Depends(require_auth),
                                    db: AsyncSession = Depends(get_db)):
    """Fiche de l'aperçu page à page : nombre de pages, format (points PDF),
    pages prêtes et, parmi elles, celles servies filigranées."""
    verify_api_key(x_api_key)
    job = _job_of(job_id, current_user)
    dossier = _dossier_pages(job)
    fiche = job["apercu_pages"]
    # Lue une seule fois : la liste peut grandir pendant la requête.
    pretes = sorted(job.get("partial_pages") or [])
    filigrane, cibles = await _filigrane_du_job(job, current_user, db)
    largeur, hauteur = fiche["taille"]
    versions = await run_in_threadpool(_versions_pages, dossier, pretes)
    # Une page sans fichier n'est pas servie : l'annoncer prête ferait
    # échouer son affichage.
    pretes = [n for n in pretes if str(n) in versions]
    corps = {"total": fiche["total"], "largeur": largeur, "hauteur": hauteur,
             "pretes": pretes, "versions": versions,
             "filigranees": _page_filigranee(pretes, filigrane, cibles)}
    if fiche.get("tailles"):
        # Pages de formats différents (PDF) : celui de chaque page.
        corps["tailles"] = fiche["tailles"]
    return JSONResponse(corps, headers={"Cache-Control": "no-store"})


def _versions_pages(dossier: str, pretes: list[int]) -> dict[str, int]:
    """Version de chaque page prête = date de dernière écriture de son fichier
    (ns) : une page refaite après coup (passe de cohérence) change de version,
    le client sait qu'il doit la recharger. Une page dont le fichier a disparu
    est ignorée. Bloquant : à appeler via `run_in_threadpool`."""
    versions = {}
    for n in pretes:
        try:
            versions[str(n)] = os.stat(os.path.join(dossier, f"{n}.pdf")).st_mtime_ns
        except OSError:
            continue
    return versions


def _filigrane_a_refaire(chemin: str) -> bool:
    """La page filigranée `{n}.wm.pdf` manque ou date d'avant la page : la
    servir demande une rastérisation. À date égale, on refait : la page a pu
    être réécrite dans la même unité de temps que son filigrane."""
    filigranee = chemin[:-len(".pdf")] + ".wm.pdf"
    try:
        return os.stat(filigranee).st_mtime_ns <= os.stat(chemin).st_mtime_ns
    except OSError:
        return True


_A_RASTERISER = object()


def _lire_page_servie(chemin: str, filigrane: bool,
                      rasteriser: bool = True) -> "bytes | None | object":
    """Octets de la page à servir ; None si elle n'existe pas. Filigranée : on
    sert `{n}.wm.pdf`, rastérisé au besoin (absent, ou plus ancien que la page).
    `rasteriser=False` : rend `_A_RASTERISER` au lieu de rastériser (l'appelant
    prend d'abord sa place de rastérisation). Bloquant : via `run_in_threadpool`."""
    from app.services.progressive_preview import ecrire_atomiquement
    if not os.path.isfile(chemin):
        return None
    if not filigrane:
        with open(chemin, "rb") as f:
            return f.read()
    filigranee = chemin[:-len(".pdf")] + ".wm.pdf"
    if _filigrane_a_refaire(chemin):
        if not rasteriser:
            return _A_RASTERISER
        with open(chemin, "rb") as f:
            brut = f.read()
        # Le fichier .wm.pdf du travail est lui-même le cache : pas de
        # cache par compte en plus.
        ecrire_atomiquement(filigranee, rasterize_for_trial(brut, None, portee=None))
    with open(filigranee, "rb") as f:
        return f.read()


@router.get("/api/translate/partial/{job_id}/pages/{n}")
@limite(LIMITE_SUIVI)
async def translation_partial_page(job_id: str, n: int, request: Request,
                                   x_api_key: str = Header(None),
                                   current_user: "User" = Depends(require_auth),
                                   db: AsyncSession = Depends(get_db)):
    """PDF d'UNE page déjà rendue d'un aperçu page à page. Plan d'essai : jamais
    le clair, la page est rastérisée et filigranée (comme `/partial`)."""
    verify_api_key(x_api_key)
    job = _job_of(job_id, current_user)
    dossier = _dossier_pages(job)
    if n not in (job.get("partial_pages") or []):
        raise HTTPException(status_code=404, detail="Page pas encore prête.")
    filigrane, cibles = await _filigrane_du_job(job, current_user, db)
    a_filigraner = n in _page_filigranee([n], filigrane, cibles)
    chemin = os.path.join(dossier, f"{n}.pdf")
    data = await run_in_threadpool(_lire_page_servie, chemin, a_filigraner, False)
    if data is _A_RASTERISER:
        # Rastérisation à faire : place prise avant le thread, comme tout
        # filigrane (sinon le défilement d'un gros deck, voisines préchargées,
        # rastérise en parallèle hors du plafond MEMOIRE_RASTER_MO).
        async with memoire.rasterisation.place_async():
            data = await run_in_threadpool(_lire_page_servie, chemin, True)
    if data is None:
        raise HTTPException(status_code=404, detail="Page introuvable.")
    return await reponse_page_pdf(request, data)


@router.get("/api/translate/result/{job_id}")
@limite(LIMITE_SUIVI)
async def translation_result(job_id: str, x_api_key: str = Header(None),
                             current_user: "User" = Depends(require_auth),
                             db: AsyncSession = Depends(get_db),
                             request: Request = None):
    """Retourne le fichier traduit une fois le job terminé.

    TÉLÉCHARGEMENT RÉSERVÉ AUX PLANS PAYANTS (décision produit). Le verrou
    n'existait que dans le frontend (bouton qui renvoyait vers la grille
    tarifaire) : un appel direct rendait le PDF complet à n'importe qui. Un
    verrou qui n'est pas appliqué par le serveur n'est pas un verrou.
    """
    verify_api_key(x_api_key)
    job = _job_of(job_id, current_user)
    if not await _droit_au_clair(job, current_user, db):
        raise HTTPException(
            status_code=402,
            detail="Cette traduction n'est pas payée. Achetez ses pages "
                   "pour la télécharger.",
        )
    if job["state"] == "error":
        raise HTTPException(status_code=500, detail="La traduction a échoué. Réessayez ou contactez le support si le problème persiste.")
    if job["state"] in STATUTS_ARRET:
        # État final : 202 ferait redemander le client sans fin. Les pages
        # déjà traduites se récupèrent depuis la bibliothèque.
        raise HTTPException(status_code=409, detail="Traduction arrêtée : retrouvez les pages déjà traduites dans votre bibliothèque.")
    if job["state"] != "done":
        raise HTTPException(status_code=202, detail="Job en cours.")
    if not job["result_path"] or not os.path.exists(job["result_path"]):
        raise HTTPException(status_code=500, detail="Fichier résultat introuvable.")

    return FileResponse(
        job["result_path"],
        media_type="application/octet-stream",
        filename=job["result_filename"],
    )
