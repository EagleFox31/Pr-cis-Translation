"""Execution d'une traduction, de bout en bout.

TROIS CHEMINS, UN SEUL PRINCIPE
-------------------------------
  * `run_pdf_v2_job`        -- PDF : moteur v2 PROGRESSIF, page par page. Le
    PDF partiel grandit au fil des pages et le client l'affiche sans attendre
    la fin.
  * `run_pptx_progressive_job` -- PPTX : meme idee, diapositive par
    diapositive, plus une passe de coherence terminologique sur le document
    entier.
  * `run_translation_job`   -- DOCX et repli : extraction, traduction,
    reinjection en un bloc.

Tous tournent dans un THREAD worker, jamais dans la boucle asyncio : leur
travail est bloquant (reseau, LibreOffice, rendu) et le tenir dans la boucle
figerait toute l'application, flux SSE compris.

Aucun d'eux ne touche a FastAPI. Ils recoivent des chemins et un identifiant de
job, et publient leur avancement par `jobs.emit`. C'est ce qui les rend
appelables depuis un script ou un test sans monter de serveur.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import contextlib
import shutil
import tempfile
import threading
import uuid

import fitz


import engines
from app.config import logger, note
from app.core.files import taille_source
from app.services import extension as ext_service
from app.services import avis_document, images_document, ocr, ocr_file, ocr_pages, render_cache
from engines import runtags
from app.services.jobs import ArretDemande, _dans_une_boucle_jetable, jobs
from app.services.ocr_v2 import ppocr
from app.services.office import convert_to_pdf_bytes
from app.services.progressive_preview import (ApercuParPage,
                                              ProgressivePreview,
                                              ecrire_atomiquement,
                                              taille_diapositive)
from engines.translation_ai import TranslatorAI
from engines.pdf import stream as pdf_v2_stream

# Le moteur de traduction par IA : une instance suffit, elle est sans etat
# mutable partage (le client OpenAI est thread-safe).
try:
    ai_translator = TranslatorAI()
    ai_active = True
except Exception as _e:                          # pragma: no cover
    ai_translator = None
    ai_active = False
    note(logging.WARNING, f"IA non initialisée : {_e}")

pptx_available = engines.supports("pptx")

# Le registre SIGNALE un format manquant, il ne le journalise pas : c'est ici,
# dans la couche applicative, qu'on sait a qui le dire.
for _fmt, _raison in engines.INDISPONIBLES.items():
    note(logging.WARNING, f"{_fmt.upper()} indisponible : {_raison}")


def dossier_images(translation_path: str) -> str:
    return os.path.join(os.path.dirname(translation_path), "images")


def _images_du_travail(job_id: str | None, file_bytes: bytes, ext: str, langue: str,
                       translation_path: str, pages=None, reste=None, avance: int = 3,
                       persister: bool = True):
    """Images à texte traduites avec leur page, sans débit en plus ;
    None si le format ne s'y prête pas. `pages` : pages permises."""
    if ext not in images_document.IMAGES_PROPOSABLES:
        return None
    arret = (lambda: jobs.verifier_arret(job_id)) if job_id else None
    return images_document.ImagesDuTravail(
        file_bytes, ext, lambda t: ext_service.traduire_textes(t, langue),
        dossier_images(translation_path), translation_path, langue=langue,
        pages=pages, avance=avance, reste=reste, arret=arret, persister=persister)


def _avis(job_id: str, translation_path: str | None, type_: str, donnees: dict) -> None:
    """Message pour l'utilisateur : envoyé à l'écran ouvert ET gardé avec le
    document, pour le retrouver en revenant plus tard (avis_document)."""
    avis_document.ajouter(translation_path, type_, donnees)
    jobs.emit(job_id, type_, donnees)


def _signaler_objets(job_id: str, non_traites: list[dict] | None = None,
                     extraction_path: str | None = None,
                     translation_path: str | None = None) -> None:
    """Compte rendu client (D6) : objets incorporés laissés en langue
    d'origine (liés, Visio, échecs…) ou dont l'image n'a pu être refaite. Lus
    sur l'extraction quand la liste n'est pas fournie. Au mieux : un rapport
    illisible ne signale rien ; un flux coupé perd l'événement (limite
    acceptée, option A de l'étude)."""
    if non_traites is None and extraction_path:
        try:
            with open(extraction_path, encoding="utf-8") as f:
                non_traites = (json.load(f).get("objets_rapport") or {}).get("non_traites")
        except (OSError, ValueError, AttributeError):
            non_traites = None
    if not isinstance(non_traites, list):
        return
    liste = [{"cible": o.get("cible"), "raison": o.get("raison")}
             for o in non_traites if isinstance(o, dict)]
    if liste:
        _avis(job_id, translation_path, "objets", {"non_traites": liste})
    else:
        avis_document.retirer(translation_path, "objets")


def _poser_images_fichier(chemin: str, table: dict[str, bytes]) -> None:
    """Remplace dans le fichier Office `chemin` les parties de `table`.
    Best-effort : en cas d'échec, le fichier garde ses images d'origine."""
    if not table:
        return
    try:
        with open(chemin, "rb") as f:
            brut = f.read()
        pose = images_document.poser_office(brut, table)
        if pose is not brut:
            ecrire_atomiquement(chemin, pose)
    except Exception as e:
        logger.warning("Images non posées dans %s : %s", os.path.basename(chemin), e)


def run_translation_job(
    job_id: str, file_bytes: bytes, filename: str, ext: str,
    target_lang: str, format_opts: dict,
    job_dir: str, lang_dir: str, original_path: str,
    extraction_path: str, translated_path: str,
    output_path: str, output_filename: str,
    model: str, max_tokens: int, pages_set=None, debug: bool = False,
    images: bool = False, user_id: str | None = None,
):
    """Exécute toute la pipeline dans un thread de fond et émet des events SSE.

    `translated_path` (translated.json) est la traduction PERSISTANTE ; le rendu
    `output_path` est transitoire. Un document déjà traduit relit ce JSON et se
    contente de ré-injecter (aucun appel DeepSeek)."""
    # Moteur PPTX PROPRE à ce job : son dossier temporaire ne doit être partagé
    # avec aucun autre traitement (cf. PPTXTranslatorEngine).
    pptx_eng = engines.new_engine("pptx") if ext == "pptx" else None
    travail = None
    try:
        jobs.emit(job_id, "progress", {"step": "start", "message": "Démarrage du job...", "page": 0, "total": None})

        # 2. Sauvegarde de l'original
        _sauver_original(original_path, file_bytes)

        # Images à texte (option `images=1`) : traduites avant le texte, posées
        # dans le fichier final.
        if images and ext == "docx":
            # Le document part d'un bloc, une fois toutes ses images traduites.
            travail = _images_du_travail(job_id, file_bytes, ext, target_lang,
                                         translated_path)
            travail.demander([1])

        # 3. Extraction
        if not os.path.exists(extraction_path):
            cb_extract = jobs.progress_callback(job_id, "extract")
            jobs.emit(job_id, "progress", {"step": "extract", "message": "Extraction du texte...", "page": 0, "total": None})
            extraction = None
            if ext == "docx":
                filters = {"paragraphs": True, "tables": True, "headers_footers": True, "text_boxes": True, "smartarts": True}
                extraction, _ = engines.new_engine("docx").extract_text(original_path, extraction_path, filters=filters, progress_callback=cb_extract)
            elif ext == "pptx" and pptx_eng:
                filters = {"shapes": True, "smartarts": True, "tables": True, "connectors": True}
                extraction, _ = pptx_eng.extract_text(original_path, extraction_path, filters=filters, progress_callback=cb_extract, pages=pages_set)
            elif ext == "xlsx":
                # Le moteur XLSX était ENREGISTRÉ et l'extension ACCEPTÉE à
                # l'envoi, mais aucune branche ne l'appelait : tout classeur
                # échouait ici sur « Type de fichier .xlsx non supporté ». Le
                # moteur passait ses 29 contrôles sans jamais servir.
                #
                # Pas de `filters` : un classeur n'a pas de sections à cocher
                # (en-têtes, zones de texte, SmartArts). Ce que le moteur sait
                # lire, il le lit ; ce qu'il ne sait pas encore lire est déclaré
                # dans `workbook.non_traite` (cf. `_PARTIES`).
                extraction, _ = engines.new_engine("xlsx").extract_text(
                    original_path, extraction_path,
                    progress_callback=cb_extract)
            else:
                raise ValueError(f"Type de fichier .{ext} non supporté.")
            if not extraction:
                if os.path.exists(extraction_path):
                    os.remove(extraction_path)
                raise ValueError("Échec de l'extraction du texte.")
        else:
            jobs.emit(job_id, "progress", {"step": "extract", "message": "Extraction : cache utilisé.", "page": 0, "total": None})
        if ext != "pdf":
            _signaler_objets(job_id, extraction_path=extraction_path,
                             translation_path=translated_path)

        # 4. Traduction IA — ou IDENTITÉ en mode structure/debug
        if debug:
            # Aucune traduction : translated_text = texte d'origine, comme
            # test_extract_inject.py. Le rendu (étape 5) ajoute les bordures.
            if not os.path.exists(translated_path):
                jobs.emit(job_id, "progress", {"step": "translate", "message": "Mode structure : copie identité (sans traduction).", "page": 0, "total": None})
                with open(extraction_path, "r", encoding="utf-8") as f:
                    _ext = json.load(f)
                for _pg in _ext.get("pages", []):
                    for _b in _pg.get("text_blocks", []):
                        _b["translated_text"] = _b.get("text", "")
                with open(translated_path, "w", encoding="utf-8") as f:
                    json.dump(_ext, f, ensure_ascii=False)
            else:
                jobs.emit(job_id, "progress", {"step": "translate", "message": "Mode structure : cache utilisé.", "page": 0, "total": None})
        elif not os.path.exists(translated_path):
            if not ai_active:
                raise ValueError("Le traducteur IA n'est pas disponible.")
            cb_translate = jobs.progress_callback(job_id, "translate")
            jobs.emit(job_id, "progress", {"step": "translate", "message": "Traduction IA en cours...", "page": 0, "total": None})
            success, result = ai_translator.translate_json(extraction_path, target_lang=target_lang, progress_callback=cb_translate, model=model, max_tokens=max_tokens,
                                                           should_stop=lambda: bool(jobs.arret_demande(job_id)))
            if not success:
                # Échec par arrêt demandé : pause/annulation, pas une erreur. Un
                # travail ARRIVÉ au bout est gardé même si l'arrêt est tombé après.
                jobs.verifier_arret(job_id)
                raise ValueError(f"Traduction échouée : {result}")
            if os.path.exists(result) and os.path.abspath(result) != os.path.abspath(translated_path):
                shutil.move(result, translated_path)
        else:
            jobs.emit(job_id, "progress", {"step": "translate", "message": "Traduction : cache utilisé.", "page": 0, "total": None})

        # 5. Injection / génération (DOCX/PPTX — le PDF passe par le moteur v2).
        jobs.emit(job_id, "progress", {"step": "inject", "message": "Génération du document traduit...", "page": 0, "total": None})
        if ext == "docx":
            moteur_injection = engines.new_engine("docx")
            inj_ok, inj_msg = moteur_injection.inject_translation(original_path, translated_path, output_path, format_options=format_opts)
        elif ext == "pptx" and pptx_eng:
            moteur_injection = pptx_eng
            inj_ok, inj_msg = pptx_eng.inject_translation(original_path, translated_path, output_path, format_options=format_opts)
            if inj_ok:
                pptm_auto_path = output_path[:-5] + "_autorefresh.pptm" if output_path.endswith(".pptx") else output_path + "_autorefresh.pptm"
                pptx_eng.generate_autorefresh_pptm(output_path, pptm_auto_path)
        elif ext == "xlsx":
            # Instance NEUVE, comme partout ailleurs : tout l'état du moteur
            # tient dans son dossier temporaire, et deux opérations qui le
            # partagent écrivent dans les mêmes fichiers (cf. engines/CONTEXTE).
            # Ce n'est PAS le moteur qui a servi à l'extraction : celui-là a
            # déjà nettoyé son dossier.
            moteur_injection = engines.new_engine("xlsx")
            inj_ok, inj_msg = moteur_injection.inject_translation(
                original_path, translated_path, output_path,
                format_options=format_opts)
        else:
            raise ValueError("Type de fichier non supporté pour la génération.")

        if not inj_ok:
            if os.path.exists(output_path):
                os.remove(output_path)
            raise ValueError(f"Injection échouée : {inj_msg}")
        _signaler_objets(job_id, moteur_injection.objets_restes,
                         translation_path=translated_path)

        if not os.path.exists(output_path):
            raise ValueError("Le fichier traduit est introuvable après génération.")

        _poser_images_fichier(output_path, travail.attendre_tout() if travail else {})
        jobs.done(job_id, output_path, output_filename,
                  translation_path=translated_path)

    except Exception as e:
        logger.error(f"Job {job_id} failed: {e}")
        jobs.error(job_id, "La traduction a rencontré une erreur. Réessayez ou contactez le support.")
    finally:
        if travail is not None:
            travail.fermer()


def run_xlsx_progressive_job(
    job_id: str, file_bytes: bytes, original_path: str,
    output_path: str, output_filename: str, partial_path: str,
    translation_path: str, target_lang: str,
    model: str = None, max_tokens: int = None, debug: bool = False,
    images: bool = False, user_id: str | None = None,
):
    """Pipeline XLSX PROGRESSIF : l'aperçu se remplit FEUILLE PAR FEUILLE.

    LE FLUX, COMME LE PDF ET LE PPTX
    --------------------------------
    1. SOCLE — le classeur d'ORIGINE, converti une fois. L'utilisateur voit
       tout le document en langue source dès la première seconde.
    2. GREFFE — chaque feuille dont le texte est traduit est convertie SEULE,
       et sa page remplace celle du socle.

    CE QUI DIFFÈRE D'UN DIAPORAMA, ET POURQUOI ÇA CHANGE LE DÉCOUPAGE
    -----------------------------------------------------------------
    Une diapositive est autonome : on peut l'extraire, la traduire, l'injecter.
    Une feuille ne l'est pas. Excel déduplique le texte de TOUT le classeur
    dans `sharedStrings.xml`, et une même chaîne peut servir dix feuilles :
    aucune ne peut la revendiquer, et la traduire « pour la feuille 3 » n'a
    aucun sens.

    On ne découpe donc PAS la traduction par feuille. Le classeur est traduit
    d'un bloc — c'est de toute façon le seul découpage honnête — et c'est
    l'AFFICHAGE qui est progressif : dès que la traduction est réinjectée, on
    convertit les feuilles une à une. L'utilisateur voit son classeur se
    remplir, ce qui est exactement ce qu'on lui promet.

    Le rattachement d'une chaîne à ses feuilles se reconstruit dans l'autre
    sens (`chaines_par_feuille`) : on lit chaque feuille et on note les index
    qu'elle cite.
    """
    eng = engines.new_engine("xlsx")
    try:
        _sauver_original(original_path, file_bytes)

        jobs.emit(job_id, "progress", {"step": "start",
                                       "message": "Démarrage du job...",
                                       "page": 0, "total": None})

        # Images à texte (option `images=1`) : posées dans chaque aperçu de
        # feuille comme dans le classeur final. Le socle reste l'original.
        # Excel reste hors des images traduites avec la page : seule une table
        # déjà présente est posée.
        table_images = images_document.charger_table(translation_path) if images else {}

        def _extraire_feuilles(chemin, pages):
            eng.build_partial_xlsx(chemin, only_sheets={n - 1 for n in pages})
            _poser_images_fichier(chemin, table_images)

        # ── Le SOCLE, tout de suite ───────────────────────────────────────
        # Mis en cache par CONTENU : retraduire le même classeur dans une autre
        # langue ne le reconvertit pas.
        # DEUX CONVENTIONS D'INDEX SE RENCONTRENT ICI, et les confondre décale
        # tout l'aperçu d'un cran : `ProgressivePreview` raisonne en NUMÉROS DE
        # PAGE 1-basés (c'est ce que voit le lecteur de PDF), `feuilles()` en
        # INDEX 0-basés (c'est ce que voit le format). La conversion se fait à
        # cet unique endroit — la frontière entre les deux mondes.
        apercu = ProgressivePreview(
            extraire=_extraire_feuilles,
            convertir=lambda octets: convert_to_pdf_bytes(octets, "xlsx",
                                                          use_cache=False),
            extension="xlsx",
        )

        def _poser_socle():
            with open(original_path, "rb") as f:
                brut = f.read()
            pdf = convert_to_pdf_bytes(brut, "xlsx", use_cache=True)
            ecrire_atomiquement(partial_path, apercu.poser_socle(pdf))

        try:
            _poser_socle()
        except Exception as e:
            # Best-effort : sans socle, l'aperçu est manqué mais la traduction
            # continue. C'est la règle de tous les moteurs progressifs.
            note(logging.WARNING, f"XLSX {job_id} : socle manqué ({e})")

        # ── Extraction (classeur ENTIER : cf. l'en-tête) ──────────────────
        extraction_path = os.path.join(os.path.dirname(translation_path),
                                       "extraction_xlsx.json")
        jobs.emit(job_id, "progress", {"step": "extract",
                                       "message": "Extraction du texte...",
                                       "page": 0, "total": None})
        if not os.path.exists(extraction_path):
            eng.extract_text(original_path, extraction_path,
                             progress_callback=jobs.progress_callback(
                                 job_id, "extract"))
        _signaler_objets(job_id, extraction_path=extraction_path,
                         translation_path=translation_path)

        # La carte feuille -> chaînes, et l'ordre d'affichage des onglets. Les
        # deux se lisent sur le dossier de travail ouvert par l'extraction.
        eng._ouvrir(original_path)
        feuilles = eng.feuilles()
        carte = eng.chaines_par_feuille()
        total = len(feuilles)
        jobs.emit(job_id, "progress", {"step": "extract",
                                       "message": f"{total} feuille(s).",
                                       "page": 0, "total": total})

        # ── Traduction ────────────────────────────────────────────────────
        if debug:
            with open(extraction_path, encoding="utf-8") as f:
                donnees = json.load(f)
            for el in donnees.get("workbook", {}).get("elements", []):
                el["translated_text"] = el.get("text", "")
            for el in donnees.get("objets", []):
                el["translated_text"] = el.get("text", "")
            with open(translation_path, "w", encoding="utf-8") as f:
                json.dump(donnees, f, ensure_ascii=False)
        elif not os.path.exists(translation_path):
            if not ai_active:
                raise ValueError("Le traducteur IA n'est pas disponible.")
            jobs.emit(job_id, "progress",
                      {"step": "translate", "message": "Traduction IA en cours...",
                       "page": 0, "total": total})
            ok, res = ai_translator.translate_json(
                extraction_path, target_lang=target_lang,
                progress_callback=jobs.progress_callback(job_id, "translate"),
                model=model, max_tokens=max_tokens,
                should_stop=lambda: bool(jobs.arret_demande(job_id)))
            if not ok:
                # Échec par arrêt demandé : pause/annulation, pas une erreur. Un
                # travail ARRIVÉ au bout est gardé même si l'arrêt est tombé après.
                jobs.verifier_arret(job_id)
                raise ValueError(f"Traduction échouée : {res}")
            if os.path.exists(res) and os.path.abspath(res) != os.path.abspath(
                    translation_path):
                shutil.move(res, translation_path)

        with open(translation_path, encoding="utf-8") as f:
            traduit = json.load(f)
        traductions = {
            el["id"]: (el.get("translated_text") or el.get("text", ""))
            for el in traduit.get("workbook", {}).get("elements", [])
        }
        # Objets incorporés (Excel, Word, PowerPoint) : traduits à part, une fois
        # le classeur final écrit. `traductions` reste celle du classeur seul.
        traductions_objets = {
            el["id"]: (el.get("translated_text") or el.get("text", ""))
            for el in traduit.get("objets", [])
        }
        if not traductions and not traductions_objets:
            raise ValueError("Aucun texte traduit à réinjecter.")

        # ── Réinjection, puis GREFFE feuille par feuille ──────────────────
        eng.injecter_partiel(traductions)

        # UNE FEUILLE NE FAIT PAS TOUJOURS UNE PAGE, et c'est la limite connue
        # de cette greffe. Une feuille longue s'imprime sur dix pages ; le
        # socle en compte alors dix, quand `feuilles()` n'en annonce qu'une.
        # `greffer` refuse justement de deviner : il lève dès que le nombre de
        # pages rendues ne correspond pas au nombre demandé, plutôt que
        # d'afficher la traduction d'une feuille en face d'une autre.
        #
        # On ne greffe donc feuille par feuille que si les deux comptes
        # coïncident. Sinon on saute la greffe progressive : l'utilisateur
        # garde le socle en langue source jusqu'au document final, ce qui est
        # honnête, là où une greffe décalée serait un mensonge visible.
        greffable = (apercu.pret and apercu.pages_socle == total)
        if not greffable and apercu.pret:
            note(logging.INFO,
                 f"XLSX {job_id} : {apercu.pages_socle} page(s) pour {total} "
                 f"feuille(s) — aperçu progressif désactivé pour ce classeur")

        for f in feuilles:
            idx = f["index"]
            if greffable:
                try:
                    ecrire_atomiquement(partial_path, apercu.greffer([idx + 1]))
                except Exception as e:
                    # Un échec de rendu n'interrompt JAMAIS la traduction : la
                    # feuille reste correcte dans le fichier final, seul son
                    # aperçu progressif est manqué et le socle continue de la
                    # montrer en langue source.
                    note(logging.WARNING,
                         f"XLSX {job_id} : aperçu feuille {idx} manqué ({e})")
            jobs.emit(job_id, "progress",
                      {"step": "render",
                       "message": f"Feuille « {f['nom']} » traduite.",
                       "page": idx + 1, "total": total})
            _ = carte.get(idx)      # rattachement disponible pour l'aval

        # ── Le classeur final ─────────────────────────────────────────────
        eng.build_partial_xlsx(output_path, only_sheets=None)
        if not os.path.exists(output_path):
            raise ValueError("Le fichier traduit est introuvable après génération.")
        eng.injecter_objets(output_path, traductions_objets)
        _signaler_objets(job_id, eng.objets_restes,
                         translation_path=translation_path)

        _poser_images_fichier(output_path, table_images)
        jobs.done(job_id, output_path, output_filename,
                  translation_path=translation_path)

    except Exception as e:
        logger.error(f"Job XLSX {job_id} failed: {e}")
        jobs.error(job_id, "La traduction a rencontré une erreur. "
                           "Réessayez ou contactez le support.")
    finally:
        eng._nettoyer()


def _elements_de(slide_data: dict):
    """Tous les fragments traduisibles d'une slide, à plat.

    Le même parcours était recopié à chaque usage (construction de la carte de
    réinjection, mode debug, contrôles) : cinq copies à tenir d'accord, et une
    famille oubliée quelque part passait inaperçue.
    """
    yield from slide_data.get("text_elements", [])
    for groupe in ("diagram_elements", "chart_elements", "layout_elements",
                   "master_elements"):
        for bloc in slide_data.get(groupe, []):
            yield from bloc.get("text_elements", [])
    yield from slide_data.get("excel_elements", [])


def _textes_diapositives(pptx_eng) -> list[str]:
    """Texte brut de chaque diapositive, dans l'ordre, lu dans le XML déjà
    décompressé : de quoi écrire la fiche du document sans extraire chaque
    diapositive à l'avance.

    L'ordre est celui de `presentation.xml` (`sldIdLst`), pas celui des noms
    `slideN.xml` : une diapositive déplacée garde son nom, et la fiche lirait
    le document dans le désordre. Le nom ne sert que de repli."""
    import html
    import re
    ppt = pptx_eng._get_temp_dir() / "ppt"
    dossier = ppt / "slides"
    fichiers = []
    try:
        rels = (ppt / "_rels" / "presentation.xml.rels").read_text(encoding="utf-8")
        cibles = {}
        for rel in re.findall(r"<Relationship\b[^>]*>", rels):
            rid = re.search(r'\bId="([^"]+)"', rel)
            cible = re.search(r'\bTarget="([^"]+)"', rel)
            if rid and cible:
                cibles[rid.group(1)] = cible.group(1)
        pres = (ppt / "presentation.xml").read_text(encoding="utf-8")
        liste = re.search(r"<p:sldIdLst\b.*?</p:sldIdLst>", pres, re.S)
        for rid in re.findall(r'<p:sldId\b[^>]*\br:id="([^"]+)"',
                              liste.group(0) if liste else ""):
            f = dossier / cibles.get(rid, "").rsplit("/", 1)[-1]
            if f.suffix == ".xml" and f.is_file():
                fichiers.append(f)
    except OSError:
        fichiers = []
    if not fichiers:
        fichiers = sorted(dossier.glob("slide*.xml"),
                          key=lambda f: int(re.sub(r"\D", "", f.stem) or 0))
    return [html.unescape(" ".join(re.findall(r"<a:t>([^<]*)</a:t>",
                                              f.read_text(encoding="utf-8"))))
            for f in fichiers]


def _sauver_original(original_path: str, file_bytes: "bytes | str",
                     taille: int | None = None) -> None:
    """Pose l'original du job, sans jamais en laisser un incomplet.

    Il n'était écrit que s'il n'existait pas : écrit disque plein, il restait à
    0 octet, et chaque relance retombait sur ce fichier vide au lieu de le
    réécrire — le document devenait irrécupérable. Le dossier du job est nommé
    par l'empreinte des octets : à taille égale, le contenu est le même.
    `file_bytes` : le contenu, ou le chemin du dépôt (copié sans être chargé).
    `taille` : celle de la source, si déjà connue ; le dépôt n'est alors relu
    que s'il faut vraiment le copier (purgé depuis, il ne manque qu'à ce moment).
    """
    try:
        actuelle = os.path.getsize(original_path)
    except OSError:
        actuelle = 0
    voulu = taille_source(file_bytes) if taille is None else taille
    if actuelle and (not voulu or actuelle == voulu):
        return                  # déjà complet (ou rien de neuf pour le remplacer)
    if not voulu:
        raise ValueError("Fichier source vide : il doit être renvoyé.")
    ecrire_atomiquement(original_path, file_bytes)


def _original_complet(original_path: str, taille: int) -> bool:
    try:
        return taille > 0 and os.path.getsize(original_path) == taille
    except OSError:
        return False


def _preparer_original(original_path: str, file_bytes: "bytes | str",
                       taille: int | None = None) -> str | None:
    """Écrit l'original dans un brouillon, AVANT le verrou du compte.

    Écrire 100 Mo sous le verrou faisait attendre toutes les autres demandes du
    même compte. Le brouillon vit à la racine du magasin, hors des dossiers de
    job : le ménage ne purge que ces dossiers, et un brouillon n'est cité par
    aucun document. Rend None si l'original est déjà complet (rien à écrire).

    Donné par le chemin du dépôt, le brouillon en est un lien dur (aucune
    copie ; le dépôt reste réutilisable, aucun des deux n'est jamais réécrit
    sur place), ou à défaut une copie disque à disque.
    """
    if taille is None:
        taille = taille_source(file_bytes)
    if not taille or _original_complet(original_path, taille):
        return None
    job_dir = os.path.dirname(original_path)
    magasin = os.path.dirname(job_dir)
    os.makedirs(magasin, exist_ok=True)
    brouillon = os.path.join(
        magasin, f"{os.path.basename(job_dir)}.{uuid.uuid4().hex}.part")
    if isinstance(file_bytes, str):
        try:
            os.link(file_bytes, brouillon)
        except FileNotFoundError:
            raise                           # dépôt purgé : rien à copier
        except OSError:
            try:
                shutil.copyfile(file_bytes, brouillon)
            except BaseException:
                # Copie interrompue (disque plein) : pas encore inscrit pour le
                # ménage de fin de requête, le brouillon partiel est effacé ici.
                with contextlib.suppress(OSError):
                    os.remove(brouillon)
                raise
        else:
            # Le lien garde la date du dépôt : daté de maintenant, il n'a pas
            # l'air d'un brouillon abandonné pour le ménage (délai d'une heure).
            with contextlib.suppress(OSError):
                os.utime(brouillon)
        return brouillon
    with open(brouillon, "wb") as f:
        f.write(file_bytes)
    return brouillon


def _poser_original(original_path: str, file_bytes: "bytes | str", brouillon: str | None,
                    taille: int | None = None) -> None:
    """Sous le verrou : un renommage du brouillon au lieu d'une écriture complète.

    Brouillon absent ou renommage refusé (fichier ouvert sous Windows) :
    l'écriture complète d'avant, qui sait attendre et ne laisse jamais
    d'original incomplet.
    """
    # Une purge concurrente a pu effacer le dossier du job (encore cité par
    # aucun document) : il est recréé avant de poser l'original.
    os.makedirs(os.path.dirname(original_path), exist_ok=True)
    if taille is None:
        taille = taille_source(file_bytes)
    if (brouillon and not _original_complet(original_path, taille)
            and os.path.exists(brouillon)):
        try:
            os.replace(brouillon, original_path)
            return
        except OSError:
            pass
    _sauver_original(original_path, file_bytes, taille)


# ── Reprise PPTX : chaque diapositive traduite est gardée dès qu'elle est finie ─
#
# Les traductions ne vivaient qu'en mémoire jusqu'à la fin du job : un échec à
# la 25e diapositive sur 26 (disque plein, fournisseur coupé) jetait les 24
# déjà payées, et la relance repartait de zéro. Le fichier de reprise vit à
# côté de la traduction finale, sous un autre nom pour ne jamais passer pour
# elle, et disparaît quand celle-ci est écrite.

def _chemin_reprise(translation_path: str) -> str:
    dossier, nom = os.path.split(translation_path)
    return os.path.join(dossier, "reprise_" + nom)


def _lire_reprise(chemin: str) -> dict[int, dict]:
    """Diapositives déjà traduites par un essai précédent ({} si rien d'utilisable)."""
    try:
        with open(chemin, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {int(k): v for k, v in data["slides"].items() if isinstance(v, dict)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _ecrire_reprise(chemin: str, slides: dict[int, dict]) -> None:
    """Best-effort : ne pas pouvoir garder la reprise n'arrête pas la traduction."""
    try:
        donnees = json.dumps({"slides": {str(k): v for k, v in slides.items()}},
                             ensure_ascii=False).encode("utf-8")
        ecrire_atomiquement(chemin, donnees)
    except OSError as e:
        logger.warning("Reprise PPTX non enregistrée : %s", e)


def _fragments_repris(slides: dict[int, dict]) -> dict[str, dict]:
    """Fragments d'un essai précédent, par id, TOUTES diapositives confondues.

    Pas diapositive par diapositive : un gabarit (slideLayout) est extrait une
    seule fois par document, par la première diapositive qui y arrive — et les
    diapositives se traitent en parallèle. D'un essai à l'autre, ce n'est donc
    pas forcément la même qui le porte ; ses id, eux, sont stables.
    """
    return {el.get("id"): el for sd in slides.values() for el in _elements_de(sd)}


def _memoriser(memo: dict[str, str], slide_data: dict) -> None:
    """Retient, par TEXTE SOURCE balisé, la traduction de chaque fragment.

    Le premier rendu gagne : un pied de page, un titre de section ou une
    étiquette répétés d'une diapositive à l'autre reçoivent alors la MÊME
    traduction au lieu d'une variante par diapositive, et ne coûtent qu'un
    appel. Le balisage fait partie de la clé : deux fragments au même texte
    mais aux runs découpés autrement ne sont pas interchangeables.
    """
    for el in _elements_de(slide_data):
        src, out = el.get("text"), el.get("translated_text")
        if src and out and any(c.isalpha() for c in src):
            memo.setdefault(src, out)


def _reprendre_slide(slide_data: dict, connus: dict[str, dict],
                     par_texte: dict[str, str] | None = None) -> dict | None:
    """Reporte sur `slide_data` les traductions d'un essai précédent.

    Un fragment n'est repris que si son id ET son texte source sont les mêmes.
    Renvoie ce qu'il reste à traduire : `slide_data` lui-même si rien n'est
    repris, une copie réduite aux seuls fragments inconnus sinon, et None si
    tout est repris. PAR FRAGMENT et non par diapositive : le gabarit qu'une
    diapositive en échec avait pris n'est pas dans la reprise, et exiger une
    diapositive complète faisait retraduire celle qui le prend à la relance.

    `par_texte` : traductions déjà obtenues DANS CE DOCUMENT, par texte source
    (cf. `_memoriser`). Un fragment identique à un autre déjà traduit en
    reprend la traduction.
    """
    reste = set()
    for el in _elements_de(slide_data):
        old = connus.get(el.get("id"))
        if old is not None and old.get("text") == el.get("text"):
            el["translated_text"] = old.get("translated_text")
        elif par_texte and el.get("text") in par_texte:
            el["translated_text"] = par_texte[el.get("text")]
        else:
            reste.add(el.get("id"))
    if not reste:
        return None
    if len(reste) == sum(1 for _ in _elements_de(slide_data)):
        return slide_data
    copie = copy.deepcopy(slide_data)
    for cle in ("text_elements", "excel_elements"):
        copie[cle] = [el for el in copie.get(cle, []) if el.get("id") in reste]
    for groupe in ("diagram_elements", "chart_elements", "layout_elements",
                   "master_elements"):
        blocs = []
        for bloc in copie.get(groupe, []):
            bloc["text_elements"] = [el for el in bloc.get("text_elements", [])
                                     if el.get("id") in reste]
            if bloc["text_elements"]:
                blocs.append(bloc)
        copie[groupe] = blocs
    return copie


# ── Cohérence terminologique du DOCUMENT ─────────────────────────────────────
#
# Un même mot source doit recevoir la même traduction d'un bout à l'autre d'un
# document. Le modèle traduit slide par slide et n'a aucune mémoire d'une slide
# à l'autre : il a rendu « Gerbeur » par « Stacker » quinze fois, et l'a laissé
# en français une seizième (mesuré, slide 17). Aucune règle de FORME ne peut
# l'attraper — le fragment est parfaitement bien balisé.
#
# La preuve vient du document lui-même (cf. runtags.termes_incoherents), jamais
# d'une liste de termes. Reste que les COGNATS (« motivation », « progression »)
# y ressemblent à s'y méprendre : la consigne ci-dessous est donc écrite pour
# qu'un cognat reste INCHANGÉ sans dommage, et pour que la reprise ne touche
# QUE le terme — pas le reste d'une phrase déjà correcte.

_CONSIGNE_COHERENCE = runtags.CONSIGNE_COHERENCE


_BALISES_RUN = re.compile(r"\[\[/?\d+\]\]")
_CONSIGNE_COMPACTE = (
    "La traduction précédente ne tient pas dans sa zone de la diapositive : "
    "« {precedente} ». Retraduis le texte source en MAXIMUM {budget} caractères "
    "(hors balises), par REFORMULATION uniquement : AUCUNE abréviation, AUCUN "
    "sigle absent du texte source, ne rien omettre d'essentiel. Garde les mêmes "
    "balises [[n]]…[[/n]].")


def _compacter_slide(pptx_eng, slide_num: int, slide_data: dict,
                     target_lang: str, progress_cb=None, fiche: str = "") -> int:
    """Texte qui déborde de sa zone PLUS que l'original : on redemande une
    traduction plus courte (même règle que le moteur PDF), avant que l'injection
    ne réduise la police en dernier recours. Renvoie le nombre de fragments
    raccourcis. Best-effort : toute erreur garde la traduction telle quelle."""
    try:
        ratios = pptx_eng.debordements(slide_num, {
            el["id"]: (el.get("translated_text") or el["text"])
            for el in _elements_de(slide_data)})
    except Exception:
        return 0
    if not ratios:
        return 0
    copies, origines = [], []
    for el in _elements_de(slide_data):
        ratio, cur = ratios.get(el.get("id")), el.get("translated_text")
        if ratio is None or not cur:
            continue
        lg_src = len(runtags.sans_balises(el["text"]))
        lg_cur = len(runtags.sans_balises(cur))
        budget = max(int(0.92 * lg_src), int(lg_cur * ratio))
        if lg_cur <= budget:
            continue
        copies.append({**el, "consigne": _CONSIGNE_COMPACTE.format(
            precedente=cur, budget=budget)})
        origines.append(el)
    if not copies:
        return 0
    try:
        ai_translator._translate_batch(copies, target_lang, progress_cb, passes=0,
                                       cadre={"fiche": fiche} if fiche else None)
    except Exception:
        return 0
    n = 0
    for el, c in zip(origines, copies):
        avant, apres = el["translated_text"], c.get("translated_text") or ""
        if (apres.strip()
                and len(runtags.sans_balises(apres)) < len(runtags.sans_balises(avant))
                and sorted(_BALISES_RUN.findall(apres))
                == sorted(_BALISES_RUN.findall(avant))):
            el["translated_text"] = apres
            n += 1
    return n


def _coherence_document(slides_traduites: dict, pptx_eng, target_lang: str,
                        progress_cb=None, fiche: str = "") -> tuple[int, list[int]]:
    """Reprend les fragments qui laissent en langue source un terme que le
    document traduit ailleurs. Renvoie le nombre de fragments repris et les
    diapositives modifiées (triées), pour redessiner leur aperçu et le dire.

    `fiche` : celle qui a servi aux diapositives. Sans elle, les fragments
    repris, isolés de leur page, perdraient le vocabulaire du document.

    Best-effort : toute erreur laisse la traduction en l'état. Une passe de
    confort ne doit jamais faire échouer un travail déjà abouti.
    """
    fragments = [(sn, el) for sn, sd in slides_traduites.items()
                 for el in _elements_de(sd) if el.get("translated_text")]
    if not fragments:
        return 0, []

    # Même fragment source, traductions différentes (diapositives traduites en
    # parallèle) : la traduction majoritaire, sans appel au modèle.
    slides_touchees = set()
    majoritaires = runtags.traductions_majoritaires(
        (el["text"], el["translated_text"]) for _sn, el in fragments)
    n_unifies = 0
    for sn, el in fragments:
        cible = majoritaires.get(el["text"])
        if cible is not None and el["translated_text"] != cible:
            el["translated_text"] = cible
            slides_touchees.add(sn)
            n_unifies += 1
    if n_unifies and progress_cb:
        progress_cb(f"cohérence : {n_unifies} fragment(s) alignés sur la "
                    f"traduction majoritaire.")

    incoherents = runtags.termes_incoherents(
        (el["text"], el["translated_text"]) for _sn, el in fragments)
    univoques = runtags.glossaire_univoque(runtags.separer_fiche(fiche)[1])
    a_reprendre = []                            # (diapo, el, avant)
    for sn, el in fragments if incoherents or univoques else ():
        consignes = []
        termes = runtags.termes_a_reprendre(
            el["text"], el["translated_text"], incoherents) if incoherents else []
        if termes:
            consignes.append(_CONSIGNE_COHERENCE.format(
                termes=", ".join(termes), precedente=el["translated_text"]))
        ecarts = runtags.ecarts_glossaire(el["text"], el["translated_text"],
                                          univoques)
        if ecarts:
            consignes.append(runtags.CONSIGNE_GLOSSAIRE.format(
                termes=runtags.termes_glossaire(ecarts),
                precedente=el["translated_text"]))
        if consignes:
            el["consigne"] = "\n\n".join(consignes)
            a_reprendre.append((sn, el, el["translated_text"]))

    n_repris = 0
    if a_reprendre:
        if progress_cb:
            progress_cb(f"cohérence : {len(a_reprendre)} fragment(s) "
                        f"vérifié(s) contre le document et son glossaire.")
        # `_translate_batch` écrit `translated_text` DANS ces dictionnaires,
        # qui sont ceux de `slides_traduites` : la correction se propage donc
        # au JSON persistant sans qu'on ait à le reconstruire.
        try:
            ai_translator._translate_batch(
                [el for _sn, el, _av in a_reprendre], target_lang, progress_cb,
                passes=0, cadre={"fiche": fiche} if fiche else None)
        finally:
            for _sn, el, _av in a_reprendre:
                el.pop("consigne", None)
        # Seule une diapositive dont le texte a CHANGÉ est annoncée : un
        # cognat ou un autre sens gardé tel quel n'est pas une correction.
        for sn, el, avant in a_reprendre:
            if el.get("translated_text") and el["translated_text"] != avant:
                slides_touchees.add(sn)
                n_repris += 1
    if not slides_touchees:
        return 0, []

    # Réinjection des seules slides touchées. L'injection écrit par
    # identifiant de paragraphe : la repasser sur un XML déjà injecté remplace
    # simplement le texte des runs, sans avoir besoin de la source.
    for sn in sorted(slides_touchees):
        sd = slides_traduites.get(sn)
        if sd:
            pptx_eng.inject_slide(sn, {
                el["id"]: (el.get("translated_text") or el["text"])
                for el in _elements_de(sd)})
    return n_unifies + n_repris, sorted(slides_touchees)


class DeckSansTexte(ValueError):
    """Présentation dont aucune diapositive n'a livré de texte : échec affiché
    tel quel à l'utilisateur (il n'a rien à réessayer)."""


def run_pptx_progressive_job(
    job_id: str, file_bytes: bytes, original_path: str,
    output_path: str, output_filename: str, partial_path: str,
    translation_path: str, target_lang: str,
    pages_set=None, debug: bool = False, is_admin: bool = False,
    images: bool = False, user_id: str | None = None,
):
    """Pipeline PPTX PROGRESSIF : extraction, traduction et réinjection SLIDE
    PAR SLIDE. Le PPTX partiel est construit puis converti en PDF pour être
    servi via /api/translate/partial/{job_id}. Événements SSE comme le PDF v2.

    Optimisation ADMIN : si is_admin=True, traduit 5 slides en parallèle (5 workers)
    pour diviser le temps de traitement PPTX par 5."""
    # Moteur PROPRE à ce job. Il était partagé avec les aperçus : le
    # `_cleanup_temp()` d'un aperçu ouvert pendant la traduction supprimait le
    # dossier temporaire SOUS le job (cf. PPTXTranslatorEngine).
    pptx_eng = engines.new_engine("pptx")
    travail = None
    try:
        if not pptx_eng:
            raise ValueError("Moteur PPTX indisponible.")

        # ── Sauvegarde de l'original ──────────────────────────────────────
        _sauver_original(original_path, file_bytes)

        # Images à texte : chaque diapositive attend les siennes avant son
        # affichage ; posées dans chaque aperçu partiel et dans le PPTX final.
        def _extraire_diapos(chemin, pages):
            pptx_eng.build_partial_pptx(chemin, max(pages), only_slides=pages)
            _poser_images_fichier(chemin, travail.table() if travail else {})

        # ── Décompression ─────────────────────────────────────────────────
        jobs.emit(job_id, "progress", {"step": "extract", "message": "Décompression du PPTX...", "page": 0, "total": None})
        pptx_eng._extract_zip(original_path)
        total_slides = pptx_eng.slide_count()

        if not total_slides:
            raise ValueError("Aucune slide trouvée dans le PPTX.")

        # Appliquer la sélection de pages
        if pages_set:
            slides_to_process = sorted(s for s in pages_set if 1 <= s <= total_slides)
            if not slides_to_process:
                slides_to_process = [1]
        else:
            slides_to_process = list(range(1, total_slides + 1))
        if images:
            travail = _images_du_travail(job_id, file_bytes, "pptx", target_lang,
                                         translation_path, pages=slides_to_process)

        total = len(slides_to_process)
        jobs.emit(job_id, "start", {"total": total})

        # Enregistrer le partial_path dans le job pour que /partial le trouve.
        jobs.set(job_id, partial_path=partial_path)

        # ── Filtres d'extraction ──────────────────────────────────────────
        filters = {"shapes": True, "smartarts": True, "tables": True, "connectors": True}

        # ── Traduction PROGRESSIVE slide par slide ─────────────────────────
        done = 0
        done_lock = threading.Lock()
        fiche_doc = ""                    # écrite avant la 1re diapositive

        # PARALLÉLISME PAR CYCLE COMPLET (et non plus par étape).
        # Chaque worker mène UNE diapositive de bout en bout — extraction →
        # traduction → injection → conversion → affichage — puis passe à la
        # suivante. La TRADUCTION (réseau) se recouvre donc entre pages : c'est
        # le vrai gain en mode IA. En revanche la section d'AFFICHAGE (injection
        # + conversion + greffe) est SÉRIALISÉE par `_display_lock` : le dossier
        # temporaire, le PDF partiel et LibreOffice sont partagés, et deux
        # greffes concurrentes corrompraient le partiel (c'est la raison pour
        # laquelle l'ancien mode parallèle sautait l'aperçu progressif — ici on
        # le garde, en protégeant la seule zone qui ne supporte pas la
        # concurrence). L'aperçu reste donc page par page, mais alimenté par
        # plusieurs traductions menées de front.
        from app.config import PPTX_SLIDE_WORKERS
        _WORKERS = PPTX_SLIDE_WORKERS
        _display_lock = threading.Lock()
        _ = is_admin           # signature conservée ; parallélisme non lié au plan
        # Slide -> son extraction AVEC sa traduction, retenue avant injection.
        # C'est ce qui devient `translated.json` (cf. plus bas).
        slides_traduites: dict[int, dict] = {}
        # Traductions d'un essai précédent du MÊME document (même empreinte,
        # même langue, mêmes pages). Jamais en debug : rien à y économiser.
        reprise_path = _chemin_reprise(translation_path)
        deja_traduites = {} if debug else _lire_reprise(reprise_path)
        fragments_repris = _fragments_repris(deja_traduites)
        deja_vus: dict[str, str] = {}
        for _sd in deja_traduites.values():
            _memoriser(deja_vus, _sd)
        if deja_traduites:
            logger.info("Job %s : reprise de %d diapositive(s) déjà traduite(s)",
                        job_id, len(deja_traduites))

        # ── Aperçu PROGRESSIF : le PDF se remplit page par page ───────────
        # Chaque diapositive traduite est convertie SEULE et rangée sur disque ;
        # le partiel est recollé depuis ces pages, les autres restant « en
        # attente ». L'ancien SOCLE (deck d'origine converti en entier) est
        # retiré : 1 494 Mo mesurés sur 75 diapositives.
        #
        # POURQUOI C'EST POSSIBLE MAINTENANT, ET PAS AVANT
        # -------------------------------------------------
        # La campagne précédente avait mesuré 11 s par diapositive isolée et
        # conclu — j'avais conclu — que le page-par-page coûtait 288 s contre
        # 17 s pour le deck entier. La conclusion était juste, la CAUSE était
        # fausse : ce n'était pas le poids des médias, c'était le PROFIL
        # LibreOffice, reconstruit à chaque appel.
        #
        # MESURÉ à nouveau, profil partagé (cf. `engines/office.py`) :
        #     profil neuf ...................... 6,99 s
        #     profil réutilisé ................. 2,66 s
        #     UNE diapositive, profil chaud .... 1,58 s   ← 7× plus rapide
        #
        # Mesuré aussi, et faux : élaguer les médias d'une diapositive isolée
        # (12,7 Mo → 0,5 Mo) ne gagne RIEN. LibreOffice ne lit pas les images
        # que rien ne référence. Ne pas réécrire cette optimisation-là.
        #
        # LE PRIX, ET CE QUI NOUS EN PROTÈGE
        # -----------------------------------
        # 26 × 1,58 s = 41 s de calcul contre 2,66 s pour le deck entier :
        # quinze fois plus de CPU par document. Invisible pour un utilisateur,
        # ruineux pour cent. D'où la COALESCENCE : un seul convertisseur par
        # job, qui prend à chaque tour TOUTES les diapositives en attente et les
        # convertit d'un coup. Seul, l'utilisateur obtient ses pages une par
        # une ; sous charge, la conversion prend du retard, les pages
        # s'accumulent et sont traitées par lots — le système glisse tout seul
        # vers le régime économe, sans seuil à deviner.
        #
        # Réservé au mode SÉQUENTIEL : en parallèle (admin), le dossier
        # temporaire est muté par plusieurs slides à la fois et un partiel lu au
        # vol serait incohérent. L'admin échange l'aperçu progressif contre la
        # vitesse (il verra le partiel final, comme avant).

        # PLUS DE SOCLE (docs/etude-apercu-par-page.md, lot 1) : convertir le
        # deck entier a coûté 1 494 Mo à LibreOffice sur 75 diapositives et
        # tuait le serveur. Chaque diapositive est rendue SEULE, rangée sur
        # disque (`<partiel>.pages/{n}.pdf`) ; celles pas encore rendues sont
        # montrées « en attente » dans le partiel.
        marque_rendu = render_cache.marque_polices()
        _taille_apercu = taille_diapositive(original_path)
        _apercu = ApercuParPage(
            extraire=_extraire_diapos,
            convertir=lambda octets: convert_to_pdf_bytes(octets, "pptx",
                                                          use_cache=False),
            dossier=partial_path + ".pages",
            total=total_slides,
            taille=_taille_apercu,
            extension="pptx",
        )
        # Fiche de l'aperçu page à page : sa présence dit au serveur que
        # `/partial/{job}/pages` existe pour ce job (format en points PDF).
        jobs.set(job_id, apercu_pages={
            "total": total_slides,
            "taille": [float(_taille_apercu[0]), float(_taille_apercu[1])],
        })

        def _afficher_slide(slide_num: int):
            return _afficher_slides([slide_num])

        def _afficher_slides(nums: list[int]):
            """Convertit CES diapositives et les affiche — EN LIGNE, tout de suite.

            C'est le cœur du page-par-page : la conversion se fait DANS la boucle
            de traitement, pas dans un thread séparé. L'aperçu suit donc
            exactement le rythme réel, une diapositive à la fois.

            Best-effort : un échec de rendu n'interrompt JAMAIS la traduction. La
            diapositive reste correcte dans le document final ; seul son aperçu
            progressif est manqué, et la page reste « en attente ».

            Renvoie False dans ce cas : le client ne doit PAS présenter la page
            comme traduite.
            """
            try:
                _apercu.rendre(nums)
                # APRÈS l'écriture des pages : lue avant elles par /partial, la
                # liste peut retarder sur elles, jamais les annoncer en avance.
                # Le partiel entier est assemblé à la demande, pas ici.
                jobs.set(job_id, partial_pages=_apercu.liste_pages)
                jobs.emit(job_id, "partial",
                          {"ready": True, "pages": _apercu.pages_traduites})
                return True
            except Exception as e:
                logger.warning("Aperçu progressif diapo %s ignoré : %s",
                               nums, e)
                return False

        # Extraites par la passe de reprise sans y être entièrement reprises :
        # une seconde extraction perdrait le gabarit que la première a pris.
        pre_extraites: dict[int, dict | None] = {}

        def _process_one_slide(slide_num: int):
            nonlocal done
            # Point de contrôle : pause/annulation. Celles en attente
            # s'arrêtent ici ; celles en vol sont abandonnées (`abandon`).
            jobs.verifier_arret(job_id)
            if travail is not None:
                travail.demander([slide_num])
            jobs.emit(job_id, "page", {"page": slide_num, "status": "extracting",
                         "done": done, "total": total})
            jobs.sync_progress(job_id, done, total)
            if slide_num in pre_extraites:
                slide_data = pre_extraites.pop(slide_num)
            else:
                slide_data, _info = pptx_eng.extract_slide(slide_num, filters)
            if not slide_data:
                # Sans texte traduisible, la diapositive est montrée telle
                # quelle : plus de socle pour la porter, elle est rendue seule
                # AVANT d'être annoncée, pour que le partiel la contienne.
                with _display_lock:
                    apercu_ok = _afficher_slide(slide_num)
                with done_lock:
                    done += 1
                    cur_done = done
                jobs.emit(job_id, "page", {"page": slide_num, "status": "copied",
                             "done": cur_done, "total": total,
                             "apercu": apercu_ok})
                jobs.sync_progress(job_id, cur_done, total)
                return

            jobs.emit(job_id, "page", {"page": slide_num, "status": "translating",
                         "done": done, "total": total})
            jobs.sync_progress(job_id, done, total)

            a_traduire = (slide_data if debug
                          else _reprendre_slide(slide_data, fragments_repris,
                                                deja_vus))
            if a_traduire is None:
                pass                     # déjà traduite : aucun appel au modèle
            elif debug:
                for el in slide_data.get("text_elements", []):
                    el["translated_text"] = el["text"]
                for diag in slide_data.get("diagram_elements", []):
                    for el in diag.get("text_elements", []):
                        el["translated_text"] = el["text"]
                for chart in slide_data.get("chart_elements", []):
                    for el in chart.get("text_elements", []):
                        el["translated_text"] = el["text"]
                for groupe in ("layout_elements", "master_elements"):
                    for layout in slide_data.get(groupe, []):
                        for el in layout.get("text_elements", []):
                            el["translated_text"] = el["text"]
                for el in slide_data.get("excel_elements", []):
                    el["translated_text"] = el["text"]
            else:
                if not ai_active:
                    raise ValueError("Le traducteur IA n'est pas disponible.")
                mini_json = os.path.join(
                    pptx_eng._get_temp_dir(), f"_slide{slide_num}.json")
                with open(mini_json, "w", encoding="utf-8") as f:
                    json.dump({"slides": [a_traduire]}, f, ensure_ascii=False)

                success, result = ai_translator.translate_json(
                    mini_json, target_lang=target_lang,
                    progress_callback=jobs.progress_callback(job_id, "translate"),
                    fiche=fiche_doc, should_stop=abandon.is_set,
                )
                if abandon.is_set():
                    return
                if not success:
                    raise ValueError(f"Traduction slide {slide_num} échouée : {result}")

                with open(result, "r", encoding="utf-8") as f:
                    translated = json.load(f)
                if translated.get("slides"):
                    if a_traduire is slide_data:
                        slide_data = translated["slides"][0]
                    else:        # reprise partielle : on reporte par id
                        cibles = {el.get("id"): el.get("translated_text")
                                  for el in _elements_de(translated["slides"][0])}
                        for el in _elements_de(slide_data):
                            if el.get("id") in cibles:
                                el["translated_text"] = cibles[el.get("id")]
                for p in (mini_json, result):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                _compacter_slide(pptx_eng, slide_num, slide_data, target_lang,
                                 jobs.progress_callback(job_id, "translate"),
                                 fiche_doc)

            jobs.emit(job_id, "page", {"page": slide_num, "status": "rendering",
                         "done": done, "total": total})
            jobs.sync_progress(job_id, done, total)

            if not debug:
                _memoriser(deja_vus, slide_data)
            tmap = {el["id"]: (el.get("translated_text") or el["text"])
                    for el in _elements_de(slide_data)}

            # La traduction PERSISTANTE se retient ICI, AVANT l'injection —
            # c'est le seul moment où l'on tient encore la SOURCE et la CIBLE
            # côte à côte. Elle était reconstituée à la fin en ré-extrayant les
            # XML DÉJÀ INJECTÉS : `text` y contenait la traduction et
            # `translated_text` valait None. Le document perdait donc sa source,
            # le rendu à la demande resservait une traduction prise pour un
            # original, et aucune vérification ultérieure n'avait plus de quoi
            # comparer.
            # SECTION SÉRIALISÉE — injection + affichage. Le dossier temporaire,
            # le PDF partiel et LibreOffice sont partagés : deux threads qui
            # injecteraient/greffieraient à la fois corrompraient le partiel.
            # La traduction (au-dessus) reste parallèle ; SEULE cette zone est
            # exclusive. Chaque thread la traverse à son tour pour SA page.
            if travail is not None:
                travail.attendre(slide_num)
            with _display_lock:
                # Arrêt prononcé pendant la traduction : la diapositive n'est
                # ni gardée, ni mise en reprise, ni comptée (décision du 30/10).
                if abandon.is_set():
                    return
                slides_traduites[slide_num] = slide_data
                if not debug:
                    _ecrire_reprise(reprise_path, slides_traduites)
                pptx_eng.inject_slide(slide_num, tmap)
                apercu_ok = _afficher_slide(slide_num)   # greffe + emit

            with done_lock:
                done += 1
                cur_done = done

            jobs.emit(job_id, "page", {"page": slide_num, "status": "done",
                         "done": cur_done, "total": total,
                         "apercu": apercu_ok})
            jobs.sync_progress(job_id, cur_done, total)

        # ── Partiel initial : les pages déjà rendues (relance), les autres
        # « en attente ». Aucun appel à LibreOffice ici.
        try:
            _apercu.reprendre(slides_to_process)
            jobs.set(job_id, partial_pages=_apercu.liste_pages)
            jobs.emit(job_id, "partial",
                      {"ready": True, "pages": _apercu.pages_traduites})
        except Exception as e:
            logger.warning("Aperçu initial non produit : %s", e)

        # ── CYCLE COMPLET PAR PAGE, en parallèle ──────────────────────────
        # `_WORKERS` threads, chacun menant UNE diapositive de bout en bout
        # (extraction → traduction → injection → conversion → affichage) avant de
        # prendre la suivante. Les traductions se recouvrent ; les affichages
        # sont sérialisés par `_display_lock` (cf. `_process_one_slide`).
        from concurrent.futures import (FIRST_COMPLETED, ThreadPoolExecutor,
                                        wait)
        abandon = threading.Event()
        # FICHE DE DOCUMENT avant la première diapositive : traduites une à
        # une, elles ne verraient sinon jamais le fichier entier.
        # Gardée avec la reprise : une relance ne la paie pas deux fois et
        # garde le vocabulaire des diapositives déjà traduites.
        chemin_fiche = reprise_path + ".fiche"
        if not debug and ai_active:
            try:
                with open(chemin_fiche, encoding="utf-8") as f:
                    fiche_doc = f.read()
            except OSError:
                fiche_doc = ai_translator.fiche_document(
                    [], _textes_diapositives(pptx_eng), target_lang,
                    progress_callback=jobs.progress_callback(job_id, "translate"))
                if fiche_doc:
                    try:
                        with open(chemin_fiche, "w", encoding="utf-8") as f:
                            f.write(fiche_doc)
                    except OSError:
                        pass
        # REPRISE VISIBLE : les diapositives entièrement reprises passent
        # directement « traduites », greffées en UNE conversion, au lieu de
        # rejouer extraction → traduction → rendu une par une.
        a_traiter = list(slides_to_process)
        if deja_traduites:
            reprises: list[int] = []
            for sn in slides_to_process:
                if sn not in deja_traduites:
                    continue
                slide_data, _info = pptx_eng.extract_slide(sn, filters)
                if (not slide_data or _reprendre_slide(
                        slide_data, fragments_repris, deja_vus) is not None):
                    pre_extraites[sn] = slide_data
                    continue
                _memoriser(deja_vus, slide_data)
                slides_traduites[sn] = slide_data
                pptx_eng.inject_slide(sn, {
                    el["id"]: (el.get("translated_text") or el["text"])
                    for el in _elements_de(slide_data)})
                reprises.append(sn)
            if reprises:
                # Déjà rendues lors d'un essai précédent : pas reconverties.
                # Les autres sont rendues UNE PAR UNE et montrées aussitôt :
                # d'un seul bloc, 72 diapositives reprises laissaient l'aperçu
                # vide une dizaine de minutes.
                deja_rendues = set(_apercu.liste_pages)
                for sn in reprises:
                    apercu_ok = (True if sn in deja_rendues
                                 else _afficher_slide(sn))
                    done += 1
                    jobs.emit(job_id, "page", {"page": sn, "status": "done",
                                 "done": done, "total": total,
                                 "apercu": apercu_ok})
                    jobs.sync_progress(job_id, done, total)
                a_traiter = [sn for sn in a_traiter if sn not in reprises]
        # Arrêt immédiat : la boucle surveille le drapeau pendant l'attente ;
        # à l'arrêt, les diapositives en vol sont abandonnées (`abandon`) et
        # le pool est quitté sans attendre leur retour du modèle.
        executor = ThreadPoolExecutor(max_workers=_WORKERS)
        futures = [executor.submit(_process_one_slide, sn) for sn in a_traiter]
        try:
            restants = set(futures)
            while restants:
                finis, restants = wait(restants, timeout=0.3,
                                       return_when=FIRST_COMPLETED)
                # `.result()` propage l'exception : le job passe en erreur, ou
                # en pause / annulé pour un `ArretDemande`.
                for f in finis:
                    f.result()
                if restants:
                    jobs.verifier_arret(job_id)
        except ArretDemande:
            # Sous le verrou d'affichage : une diapositive en train d'être
            # gardée finit de l'être, aucune autre ne l'est ensuite.
            with _display_lock:
                abandon.set()
            raise
        finally:
            executor.shutdown(wait=not abandon.is_set(),
                              cancel_futures=abandon.is_set())

        # Un deck à diapositives dont AUCUNE n'a livré de texte n'est pas
        # « traduit » : c'est ainsi qu'un deck illisible (fichiers nommés
        # slide1000.xml…) passait en succès 38/38 sans un mot traduit. L'échec
        # du job rembourse le décompte.
        if slides_to_process and not slides_traduites:
            raise DeckSansTexte(
                "Aucun texte à traduire n'a été trouvé dans cette présentation.")

        # ── Cohérence terminologique, une fois TOUT le document connu ──────
        # Elle ne peut pas se faire plus tôt : la preuve qu'un terme est
        # traduisible vient des AUTRES slides. Les slides qu'elle modifie sont
        # reconverties ici (`_afficher_slides`), en série : le convertisseur de
        # partiel est arrêté, rien d'autre n'écrit dans le dossier temporaire.
        if not debug and ai_active:
            try:
                jobs.emit(job_id, "progress", {"step": "coherence", "message": "Contrôle de cohérence des termes...", "page": 0, "total": None})
                n_coh, touchees = _coherence_document(
                    slides_traduites, pptx_eng, target_lang,
                    jobs.progress_callback(job_id, "coherence"),
                    fiche=fiche_doc)
                if n_coh:
                    logger.info(f"Job {job_id}: {n_coh} fragment(s) repris "
                                f"pour cohérence terminologique")
                # Ce que l'utilisateur a vu doit suivre le fichier livré : une
                # seule conversion pour tout le groupe, et on ne dit « aperçu à
                # jour » que si elle a réussi.
                if touchees and _afficher_slides(touchees):
                    _avis(job_id, translation_path, "coherence", {"slides": touchees})
                else:
                    avis_document.retirer(translation_path, "coherence")
            except Exception as e:
                logger.warning(f"Job {job_id}: contrôle de cohérence ignoré : {e}")

        # ── PPTX final ────────────────────────────────────────────────────
        jobs.emit(job_id, "progress", {"step": "inject", "message": "Génération du PPTX final...", "page": 0, "total": None})
        pptx_eng.build_partial_pptx(output_path, max(slides_to_process))
        _poser_images_fichier(output_path, travail.table() if travail else {})
        # Après la cohérence, qui réinjecte aussi.
        _signaler_objets(job_id, pptx_eng.objets_non_traites + pptx_eng.objets_restes
                         + pptx_eng.objets_hors_diapositives(),
                         translation_path=translation_path)

        # ── Sauvegarde de la traduction (JSON complet pour reprise) ───────
        # Assemblée depuis ce qu'on a retenu AVANT injection : `text` y est la
        # SOURCE et `translated_text` la traduction. Ré-extraire les XML ici
        # revenait à relire notre propre sortie et à la déclarer originale.
        full_json = {"slides": [slides_traduites[sn]
                                for sn in slides_to_process
                                if sn in slides_traduites]}
        with open(translation_path, "w", encoding="utf-8") as f:
            json.dump(full_json, f, ensure_ascii=False)
        # Toutes les diapositives ont été rendues une à une pendant le job :
        # leur assemblage EST le rendu final. Le garder évite de reconvertir
        # le deck à l'ouverture (~10 s par diapositive). Deck incomplet
        # (sélection, diapositive masquée, rendu manqué) : rien n'est gardé,
        # le rendu se fera à la demande.
        if set(_apercu.liste_pages) == set(range(1, total_slides + 1)):
            try:
                render_cache.store_render(_apercu.assembler(), translation_path,
                                          marque_rendu)
            except Exception as e:
                logger.warning("Rendu du job PPTX non conservé : %s", e)
        for fini in (reprise_path, reprise_path + ".fiche"):
            try:
                os.remove(fini)
            except OSError:
                pass

        pptx_eng._cleanup_temp()
        jobs.done(job_id, output_path, output_filename,
                  translation_path=translation_path)

    except ArretDemande:
        # Arrêt demandé : l'ordonnanceur le consigne ; ici, seulement ranger.
        try:
            pptx_eng._cleanup_temp()
        except Exception:
            pass
        raise
    except Exception as e:
        logger.error(f"Job PPTX {job_id} failed: {e}")
        # Plus de thread convertisseur à arrêter (traitement séquentiel).
        try:
            pptx_eng._cleanup_temp()
        except Exception:
            pass
        jobs.error(job_id, str(e) if isinstance(e, DeckSansTexte) else
                   "La traduction a rencontré une erreur. Réessayez ou contactez le support.")
    finally:
        if travail is not None:
            travail.fermer()


def _version_ocr(translation_path: str) -> str | None:
    """Version de l'OCR portée par le nom de la traduction (`ocrv3`...), ou None."""
    parties = os.path.basename(translation_path).split(".")[0].split("_")
    return next((p for p in parties if p.startswith("ocrv")), None)


def _lecture_par_page(translation_path: str) -> bool:
    return _version_ocr(translation_path) == ocr.OCR_VERSION


def _page_memorisee(translation_path: str, page: int) -> ocr.LecturePage | None:
    """La lecture gardée pour cette page, ou None s'il faut la lire."""
    info = ocr_pages.lire(translation_path, page)
    if not info:
        return None
    if info["statut"] != "ok":
        return ocr.LecturePage(info["statut"], info["motif"])
    pdf = ocr_pages.pdf_de(translation_path, page)
    return ocr.LecturePage("ok", None, pdf) if pdf else None


def _lecteur_ocr(translation_path: str, arret, on_event):
    """Lecteur du moteur pour un job : relit la mémoire `.ocr/`, sinon lit la
    page au guichet (une lecture à la fois) et garde le résultat. Aucun débit."""
    def lire(page: int, src, index: int):
        lecture = _page_memorisee(translation_path, page)
        if lecture is not None:
            return lecture
        if src[index].get_text().strip():
            return None     # même test que `pages_avec_texte` : page à texte
        arret()

        def annoncer(statut: str) -> None:
            on_event({"type": "page", "page": page, "status": statut,
                      "done": page - 1, "total": src.page_count})

        annoncer("ocr_attente")
        with ocr_file.tour(arret=arret):
            # Un autre job sur le même fichier a pu la lire pendant l'attente.
            # La relire changerait les numéros d'images que sa traduction désigne.
            lecture = _page_memorisee(translation_path, page)
            if lecture is not None:
                return lecture
            annoncer("ocr")
            with ppocr.arret(arret):
                lecture = ocr.lire_page(src, page)
            ocr_pages.ecrire(translation_path, page, lecture.statut,
                             lecture.motif, lecture.pdf)
        return lecture
    return lire


def _avec_budget(lire, budget: int, traitees: list, consommees: list):
    """Arrête la traduction d'un scan après `budget` pages traduites. Une page
    à texte (`None`) ou lue (`ok`) prend une place ; une page illisible ou
    blanche, aucune. Au-delà, la page n'est même pas lue (`hors_budget`)."""
    def lire_borne(page: int, src, index: int):
        if len(consommees) >= budget:
            return ocr.LecturePage("hors_budget")
        lecture = lire(page, src, index) if lire else None
        traitees.append(page)
        if lecture is None or lecture.statut == "ok":
            consommees.append(page)
        return lecture
    return lire_borne


def _lecteur_memoire(translation_path: str, etats: dict | None = None):
    """Lecteur d'une réouverture : jamais d'OCR, seulement ce qui est déjà lu.
    Une page traduite dont le PDF lu a disparu est une erreur : rendre le scan
    d'origine livrerait en silence un document non traduit.

    `etats` : états de lecture relevés avec l'instantané du rendu. Une page
    passée `ok` depuis (« traduire quand même ») n'a pas sa traduction dans
    l'instantané : la lire `ok` ferait traduire le moteur (appel payant).
    Elle garde donc son état de l'instantané."""
    def lire(page: int, src, index: int):
        info = etats.get(page) if etats is not None else ocr_pages.lire(translation_path, page)
        if not info:
            return None
        if info["statut"] != "ok":
            return ocr.LecturePage(info["statut"], info.get("motif"))
        pdf = ocr_pages.pdf_de(translation_path, page)
        if not pdf:
            raise FileNotFoundError("Copie OCR manquante pour reconstruire la traduction.")
        return ocr.LecturePage("ok", None, pdf)
    return lire


def _reprendre_retouches(translation_path: str, brut: bytes, instantane: str) -> None:
    """Reporte dans la traduction ce que le rendu a retouché dans l'instantané
    (page ré-extraite, `amelioration`, images allégées, fiches), sous le
    verrou d'écriture, quelques millisecondes. Une page modifiée entre-temps
    par un autre (« traduire quand même », job) garde sa version."""
    try:
        with open(instantane, "rb") as f:
            apres = f.read()
    except OSError:
        return
    if apres == brut:
        return
    try:
        avant, retouche = json.loads(brut), json.loads(apres)
    except ValueError:
        return
    pages_avant = {p.get("page_num"): p for p in avant.get("pages", [])}
    with render_cache.verrou_traduction(translation_path).ecrire():
        try:
            with open(translation_path, encoding="utf-8") as f:
                actuel = json.load(f)
        except (OSError, ValueError):
            return
        pages = {p.get("page_num"): p for p in actuel.get("pages", [])}
        change = False
        for page in retouche.get("pages", []):
            n = page.get("page_num")
            if page != pages_avant.get(n) and pages.get(n) == pages_avant.get(n):
                pages[n] = page
                change = True
        fiches = retouche.get("fiches") or {}
        if fiches != (avant.get("fiches") or {}) and \
                (actuel.get("fiches") or {}) == (avant.get("fiches") or {}):
            actuel["fiches"] = fiches
            change = True
        if not change:
            return
        actuel["pages"] = [pages[k] for k in sorted(pages, key=lambda k: k or 0)]
        tmp = translation_path + ".retouches.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(actuel, f, ensure_ascii=False)
        os.replace(tmp, translation_path)


def _pause_au_plafond(job_id, original_path, pages_set, plafond):
    """Limite d'aperçu atteinte : seules les `plafond` premières pages de la
    sélection sont traduites, puis le job se met en pause (reprise possible
    plus tard, docs/etude-apercu-pages-libres.md, Retour 4)."""
    if not plafond:
        return None
    if pages_set:
        visees = sorted(pages_set)
    else:
        with fitz.open(original_path) as d:
            visees = list(range(1, d.page_count + 1))
    permises = set(visees[:plafond])

    def avant_page(page: int) -> None:
        jobs.verifier_arret(job_id)     # pause manuelle déjà demandée : elle prime
        if page not in permises:
            jobs.marquer_pause_limite(job_id)
            jobs.demander_arret(job_id, "paused")
            jobs.verifier_arret(job_id)
    return avant_page


def run_pdf_v2_job(
    job_id: str, file_bytes: bytes, original_path: str,
    output_path: str, output_filename: str, partial_path: str,
    translation_path: str, target_lang: str, pages_set=None, debug: bool = False,
    images: bool = False, user_id: str | None = None, budget: int | None = None,
    plafond: int | None = None,
):
    """Pipeline PDF v2 PROGRESSIF : chaque page est extraite, traduite et rendue
    avant la suivante. Le PDF partiel grandit page après page — le client
    l'affiche au fil de l'eau via /api/translate/partial/{job_id}. Événements
    SSE émis : start{total} puis page{page,status,done,total}.

    `translation_path` (pages.json) est la traduction PERSISTANTE : le moteur y
    relit les pages déjà traduites au lieu de rappeler DeepSeek. Un document
    déjà traité n'y déclenche donc aucun appel — il se contente d'un rendu."""
    travail = None
    try:
        jobs.emit(job_id, "progress", {"step": "start", "message": "Démarrage du job...", "page": 0, "total": None})

        _sauver_original(original_path, file_bytes)

        jobs.set(job_id, partial_path=partial_path)

        def on_event(ev: dict):
            et = ev.get("type")
            if et == "start":
                jobs.emit(job_id, "start", {"total": ev.get("total")})
            elif et == "page":
                jobs.emit(job_id, "page", {
                    "page": ev.get("page"),
                    "status": ev.get("status"),
                    "done": ev.get("done"),
                    "total": ev.get("total"),
                })
                # Même avancement, mais PERSISTÉ : c'est lui qui permet à une
                # autre session — ou à la même après reconnexion — de savoir
                # que le document avance encore. Les événements ci-dessus ne
                # vivent que le temps du flux SSE de celui qui l'a lancé.
                jobs.sync_progress(job_id, ev.get("done") or 0,
                                        ev.get("total"))
                # Compatibilité barre de progression générique.
                jobs.emit(job_id, "progress", {
                    "step": "translate",
                    "message": f"Page {ev.get('page')}/{ev.get('total')} : {ev.get('status')}",
                    "page": ev.get("done"),
                    "total": ev.get("total"),
                })

        marque = render_cache.marque_polices()
        arret = lambda: jobs.verifier_arret(job_id)
        non_incluses = None
        if pages_set:
            # Gardée à côté de la traduction : le nom du fichier ne permet pas
            # de la relire (sélection non contiguë hachée).
            ocr_pages.ecrire_selection(translation_path, pages_set)
            with fitz.open(original_path) as d:
                non_incluses = set(range(1, d.page_count + 1)) - set(pages_set)
        lecteur = (_lecteur_ocr(translation_path, arret, on_event)
                   if _lecture_par_page(translation_path) else None)
        traitees: list[int] = []
        consommees: list[int] = []
        if budget:
            lecteur = _avec_budget(lecteur, budget, traitees, consommees)
        if images:
            # Images à texte : chaque page attend les siennes avant son rendu
            # (posées par xref). Jamais lues pour une page hors plafond, hors
            # sélection ou au-delà du budget.
            # Une page sans texte est lue par OCR : ses images n'y sont jamais
            # lues (pas même d'avance).
            with fitz.open(original_path) as d:
                avec_texte = {i + 1 for i in range(d.page_count) if d[i].get_text().strip()}
                visees = sorted(pages_set) if pages_set else list(range(1, d.page_count + 1))
            if plafond:
                visees = visees[:plafond]
            permises = [p for p in visees if p in avec_texte]
            travail = _images_du_travail(
                job_id, file_bytes, "pdf", target_lang, translation_path,
                pages=permises,
                reste=(lambda: budget - len(consommees)) if budget else None)
        # APERÇU PAGE PAR PAGE : chaque page rendue est rangée seule dans
        # `<partiel>.pages/{n}.pdf` ; le partiel entier n'est plus réécrit à
        # chaque page, il est assemblé à la demande (voir `/partial`).
        dossier_pages = partial_path + ".pages"
        os.makedirs(dossier_pages, exist_ok=True)
        with fitz.open(original_path) as d:
            tailles = [[float(p.rect.width), float(p.rect.height)] for p in d]
        jobs.set(job_id, apercu_pages={
            "total": len(tailles),
            "taille": tailles[0] if tailles else [595.0, 842.0],
            "tailles": tailles,
            "mode": "pdf",
        })
        pages_ecrites: set[int] = set()

        def on_page_written(num: int, octets: bytes):
            ecrire_atomiquement(os.path.join(dossier_pages, f"{num}.pdf"), octets)
            # APRÈS l'écriture : lue avant le fichier par /partial, la liste
            # peut retarder sur lui, jamais l'annoncer en avance.
            pages_ecrites.add(num)
            jobs.set(job_id, partial_pages=sorted(pages_ecrites))
            jobs.emit(job_id, "partial",
                      {"ready": True, "pages": len(pages_ecrites)})

        pdf_v2_stream.translate_pdf_progressive(
            original_path, output_path, target_lang=target_lang,
            pages=pages_set, partial_path=partial_path, on_event=on_event,
            on_page_written=on_page_written,
            debug=debug, cache_path=translation_path,
            arret=arret,
            images_travail=travail,
            lecteur_ocr=lecteur,
            avant_page=_pause_au_plafond(job_id, original_path, pages_set, plafond),
            pages_originales=ocr_pages.pages_originales(translation_path),
            signaler_illisibles=True,
            pages_non_incluses=non_incluses,
        )
        if budget:
            ocr_pages.ecrire_budget(translation_path, job_id, traitees, consommees)

        if not os.path.exists(output_path):
            raise ValueError("Le fichier traduit est introuvable après génération.")

        # Le rendu complet vient d'être produit — on le CONSERVE au lieu de le
        # laisser au GC des transitoires. C'est lui qui rend l'aperçu et le
        # téléchargement instantanés ensuite (mesuré : 280 s à reconstruire
        # sur 285 pages).
        #
        # On le conserve pour TOUT job PDF. Le filtre « sortie canonique »
        # (`_TRADUIT.` dans le nom) écartait aussi la qualité précise, les
        # plages de pages et le mode structure : leur première réouverture
        # refaisait un rendu identique à celui-ci. Aucun mélange possible : la
        # clé est `translation_path`, qui porte déjà la qualité, la plage et
        # `_debug` ; et ce moteur ne reçoit pas les options de mise en forme,
        # donc son rendu est exactement celui que recalculerait l'aperçu.
        # Job à budget : son rendu porte des mentions « non incluse » propres à
        # ce document, qui recevra sa copie à la clôture ; la traduction
        # partagée ne doit pas servir ce rendu à un autre.
        if not budget:
            try:
                with open(output_path, "rb") as f:
                    render_cache.store_render(f.read(), translation_path, marque,
                                              ext="pdf")
            except OSError as e:
                logger.warning("Rendu du job non conservé : %s", e)

        jobs.done(job_id, output_path, output_filename,
                  translation_path=translation_path)

    except Exception as e:
        logger.error(f"Job PDF v2 {job_id} failed: {e}")
        jobs.error(job_id, "La traduction a rencontré une erreur. Réessayez ou contactez le support.")
    finally:
        if travail is not None:
            travail.fermer()


def render_translation_bytes(original_path: str, translation_path: str,
                             ext: str, target_lang: str,
                             only_pages: set[int] | None = None,
                             selection: set[int] | None = None) -> bytes:
    """Recalcule le document traduit à partir de l'original + la traduction
    stockée, SANS jamais rappeler DeepSeek. C'est le pilier du nouveau modèle :
    on ne conserve plus le rendu, on le reconstruit à la demande.

    PDF : le moteur v2 relit `pages.json` (déjà traduit) et se contente de
    rendre. On lui passe EXPLICITEMENT les pages déjà traduites — jamais None,
    qui le pousserait à traduire les pages manquantes (donc à payer l'API). Une
    page absente du JSON est simplement recopiée de l'original.
    DOCX/PPTX : ré-injection locale de `translated.json` dans l'original.
    PPTX : `only_pages` ne garde que ces diapositives traduites (traduction
    partielle livrée, voir `traduction_partielle_du_document`) ; `selection`
    numérote alors les diapositives d'une traduction finale, rangées dans
    l'ordre de la sélection du job (toutes si None).
    """
    if not os.path.isfile(original_path) or not os.path.isfile(translation_path):
        raise FileNotFoundError("Original ou traduction manquant pour le rendu.")

    # Mode STRUCTURE : sa traduction est l'identité, ses contours SONT le
    # rendu. Rendu ici sans `debug`, il redevenait l'original : rouvert depuis
    # la bibliothèque, l'aperçu montrait original/original. Le suffixe de cache
    # (`_debug`, posé par /translate) est la seule trace du mode qui survive.
    debug = mode_structure(translation_path)

    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, f"render.{ext}")
        if ext == "pdf":
            source_path = original_path
            par_page = _lecture_par_page(translation_path)
            if _version_ocr(translation_path) and not par_page:
                # Ancienne traduction : scan entier préparé à l'envoi.
                source_path = translation_path + ".source.pdf"
                if not os.path.isfile(source_path):
                    raise FileNotFoundError("Copie OCR manquante pour reconstruire la traduction.")
            # Le verrou n'est tenu que le temps de prendre un INSTANTANÉ (JSON et
            # états de lecture) : le moteur (≈ 280 s sur 285 pages) travaille
            # ensuite sur la copie, sans retenir « traduire quand même » ni,
            # derrière lui, les autres aperçus du document.
            instantane = os.path.join(tmp, "pages.json")
            with render_cache.verrou_traduction(translation_path).lire():
                with open(translation_path, "rb") as f:
                    brut = f.read()
                prev = json.loads(brut)
                etats = ocr_pages.lister(translation_path) if par_page else {}
                # Une page en mode structure n'a aucun paragraphe traduit
                # (`tr_tagged`) : c'est son EXTRACTION qui compte, pas sa traduction.
                pages_traduites = {
                    pg.get("page_num") for pg in prev.get("pages", [])
                    if any((debug or e.get("tr_tagged"))
                           for e in pg.get("elements", [])
                           if e.get("type") == "paragraph")
                }
                pages_traduites.discard(None)
                with fitz.open(source_path) as d:
                    total = d.page_count
                if par_page:
                    # Une page lue sans succès passe par le lecteur (qui pose
                    # la mention « non traduite ») : hors de `pages`, elle
                    # serait recopiée sans mention.
                    pages_traduites |= {n for n, e in etats.items()
                                        if e.get("statut") != "ok"}
                non_incluses = (ocr_pages.pages_hors_selection(
                    translation_path, total, pages_traduites)
                    - ocr_pages.pages_retirees(translation_path))
                # `only_pages` restreint ce qu'on RECONSTRUIT, pas ce qu'on livre :
                # les pages écartées sont recopiées de l'original, donc la
                # pagination reste identique et le lecteur n'a rien à recalculer.
                #
                # Mesuré sur un document de 285 pages : 280 s pour tout rendre,
                # ~1 s par page. L'aperçu n'affiche QU'UNE page à la fois — en
                # reconstruire 285 pour en montrer une était le blocage.
                if only_pages is not None:
                    pages_traduites &= set(only_pages)
                images = (images_document.charger_table(translation_path)
                          if source_path == original_path else None) or None
                vides = ocr_pages.pages_vides(translation_path) or None
                originales = ocr_pages.pages_originales(translation_path)
            with open(instantane, "wb") as f:
                f.write(brut)
            pdf_v2_stream.translate_pdf_progressive(
                source_path, out, target_lang=target_lang,
                pages=pages_traduites, partial_path=None, on_event=None,
                debug=debug, cache_path=instantane,
                images=images,
                lecteur_ocr=_lecteur_memoire(translation_path, etats) if par_page else None,
                pages_vides=vides,
                pages_originales=originales,
                signaler_illisibles=par_page,
                pages_non_incluses=non_incluses or None,
            )
            _reprendre_retouches(translation_path, brut, instantane)
        elif ext == "docx":
            ok, msg = engines.new_engine("docx").inject_translation(original_path,
                                                     translation_path, out)
            if not ok:
                raise ValueError(f"Ré-injection DOCX échouée : {msg}")
        elif ext == "pptx" and pptx_available:
            # Fichier de REPRISE d'un document arrêté (diapositives par numéro) :
            # remis au format de la traduction finale, les diapositives absentes
            # restent celles de l'original.
            source = translation_path
            faites = None
            if os.path.basename(translation_path).startswith("reprise_"):
                faites = _lire_reprise(translation_path)
            elif only_pages is not None:
                with open(translation_path, encoding="utf-8") as f:
                    liste = json.load(f)["slides"]
                numeros = sorted(selection) if selection else range(1, len(liste) + 1)
                faites = dict(zip(numeros, liste))
            if faites is not None:
                if only_pages is not None:
                    faites = {n: v for n, v in faites.items() if n in only_pages}
                source = os.path.join(tmp, "partielle.json")
                with open(source, "w", encoding="utf-8") as f:
                    json.dump({"slides": [faites[n] for n in sorted(faites)]},
                              f, ensure_ascii=False)
            # Moteur NEUF à chaque rendu. Un moteur partagé faisait se recouvrir
            # deux rendus simultanés dans le même dossier temporaire : l'aperçu
            # d'une langue ressortait dans celui d'une autre.
            ok, msg = engines.new_engine("pptx").inject_translation(original_path,
                                                          source, out)
            if not ok:
                raise ValueError(f"Ré-injection PPTX échouée : {msg}")
        else:
            raise ValueError(f"Rendu à la demande non supporté pour .{ext}")
        if ext in ("docx", "pptx"):
            # Images traduites du document (option `images=1`), gardées à côté
            # de la traduction ; sans table, le rendu reste inchangé.
            _poser_images_fichier(out, images_document.charger_table(translation_path))
        with open(out, "rb") as f:
            return f.read()


# ── « Traduire quand même » une page illisible (étude ocr-file §6) ───────────
#
# Après la fin du travail, le client peut demander une seconde lecture,
# plus permissive, d'une page restée illisible. La page n'est débitée que si
# elle sort traduite. Le travail écrit dans une copie de la traduction, puis
# reporte la seule page traduite dans la traduction, sous le verrou des rendus.

_pages_en_cours: dict[str, set[int]] = {}
_pages_en_cours_garde = threading.Lock()


def pages_en_cours(translation_path: str) -> set[int]:
    with _pages_en_cours_garde:
        return set(_pages_en_cours.get(os.path.abspath(translation_path), ()))


def reserver_pages(translation_path: str, pages) -> set[int]:
    """Marque les pages en cours ; rend celles qui ne l'étaient pas déjà."""
    with _pages_en_cours_garde:
        en_cours = _pages_en_cours.setdefault(os.path.abspath(translation_path), set())
        nouvelles = set(pages) - en_cours
        en_cours |= nouvelles
        return nouvelles


def liberer_pages(translation_path: str, pages) -> None:
    cle = os.path.abspath(translation_path)
    with _pages_en_cours_garde:
        en_cours = _pages_en_cours.get(cle, set())
        en_cours -= set(pages)
        if not en_cours:
            _pages_en_cours.pop(cle, None)


def _debiter_une_page(doc_id: str, user_id: str, beta: bool) -> bool:
    """Débite une page au document, sous verrou ; Faux si rien ne la couvre."""
    resultat: list[bool] = []

    async def faire(db):
        if not beta:
            resultat.append(await ext_service.debiter(db, user_id, 1, doc_id))
            return
        from fastapi import HTTPException
        from sqlalchemy import select
        from app.models import User
        from app.models.beta import BetaUsage
        from app.services import beta as beta_service
        from app.services.beta_meter import BetaCost
        inscription = await beta_service.active_enrollment(
            db, await db.get(User, user_id), lock=True)
        if inscription is None:
            resultat.append(False)
            return
        try:
            await beta_service.check_cost(db, inscription, BetaCost("pdf", 1))
        except HTTPException:
            resultat.append(False)
            return
        ligne = (await db.execute(select(BetaUsage).where(
            BetaUsage.document_key == doc_id))).scalar_one_or_none()
        if ligne is None:
            beta_service.record(db, inscription.id, doc_id, BetaCost("pdf", 1))
        else:
            ligne.units = (0 if ligne.refunded else ligne.units) + 1
            ligne.refunded = False
        resultat.append(True)

    _dans_une_boucle_jetable(faire)
    return bool(resultat and resultat[0])


def mode_structure(translation_path: str) -> bool:
    """Vrai pour une traduction faite en mode structure (`debug`).

    Le suffixe `_debug`, posé par `translation_path_for` juste après le premier
    segment du nom, est la seule trace du mode qui survive ; on le lit à cet endroit précis
    (les suffixes suivants, `_img`, `_d<id>`, ne comptent pas)."""
    segments = os.path.basename(translation_path).split(".")[0].split("_")
    return len(segments) > 1 and segments[1] == "debug"


def pages_lues_sans_traduction(translation_path: str) -> set[int]:
    """Pages de scan lues (`ok`) dont aucun paragraphe n'est sorti traduit.

    Même critère que la pause (`pages_faites`) et que « traduire quand même » :
    une page rendue telle quelle n'est pas due."""
    lues = {n for n, i in ocr_pages.lister(translation_path).items() if i["statut"] == "ok"}
    if not lues:
        return set()
    try:
        with open(translation_path, encoding="utf-8") as f:
            pages = {p.get("page_num"): p for p in json.load(f).get("pages", [])}
    except (OSError, ValueError):
        return set()
    debug = mode_structure(translation_path)
    return {n for n in lues if not _page_traduite(pages.get(n), debug)}


def _page_traduite(page: dict | None, debug: bool) -> bool:
    return bool(page) and any((debug or e.get("tr_tagged"))
                              for e in page.get("elements", [])
                              if e.get("type") == "paragraph")


def _reporter_page(translation_path: str, page: int, nouvelle: dict, pdf: bytes | None,
                   debiter) -> bool:
    """Pose la page traduite puis la débite, sous le verrou d'écriture.

    Ordre voulu : rien n'est débité tant que la page et son statut `ok` ne
    sont pas enregistrés (un débit réussi a donc toujours sa page livrée).
    Débit refusé ou en erreur : la traduction et le statut précédents sont
    remis en place. Rend Faux si le débit est refusé (la page reste
    illisible). Une page déjà livrée entre-temps (autre demande du même
    processus) n'est ni reposée ni débitée une seconde fois.

    `pdf` None : page à texte (hors sélection incluse après coup), aucun
    état de lecture n'est écrit ; « déjà livrée » se lit dans `pages.json`."""
    with render_cache.verrou_traduction(translation_path).ecrire():
        ancien = ocr_pages.lire(translation_path, page)
        if (ancien or {}).get("statut") == "ok":
            return True
        with open(translation_path, "rb") as f:
            avant = f.read()
        donnees = json.loads(avant)
        if pdf is None and any(p.get("page_num") == page
                               for p in donnees.get("pages", [])):
            return True
        pages = [p for p in donnees.get("pages", []) if p.get("page_num") != page]
        donnees["pages"] = sorted(pages + [nouvelle], key=lambda p: p.get("page_num") or 0)

        def revenir():
            _remplacer(translation_path, page, avant)
            if ancien:
                ocr_pages.ecrire(translation_path, page, ancien["statut"], ancien.get("motif"))
            elif pdf is not None:
                ocr_pages.effacer(translation_path, page)

        try:
            _remplacer(translation_path, page, json.dumps(donnees, ensure_ascii=False).encode("utf-8"))
            if pdf is not None:
                ocr_pages.ecrire(translation_path, page, "ok", None, pdf)
            debitee = debiter()
        except BaseException:
            # Cause gardée au journal : un échec du retour arrière la masquerait.
            logging.getLogger(__name__).exception(
                "Report de la page %s échoué, retour arrière", page)
            revenir()
            raise
        if not debitee:
            revenir()
            return False
        try:
            ocr_pages.ecrire_choix(translation_path, [page], None)
        finally:
            render_cache.invalider(translation_path)
        return True


def _remplacer(translation_path: str, page: int, contenu: bytes) -> None:
    tmp = translation_path + f".p{page}.tmp"
    with open(tmp, "wb") as f:
        f.write(contenu)
    os.replace(tmp, translation_path)


def _traduire_page_illisible(doc_id: str, user_id: str, original_path: str,
                             translation_path: str, target_lang: str, page: int,
                             debug: bool, beta: bool) -> str:
    """Rend "ok", "illisible" (rien débité) ou "solde" (lue, non couverte)."""
    info = ocr_pages.lire(translation_path, page)
    if not info or info["statut"] != "illisible":
        return "ignoree"
    with ocr_file.tour():
        with fitz.open(original_path) as src:
            lecture = ocr.lire_page(src, page, forcee=True)
    if lecture.statut != "ok" or not lecture.pdf:
        return "illisible"
    dossier = tempfile.mkdtemp(prefix="traduire-", dir=os.path.dirname(translation_path))
    try:
        travail = os.path.join(dossier, "travail.json")
        with render_cache.verrou_traduction(translation_path).lire():
            shutil.copy2(translation_path, travail)
        pdf_v2_stream.translate_pdf_progressive(
            original_path, os.path.join(dossier, "rendu.pdf"), target_lang=target_lang,
            pages={page}, debug=debug, cache_path=travail,
            lecteur_ocr=lambda numero, *_: lecture if numero == page else None)
        with open(travail, encoding="utf-8") as f:
            nouvelle = next((p for p in json.load(f).get("pages", [])
                             if p.get("page_num") == page), None)
        if not _page_traduite(nouvelle, debug):
            return "illisible"
        if not _reporter_page(translation_path, page, nouvelle, lecture.pdf,
                              lambda: _debiter_une_page(doc_id, user_id, beta)):
            ocr_pages.ecrire(translation_path, page, "illisible", "solde")
            return "solde"
        return "ok"
    finally:
        shutil.rmtree(dossier, ignore_errors=True)


def _inclure_page(doc_id: str, user_id: str, original_path: str,
                  translation_path: str, target_lang: str, page: int,
                  debug: bool, beta: bool) -> str:
    """Traduit après coup une page laissée hors de la sélection. Rend "ok",
    "sans_texte" (enregistrée sans débit), "solde", un statut de lecture
    (page de scan illisible ou blanche : elle rejoint ce parcours) ou
    "ignoree" (déjà incluse)."""
    if ocr_pages.lire(translation_path, page):
        return "ignoree"
    with render_cache.verrou_traduction(translation_path).lire():
        with open(translation_path, encoding="utf-8") as f:
            if any(p.get("page_num") == page for p in json.load(f).get("pages", [])):
                return "ignoree"
    lecture = None
    if _lecture_par_page(translation_path):
        with fitz.open(original_path) as src:
            a_texte = bool(src[page - 1].get_text().strip())
        if not a_texte:
            with ocr_file.tour():
                with fitz.open(original_path) as src:
                    lecture = ocr.lire_page(src, page)
            if lecture.statut != "ok" or not lecture.pdf:
                ocr_pages.ecrire(translation_path, page, lecture.statut, lecture.motif)
                render_cache.invalider(translation_path)
                return lecture.statut
    dossier = None
    images = None
    try:
        dossier = tempfile.mkdtemp(prefix="inclure-", dir=os.path.dirname(translation_path))
        if not debug and lecture is None:
            # Ses images à texte partent avec elle, sans débit en plus ; elles
            # n'entrent dans la table du document qu'une fois la page payée.
            with open(original_path, "rb") as f:
                images = _images_du_travail(None, f.read(), "pdf", target_lang,
                                            translation_path, pages=[page], avance=0,
                                            persister=False)
        travail = os.path.join(dossier, "travail.json")
        with render_cache.verrou_traduction(translation_path).lire():
            shutil.copy2(translation_path, travail)
        pdf_v2_stream.translate_pdf_progressive(
            original_path, os.path.join(dossier, "rendu.pdf"), target_lang=target_lang,
            pages={page}, debug=debug, cache_path=travail, images_travail=images,
            lecteur_ocr=((lambda numero, *_: lecture if numero == page else None)
                         if lecture else None))
        with open(travail, encoding="utf-8") as f:
            nouvelle = next((p for p in json.load(f).get("pages", [])
                             if p.get("page_num") == page), None)
        pdf = lecture.pdf if lecture else None
        if not _page_traduite(nouvelle, debug) and not (images and images.traduites):
            # Rien à traduire, ni texte ni image : notée incluse, sans débit.
            _reporter_page(translation_path, page,
                           nouvelle or {"page_num": page, "elements": []},
                           pdf, lambda: True)
            return "sans_texte"

        def debiter():
            if not _debiter_une_page(doc_id, user_id, beta):
                return False
            if images is not None:
                images.reporter()
            return True

        if not _reporter_page(translation_path, page,
                              nouvelle or {"page_num": page, "elements": []}, pdf, debiter):
            return "solde"
        return "ok"
    finally:
        if images is not None:
            images.fermer()
        if dossier:
            shutil.rmtree(dossier, ignore_errors=True)


def run_traduire_pages_job(job_id: str, doc_id: str, user_id: str, original_path: str,
                           translation_path: str, target_lang: str, pages,
                           beta: bool = False) -> None:
    """Seconde lecture des pages illisibles choisies, ou inclusion des pages
    hors sélection, une à une."""
    debug = mode_structure(translation_path)
    restantes = set(pages)
    try:
        for page in sorted(pages):
            try:
                faire = (_traduire_page_illisible if ocr_pages.lire(translation_path, page)
                         else _inclure_page)
                issue = faire(doc_id, user_id, original_path, translation_path,
                              target_lang, page, debug, beta)
                logger.info("Traduire quand même : doc %s page %s → %s", doc_id, page, issue)
            except Exception:
                logger.exception("Traduire quand même : doc %s page %s en échec", doc_id, page)
            finally:
                liberer_pages(translation_path, [page])
                restantes.discard(page)
    finally:
        liberer_pages(translation_path, restantes)
        jobs.forget(job_id)
