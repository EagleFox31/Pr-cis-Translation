"""Conversion en PDF pour l'aperçu — la couche qui décide de METTRE EN CACHE.

La conversion elle-même vit dans `engines.office` : c'est une capacité, pas une
politique. Ce module y ajoute ce qui relève de l'application — où conserver un
résultat, et quand ne pas le conserver.

L'aperçu côte-à-côte s'appuie sur pdf.js : pour obtenir un rendu EXACT des
formats non-PDF (DOCX, PPTX, TXT), on les convertit en PDF via LibreOffice
headless. La conversion ne sert QUE l'aperçu — le téléchargement garde le
format d'origine.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import threading
import time
import zipfile
from contextlib import contextmanager
from io import BytesIO
from typing import Callable

from app.config import ORIGINAL_SANS_LECTEUR_S, PREVIEW_CACHE_DIR, note
from app.core.files import get_file_hash
from app.services.file_libreoffice import ConversionAbandonnee, file_conversions
from engines.office import SOFFICE_PATH, preview_lock, prewarm

__all__ = ["SOFFICE_PATH", "preview_lock", "prewarm", "convert_to_pdf_bytes",
           "preparer_apercu", "preparer_apercu_async", "ConversionAbandonnee",
           "tour_conversion",
           "URGENTE", "A_L_AVANCE"]

# Priorités de la file LibreOffice (voir file_libreoffice).
URGENTE, A_L_AVANCE = file_conversions.URGENTE, file_conversions.A_L_AVANCE

if SOFFICE_PATH:
    note(logging.INFO, f"LibreOffice  ~  {SOFFICE_PATH}")
else:
    note(logging.WARNING, "LibreOffice introuvable : l'aperçu des formats "
                          "non-PDF sera indisponible.")


# Partie que tout document Office valide contient, par format.
_PARTIE_PRINCIPALE = {
    "docx": "word/document.xml",
    "pptx": "ppt/presentation.xml",
    "xlsx": "xl/workbook.xml",
}


def office_illisible(data: "bytes | str | os.PathLike", ext: str) -> bool:
    """Vrai si `data` n'est pas un document Office lisible pour `ext`.
    `data` est le contenu OU le chemin du fichier (relu sans le charger en
    mémoire).

    Un .docx/.pptx/.xlsx est une archive ZIP dont la table des matières est À
    LA FIN : un envoi coupé en route (réseau, redémarrage du serveur) donne un
    fichier qui a la bonne extension mais qu'aucun moteur ne peut ouvrir. Le
    refuser au dépôt évite un job qui échoue plus loin sur « File is not a zip
    file ». Les autres extensions ne sont pas concernées (Faux)."""
    partie = _PARTIE_PRINCIPALE.get(ext)
    if partie is None:
        return False
    try:
        source = BytesIO(data) if isinstance(data, (bytes, bytearray)) else data
        with zipfile.ZipFile(source) as archive:
            return partie not in archive.namelist()
    except (zipfile.BadZipFile, ValueError, OSError, EOFError):
        return True


def convert_to_pdf_bytes(file_bytes: bytes, ext: str,
                         use_cache: bool = True, tour_pris: bool = False,
                         priorite: int = URGENTE) -> bytes:
    """Convertit un document en PDF (bytes) pour l'aperçu. Les PDF sont
    renvoyés tels quels. Lève une exception si la conversion échoue.

    `use_cache=False` pour les documents JETABLES et uniques — le PPTX partiel
    d'un job, qui change à chaque diapositive traduite : le mettre en cache
    emplirait `_previews` d'un fichier par état intermédiaire, dont aucun ne
    resservira jamais.

    Toute conversion passe par la file LibreOffice. `priorite` : URGENTE par
    défaut (un écran l'attend) ; A_L_AVANCE pour un rendu de fond (aucun écran
    n'attend : il passe après les urgentes, et se refuse si la file est
    pleine, `ConversionAbandonnee`). `tour_pris` : l'appelant a déjà son tour
    (voir `tour_conversion`, pour le code asynchrone qui ne doit pas bloquer
    de thread à l'attendre, et `preparer_apercu`).
    """
    if ext == "pdf":
        return file_bytes

    if tour_pris:
        tour = contextlib.nullcontext
    else:
        def tour():
            return file_conversions.tour(a_l_avance=priorite == A_L_AVANCE)
    if not use_cache:
        with tour():
            return _convertir(file_bytes, ext)

    file_hash = get_file_hash(file_bytes)
    os.makedirs(PREVIEW_CACHE_DIR, exist_ok=True)
    cache_path = os.path.join(PREVIEW_CACHE_DIR, f"{file_hash}.pdf")
    data = _lire_cache(cache_path)
    if data is not None:
        return data

    # Un verrou PAR FICHIER : trois demandes simultanées du même document
    # (aperçu ouvert deux fois, onglets) lançaient trois conversions complètes
    # l'une après l'autre — 3 × 40 s sur un gros PPTX. La deuxième et la
    # troisième attendent la première et repartent avec son résultat.
    # Le tour de file se prend AVANT le verrou du fichier : une conversion à
    # l'avance qui attend ne retient pas une demande urgente du même fichier.
    with tour(), _verrou_fichier(file_hash):
        data = _lire_cache(cache_path)
        if data is not None:
            return data
        # Gros PPTX : chaque page est rangée dès que son paquet est converti,
        # quelle que soit la route qui a lancé la conversion (`fiche_original`).
        data = _convertir(file_bytes, ext,
                          on_pages=lambda pages: _ranger_pages(file_hash, pages))
        _ecrire_cache(cache_path, data)
    _borner_cache()
    return data


def _ecrire_cache(cache_path: str, data: bytes) -> None:
    tmp = f"{cache_path}.{threading.get_ident()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, cache_path)   # jamais un PDF à moitié écrit lu ailleurs


def _borner_cache() -> None:
    from app.services.stockage import limiter_apercus
    limiter_apercus()


# Le deck ENTIER d'un seul tenant a coûté 1 494 Mo à LibreOffice sur 75
# diapositives (docs/etude-apercu-par-page.md), assez pour tuer le serveur à
# 1 Go ; une diapositive seule : ~300 Mo, soit ~16 Mo de plus par diapositive.
# Jusqu'à ce seuil (~600 Mo), le deck est converti d'un coup, bien plus vite ;
# au-delà, une diapositive à la fois.
DIAPOS_D_UN_COUP = 20
# Chaque conversion paie un coût fixe (démarrage de LibreOffice, import des
# masques) : 10 diapositives coûtent à peine plus qu'une seule. Pic mesuré sur
# le TSA : 300–360 Mo par lot de 10 (docs/etude-apercu-original-par-page.md).
DIAPOS_PAR_CONVERSION = 10
# Le premier paquet, plus court : c'est lui qui fixe l'attente de la première
# page au dépôt (seuil 15 s). TSA, conversion seule : ~9,8 s avec une diapo
# contre ~15,4 s avec 5 (docs/etude-apercu-original-par-page.md, « Premier paquet »).
DIAPOS_PREMIER_PAQUET = 1


def _paquets(total: int) -> list[tuple[int, int]]:
    """Bornes (début, fin) incluses des paquets : un premier de
    `DIAPOS_PREMIER_PAQUET`, puis des paquets de `DIAPOS_PAR_CONVERSION`."""
    bornes, debut, taille = [], 1, max(1, DIAPOS_PREMIER_PAQUET)
    while debut <= total:
        fin = min(total, debut + taille - 1)
        bornes.append((debut, fin))
        debut, taille = fin + 1, max(1, DIAPOS_PAR_CONVERSION)
    return bornes


def _convertir(file_bytes: bytes, ext: str, on_pages=None) -> bytes:
    """`on_pages(dict num -> PDF d'une page)` : appelé après chaque paquet
    quand le deck est converti par paquets (plus de `DIAPOS_D_UN_COUP`)."""
    from engines.office import convert_to_pdf
    if ext != "pptx":
        return convert_to_pdf(file_bytes, ext)
    nb = _nb_diapos(file_bytes)
    if nb <= DIAPOS_D_UN_COUP:
        rendu = convert_to_pdf(figer_numeros(alleger_pptx(file_bytes),
                                             _premier_numero(file_bytes)), ext)
        # Page n = diapositive n : une diapositive masquée, que LibreOffice
        # n'exporte pas, décalerait toutes les suivantes. Le découpage, lui,
        # la remplace par une page blanche.
        if nb <= 1 or _nb_pages(rendu) == nb:
            return rendu
    return _pptx_par_diapos(file_bytes, convert_to_pdf, on_pages)


def _nb_pages(pdf: bytes) -> int:
    import fitz
    try:
        with fitz.open(stream=pdf, filetype="pdf") as doc:
            return doc.page_count
    except Exception:
        return -1


def _nb_diapos(file_bytes: bytes) -> int:
    """Diapositives présentes dans l'archive, sans la décompresser (l'aperçu
    progressif convertit des decks d'une seule diapositive, un par page)."""
    try:
        with zipfile.ZipFile(BytesIO(file_bytes)) as archive:
            return sum(1 for n in archive.namelist()
                       if re.fullmatch(r"ppt/slides/slide\d+\.xml", n))
    except (zipfile.BadZipFile, ValueError, OSError, EOFError):
        return 0


def _pptx_par_diapos(file_bytes: bytes, convert_to_pdf, on_pages=None,
                     deja=None) -> bytes:
    """Un PPTX converti par paquets (`_paquets`), puis
    réassemblé : le PDF du deck entier, sans son pic de mémoire.

    Une diapositive masquée, que LibreOffice n'exporte pas, est remplacée par
    une page blanche à sa place : la page n reste la diapositive n, comme dans
    l'aperçu progressif.

    `on_pages` reçoit, après chaque paquet, ses pages une à une (mêmes octets
    de page que le PDF final) ; une erreur de sa part n'arrête rien.

    `deja(debut, fin)` : les pages d'un paquet déjà rangées (une conversion
    reprise), ou None ; un paquet complet n'est pas reconverti."""
    import tempfile
    import fitz
    import engines
    eng = engines.new_engine("pptx")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        source = os.path.join(td, "source.pptx")
        with open(source, "wb") as f:
            f.write(file_bytes)
        try:
            eng._extract_zip(source)
            total = eng.slide_count()
            premier = _premier_numero(file_bytes)
            lot_path = os.path.join(td, "lot.pptx")
            blanches: list[int] = []   # positions finales (0-based), croissantes
            with fitz.open() as sortie:
                for debut, fin in _paquets(total):
                    faites = deja(debut, fin) if deja is not None else None
                    if faites is not None:
                        for page in faites:
                            with fitz.open(stream=page, filetype="pdf") as une:
                                sortie.insert_pdf(une)
                        continue
                    nums = set(range(debut, fin + 1))
                    eng.build_partial_pptx(lot_path, max(nums), only_slides=nums)
                    with open(lot_path, "rb") as f:
                        partiel = f.read()
                    masquees = _diapos_masquees(partiel)
                    if len(masquees) != len(nums):
                        masquees = [False] * len(nums)
                    rendu = convert_to_pdf(figer_numeros(alleger_pptx(partiel),
                                                         premier + debut - 1), "pptx")
                    with fitz.open(stream=rendu, filetype="pdf") as lot:
                        if lot.page_count == len(nums):
                            masquees = [False] * len(nums)
                        elif lot.page_count == 0:
                            masquees = [True] * len(nums)
                        elif lot.page_count != masquees.count(False):
                            raise ValueError(f"{lot.page_count} page(s) rendue(s) "
                                             f"pour {len(nums)} diapositive(s)")
                        blanches += [debut - 1 + i for i, m in enumerate(masquees) if m]
                        if on_pages is not None:
                            ref = (sortie[0].rect if sortie.page_count
                                   else lot[0].rect if lot.page_count else None)
                            _signaler_pages(on_pages, lot, debut, masquees, ref)
                        sortie.insert_pdf(lot)
                if sortie.page_count == 0:
                    raise ValueError(f"aucune page rendue pour {total} diapositive(s)")
                if sortie.page_count + len(blanches) != total:
                    raise ValueError(f"{sortie.page_count} page(s) rendue(s) "
                                     f"pour {total} diapositive(s)")
                largeur, hauteur = sortie[0].rect.width, sortie[0].rect.height
                for position in blanches:   # croissantes : positions finales
                    sortie.new_page(pno=position, width=largeur, height=hauteur)
                return sortie.tobytes(garbage=3, deflate=True)
        finally:
            eng._cleanup_temp()


def _signaler_pages(on_pages, lot, debut: int, masquees: list[bool], ref) -> None:
    """Pages d'un paquet, une par fichier : diapositive `debut + i` ; une
    masquée devient une page blanche au format `ref` (comme dans le PDF final)."""
    import fitz
    try:
        pages: dict[int, bytes] = {}
        j = 0
        for i, masquee in enumerate(masquees):
            with fitz.open() as une:
                if masquee:
                    if ref is None:
                        continue
                    une.new_page(width=ref.width, height=ref.height)
                else:
                    une.insert_pdf(lot, from_page=j, to_page=j)
                    j += 1
                pages[debut + i] = une.tobytes(garbage=3, deflate=True)
        on_pages(pages)
    except Exception as exc:   # l'aperçu page par page ne casse pas la conversion
        logging.getLogger(__name__).warning("Pages de l'original non rangées : %s", exc)


_RELATION = re.compile(rb"<Relationship\b[^>]*>")


def _attribut(balise: bytes, nom: bytes) -> str | None:
    m = re.search(rb"\b" + nom + rb'="([^"]*)"', balise)
    return m.group(1).decode("utf-8") if m else None


def _cibles(contenu: bytes, rels: str, presents) -> list[tuple[bytes, str]]:
    """(balise, partie visée) de chaque relation interne d'un fichier .rels ;
    la partie est nommée comme dans le zip (`partie_visee`)."""
    from posixpath import dirname
    from engines.pptx.parties import partie_visee
    source = dirname(dirname(rels))          # ppt/slides/_rels/x.rels -> ppt/slides
    sortie = []
    for balise in _RELATION.findall(contenu):
        cible = _attribut(balise, b"Target")
        if cible is None or _attribut(balise, b"TargetMode") == "External":
            continue
        sortie.append((balise, partie_visee(cible, source, presents)))
    return sortie


def _rels_de(partie: str) -> str:
    from posixpath import basename, dirname, join
    return join(dirname(partie), "_rels", basename(partie) + ".rels")


def alleger_pptx(data: bytes) -> bytes:
    """Le PPTX sans les modèles de mise en page qu'aucune de ses diapositives
    n'utilise, ni les parties devenues orphelines : le rendu est le même.

    LibreOffice importe chaque modèle même inutilisé ; un deck à 54 modèles
    dont 4 servent coûtait 12 s par conversion au lieu de 4
    (docs/etude-apercu-original-par-page.md). Aperçu seulement : le fichier
    traduit livré n'est jamais allégé. En cas de doute, `data` tel quel."""
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            noms = archive.namelist()
            presents = set(noms)
            utilises: set[str] = set()
            for n in noms:
                if re.fullmatch(r"ppt/slides/_rels/slide\d+\.xml\.rels", n):
                    utilises |= {p for _, p in _cibles(archive.read(n), n, presents)
                                 if p.startswith("ppt/slideLayouts/")}
            modifies: dict[str, bytes] = {}
            for n in noms:
                if not re.fullmatch(r"ppt/slideMasters/_rels/slideMaster\d+\.xml\.rels", n):
                    continue
                contenu = archive.read(n)
                retires = set()
                for balise, partie in _cibles(contenu, n, presents):
                    if partie.startswith("ppt/slideLayouts/") and partie not in utilises:
                        contenu = contenu.replace(balise, b"")
                        retires.add(_attribut(balise, b"Id"))
                if not retires:
                    continue
                masque = n.replace("_rels/", "")[:-len(".rels")]
                xml = archive.read(masque)
                xml = re.sub(rb"<p:sldLayoutId\b[^>]*/>",
                             lambda m: b"" if _attribut(m.group(0), b"r:id") in retires
                             else m.group(0), xml)
                modifies[n], modifies[masque] = contenu, xml
            if not modifies:
                return data

            def lire(n: str) -> bytes:
                return modifies[n] if n in modifies else archive.read(n)

            # Parties encore atteintes depuis la racine, une fois les modèles retirés.
            gardees = {"[Content_Types].xml"}
            a_voir = ["_rels/.rels"]
            while a_voir:
                rels = a_voir.pop()
                if rels in gardees or rels not in presents:
                    continue
                gardees.add(rels)
                for _, partie in _cibles(lire(rels), rels, presents):
                    if partie in presents and partie not in gardees:
                        gardees.add(partie)
                        a_voir.append(_rels_de(partie))
            from engines.pptx.parties import garder_overrides
            types = garder_overrides(archive.read("[Content_Types].xml"), gardees)
            modifies["[Content_Types].xml"] = types
            sortie = BytesIO()
            with zipfile.ZipFile(sortie, "w", zipfile.ZIP_DEFLATED) as allege:
                for n in noms:
                    if n in gardees:
                        allege.writestr(n, lire(n))
            return sortie.getvalue()
    except Exception as exc:   # un aperçu un peu plus lent vaut mieux qu'aucun
        logging.getLogger(__name__).warning("Allègement du PPTX impossible : %s", exc)
        return data


def _parties_diapos(archive: zipfile.ZipFile) -> list[str | None]:
    """Partie XML de chaque diapositive, dans l'ordre de présentation."""
    cibles = {_attribut(b, b"Id"): p
              for b, p in _cibles(archive.read("ppt/_rels/presentation.xml.rels"),
                             "ppt/_rels/presentation.xml.rels", set(archive.namelist()))}
    liste = re.search(rb"<p:sldIdLst>(.*?)</p:sldIdLst>",
                      archive.read("ppt/presentation.xml"), re.S)
    return [cibles.get(_attribut(balise, b"r:id"))
            for balise in re.findall(rb"<p:sldId\b[^>]*>", liste.group(1) if liste else b"")]


def _diapos_masquees(data: bytes) -> list[bool]:
    """Pour chaque diapositive, dans l'ordre de présentation : masquée ?"""
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            sortie = []
            for partie in _parties_diapos(archive):
                debut = archive.read(partie)[:4096] if partie else b""
                sld = re.search(rb"<p:sld\b[^>]*>", debut)
                sortie.append(bool(sld and re.search(rb'\bshow="(0|false)"', sld.group(0))))
            return sortie
    except Exception:
        return []


def _premier_numero(data: bytes) -> int:
    """Numéro affiché sur la 1re diapositive (`firstSlideNum`, 1 par défaut)."""
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            m = re.search(rb"<p:presentation\b[^>]*>", archive.read("ppt/presentation.xml"))
            valeur = _attribut(m.group(0), b"firstSlideNum") if m else None
            return int(valeur) if valeur is not None else 1
    except Exception:
        return 1


_NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
_NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def figer_numeros(data: bytes, premier: int) -> bytes:
    """Le PPTX où chaque diapositive affiche son numéro en dur :
    `premier` pour la 1re de ce fichier, puis +1 par diapositive.

    LibreOffice numérote d'après la position dans le fichier converti et ignore
    `firstSlideNum` (bug 115611) : un lot de diapositives 11 à 20 afficherait
    1 à 10. Les zones de texte des modèles et masques qui portent le numéro sont
    copiées sur chaque diapositive, numéro écrit, puis retirées du modèle ;
    les champs des diapositives elles-mêmes sont figés aussi. Aperçu seulement.
    En cas de doute, `data` tel quel."""
    try:
        from lxml import etree
        with zipfile.ZipFile(BytesIO(data)) as archive:
            presents = set(archive.namelist())
            if not any(archive.read(n).count(b'type="slidenum"')
                       for n in presents if n.endswith(".xml") and n.startswith("ppt/slide")):
                return data
            arbres: dict[str, etree._Element] = {}

            def arbre(n: str):
                if n not in arbres:
                    arbres[n] = etree.fromstring(archive.read(n))
                return arbres[n]

            def cible(partie: str, dossier: str) -> str | None:
                rels = _rels_de(partie)
                if rels not in presents:
                    return None
                for _, p in _cibles(archive.read(rels), rels, presents):
                    if p.startswith(dossier) and p in presents:
                        return p
                return None

            def masque(racine) -> bool:   # formes du modèle / masque cachées ?
                return racine.get("showMasterSp") in ("0", "false")

            def porteurs(n: str) -> list:
                """Zones de texte (hors espaces réservés, qui ne s'affichent pas
                sur les diapositives) de premier niveau portant le numéro."""
                arbre_sp = arbre(n).find(f"{{{_NS_P}}}cSld/{{{_NS_P}}}spTree")
                if arbre_sp is None:
                    return []
                return [sp for sp in arbre_sp.findall(f"{{{_NS_P}}}sp")
                        if sp.find(f"{{{_NS_P}}}nvSpPr/{{{_NS_P}}}nvPr/{{{_NS_P}}}ph") is None
                        and sp.find(f".//{{{_NS_A}}}fld[@type='slidenum']") is not None]

            def figer(element, numero: int) -> None:
                for fld in element.iter(f"{{{_NS_A}}}fld"):
                    if fld.get("type") != "slidenum":
                        continue
                    run = etree.Element(f"{{{_NS_A}}}r")
                    rpr = fld.find(f"{{{_NS_A}}}rPr")
                    if rpr is not None:
                        run.append(rpr)
                    etree.SubElement(run, f"{{{_NS_A}}}t").text = str(numero)
                    fld.getparent().replace(fld, run)

            parties = _parties_diapos(archive)
            if not parties or None in parties:
                return data
            sources: set[str] = set()
            for position, partie in enumerate(parties):
                numero = premier + position
                diapo = arbre(partie)
                formes = []
                modele = cible(partie, "ppt/slideLayouts/")
                if modele and not masque(diapo):
                    maitre = cible(modele, "ppt/slideMasters/")
                    if maitre and not masque(arbre(modele)):
                        formes += porteurs(maitre)
                        sources.add(maitre)
                    formes += porteurs(modele)
                    sources.add(modele)
                arbre_sp = diapo.find(f"{{{_NS_P}}}cSld/{{{_NS_P}}}spTree")
                if formes and arbre_sp is not None:
                    # Une relation propre au modèle (lien, image) n'existe pas
                    # dans la diapositive : on n'y touche pas.
                    if any(k.startswith(f"{{{_NS_R}}}")
                           for f in formes for e in f.iter() for k in e.attrib):
                        return data
                    ids = [int(i) for i in diapo.xpath("//@id")
                           if str(i).isdigit()] or [0]
                    rang = next((i for i, e in enumerate(arbre_sp)
                                 if e.tag not in (f"{{{_NS_P}}}nvGrpSpPr",
                                                  f"{{{_NS_P}}}grpSpPr")), len(arbre_sp))
                    for k, forme in enumerate(formes):   # derrière le contenu
                        copie = etree.fromstring(etree.tostring(forme))
                        cnv = copie.find(f"{{{_NS_P}}}nvSpPr/{{{_NS_P}}}cNvPr")
                        if cnv is not None:
                            cnv.set("id", str(max(ids) + 1 + k))
                        figer(copie, numero)
                        arbre_sp.insert(rang + k, copie)
                figer(diapo, numero)
            for n in sources:
                for sp in porteurs(n):
                    sp.getparent().remove(sp)
            sortie = BytesIO()
            with zipfile.ZipFile(sortie, "w", zipfile.ZIP_DEFLATED) as fige:
                for n in archive.namelist():
                    fige.writestr(n, etree.tostring(arbres[n], xml_declaration=True,
                                                    encoding="UTF-8", standalone=True)
                                  if n in arbres else archive.read(n))
            return sortie.getvalue()
    except Exception as exc:   # un numéro faux vaut mieux qu'aucun aperçu
        logging.getLogger(__name__).warning("Numéros de diapositive non figés : %s", exc)
        return data


def preparer_apercu(chemin: str, ext: str,
                    abandon: "Callable[[], bool] | None" = None,
                    tour_pris: bool = False) -> None:
    """Convertit à l'avance un fichier déposé, pour que l'aperçu le retrouve en
    cache. Passe APRÈS les conversions urgentes ; le fichier n'est lu qu'à son
    tour (la file ne retient aucun octet). Lève `ConversionAbandonnee` si la
    file est pleine ou si `abandon()` dit que le fichier est remplacé.

    `tour_pris` : l'appelant (`preparer_apercu_async`) a déjà son tour."""
    tour = (contextlib.nullcontext() if tour_pris
            else file_conversions.tour(a_l_avance=True, abandon=abandon))
    with tour:
        with open(chemin, "rb") as f:
            donnees = f.read()
        convert_to_pdf_bytes(donnees, ext, tour_pris=True)


async def preparer_apercu_async(chemin: str, ext: str,
                                abandon: "Callable[[], bool] | None" = None) -> None:
    """`preparer_apercu` sans thread bloqué à attendre son tour : la coroutine
    attend, seule la conversion (tour pris) s'exécute dans un thread."""
    async with file_conversions.tour_async(a_l_avance=True, abandon=abandon):
        await asyncio.to_thread(preparer_apercu, chemin, ext, abandon, True)


def _en_cache(file_bytes: bytes, ext: str, use_cache: bool) -> bool:
    """Vrai si la conversion n'a rien à lancer : un PDF, ou un résultat déjà en
    cache (il se sert sans passer par la file)."""
    if ext == "pdf":
        return True
    if not use_cache:
        return False
    cache_path = os.path.join(PREVIEW_CACHE_DIR, f"{get_file_hash(file_bytes)}.pdf")
    return os.path.exists(cache_path)


@contextlib.asynccontextmanager
async def tour_conversion(file_bytes: bytes, ext: str, use_cache: bool = True,
                          priorite: int = URGENTE):
    """Prend, depuis une coroutine, le tour de conversion LibreOffice SANS
    occuper de thread, puis rend `tour_pris` à passer à `convert_to_pdf_bytes`
    (exécuté dans un thread, tour déjà pris). Sans conversion à lancer (PDF ou
    déjà en cache), aucun tour n'est pris et `tour_pris` est faux.

        async with tour_conversion(data, ext) as tour_pris:
            pdf = await run_in_threadpool(convert_to_pdf_bytes, data, ext,
                                          tour_pris=tour_pris)
    """
    # L'empreinte d'un gros fichier se calcule dans un thread : dans la boucle,
    # elle figerait toute l'application le temps du calcul.
    if ext == "pdf" or await asyncio.to_thread(_en_cache, file_bytes, ext,
                                               use_cache):
        yield False
        return
    async with file_conversions.tour_async(a_l_avance=priorite == A_L_AVANCE):
        yield True


def _lire_cache(cache_path: str) -> bytes | None:
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    # Servi = récent : la borne du cache efface d'abord les plus anciens.
    try:
        os.utime(cache_path)
    except OSError:
        pass
    return data


_verrous: dict[str, list] = {}          # hash -> [verrou, nombre d'utilisateurs]
_verrous_mutex = threading.Lock()


@contextmanager
def _verrou_fichier(file_hash: str):
    with _verrous_mutex:
        entree = _verrous.setdefault(file_hash, [threading.Lock(), 0])
        entree[1] += 1
    try:
        with entree[0]:
            yield
    finally:
        with _verrous_mutex:
            entree[1] -= 1
            if entree[1] == 0:
                _verrous.pop(file_hash, None)


# ── Original servi page par page (docs/etude-apercu-original-par-page.md) ────
# Un gros PPTX met 40 à 110 s à se convertir, alors que son premier paquet de
# 10 diapositives est prêt en ~10 s. Chaque page est donc rangée dans
# `<empreinte>.pages/<n>.pdf` dès que son paquet est converti ; le lecteur lit
# une fiche puis les pages prêtes, comme pour la traduction.

_PAGE = re.compile(r"(\d+)\.pdf")
_conversions: dict[str, threading.Thread] = {}   # empreinte -> conversion en cours
_echecs: dict[str, float] = {}                   # empreinte -> heure de l'échec
_conversions_mutex = threading.Lock()
# Après un échec, on ne relance pas à chaque lecture de la fiche : le lecteur
# retombe sur la conversion d'un bloc, qui dira l'erreur.
_PAUSE_APRES_ECHEC = 60.0
# File LibreOffice pleine : la conversion de fond est refusée sans que ce soit
# une erreur. Elle se relance au sondage suivant, mais pas avant cette pause :
# chaque essai redécompresse le deck.
_PAUSE_FILE_PLEINE = 10.0
_reprises: dict[str, float] = {}                 # empreinte -> pas de relance avant
# Dernière fiche demandée par un lecteur : empreinte -> heure (monotone).
_regards: dict[str, float] = {}


def dossier_pages(file_hash: str) -> str:
    return os.path.join(PREVIEW_CACHE_DIR, f"{file_hash}.pages")


def _ranger_pages(file_hash: str, pages: dict[int, bytes]) -> None:
    from app.services.progressive_preview import ecrire_atomiquement
    dossier = dossier_pages(file_hash)
    os.makedirs(dossier, exist_ok=True)
    for num, octets in sorted(pages.items()):
        ecrire_atomiquement(os.path.join(dossier, f"{num}.pdf"), octets)


def versions_pages(dossier: str) -> dict[str, int]:
    """Pages présentes dans `dossier` -> date d'écriture (ns)."""
    versions = {}
    try:
        noms = os.listdir(dossier)
    except OSError:
        return versions
    for nom in noms:
        m = _PAGE.fullmatch(nom)
        if not m:
            continue
        try:
            versions[str(int(m.group(1)))] = os.stat(os.path.join(dossier, nom)).st_mtime_ns
        except OSError:
            continue
    return versions


def _decouper(pdf: bytes, file_hash: str, deja: set[int]) -> None:
    """Range les pages du PDF entier qui manquent au dossier (PDF converti
    avant cette tranche, ou dossier purgé)."""
    import fitz
    pages = {}
    with fitz.open(stream=pdf, filetype="pdf") as doc:
        for i in range(doc.page_count):
            if i + 1 in deja:
                continue
            with fitz.open() as une:
                une.insert_pdf(doc, from_page=i, to_page=i)
                pages[i + 1] = une.tobytes(garbage=3, deflate=True)
    _ranger_pages(file_hash, pages)


def _pages_rangees(file_hash: str):
    """`deja` de `_pptx_par_diapos` : les pages d'un paquet déjà dans le
    dossier, ou None s'il en manque une."""
    dossier = dossier_pages(file_hash)

    def deja(debut: int, fin: int) -> list[bytes] | None:
        pages = []
        for n in range(debut, fin + 1):
            try:
                with open(os.path.join(dossier, f"{n}.pdf"), "rb") as f:
                    pages.append(f.read())
            except OSError:
                return None
        return pages
    return deja


def _sans_lecteur(file_hash: str) -> bool:
    if ORIGINAL_SANS_LECTEUR_S is None:
        return False
    return time.monotonic() - _regards.get(file_hash, 0.0) > ORIGINAL_SANS_LECTEUR_S


def _convertir_par_lots(file_bytes: bytes, file_hash: str, cache_path: str) -> bytes:
    """Le deck entier, un tour de file LibreOffice PAR LOT, en priorité « à
    l'avance » : une conversion urgente passe entre deux lots au lieu
    d'attendre la fin du deck. Les paquets déjà rangés ne sont pas refaits.

    Pas de `_verrou_fichier` : une demande urgente du même fichier le tient
    pendant son tour, et attendrait ce fil, qui attendrait la file. Elle
    convertit donc en parallèle ; ce fil s'arrête avant son lot suivant dès
    que son PDF est en cache (`ConversionAbandonnee`), ou que plus personne ne
    regarde."""
    from engines.office import convert_to_pdf

    def abandon() -> bool:
        return os.path.exists(cache_path) or _sans_lecteur(file_hash)

    def convertir_lot(data: bytes, ext: str) -> bytes:
        with file_conversions.tour(a_l_avance=True, abandon=abandon):
            return convert_to_pdf(data, ext)
    return _pptx_par_diapos(file_bytes, convertir_lot,
                            on_pages=lambda pages: _ranger_pages(file_hash, pages),
                            deja=_pages_rangees(file_hash))


def _convertir_en_pages(file_bytes: bytes, file_hash: str) -> None:
    cache_path = os.path.join(PREVIEW_CACHE_DIR, f"{file_hash}.pdf")
    journal = logging.getLogger(__name__)
    try:
        pdf = _lire_cache(cache_path)
        if pdf is None:
            os.makedirs(PREVIEW_CACHE_DIR, exist_ok=True)
            try:
                pdf = _convertir_par_lots(file_bytes, file_hash, cache_path)
            except ConversionAbandonnee:
                pdf = _lire_cache(cache_path)   # fini par une demande urgente ?
                if pdf is None:
                    if not _sans_lecteur(file_hash):   # donc file pleine
                        _reprises[file_hash] = time.monotonic() + _PAUSE_FILE_PLEINE
                    journal.info("Original page par page %s : arrêté avant son lot "
                                 "suivant (personne ne regarde, ou file pleine)", file_hash[:8])
                    return
            else:
                if not os.path.exists(cache_path):
                    _ecrire_cache(cache_path, pdf)
                    _borner_cache()
        deja = {int(n) for n in versions_pages(dossier_pages(file_hash))}
        n_pages = _nb_pages(pdf)
        if len(deja) < n_pages:
            _decouper(pdf, file_hash, deja)
        # Diapositive orpheline (dans l'archive, hors de la présentation) :
        # comptée mais jamais rendue. Le total suit le PDF obtenu, sinon la
        # fiche resterait incomplète et relancerait la conversion sans fin.
        fmt = _formats.get(file_hash)
        if fmt is not None and n_pages < fmt[0]:
            _formats[file_hash] = (n_pages, *fmt[1:])
        _echecs.pop(file_hash, None)
    except Exception as exc:
        _echecs[file_hash] = time.monotonic()
        journal.warning("Original page par page : %s", exc)
    finally:
        with _conversions_mutex:
            if _conversions.get(file_hash) is threading.current_thread():
                _conversions.pop(file_hash, None)


def _peut_lancer(file_hash: str) -> bool:
    """Verrou `_conversions_mutex` tenu : aucune conversion en cours, ni en
    pause après un échec ou une file pleine."""
    en_cours = _conversions.get(file_hash)
    if en_cours is not None and en_cours.is_alive():
        return False
    maintenant = time.monotonic()
    if maintenant < _reprises.get(file_hash, 0.0):
        return False
    echec = _echecs.get(file_hash)
    return echec is None or maintenant - echec >= _PAUSE_APRES_ECHEC


def _lancer(file_bytes: bytes, file_hash: str) -> None:
    """Une seule conversion par document, même si plusieurs lecteurs
    demandent sa fiche en même temps."""
    with _conversions_mutex:
        if not _peut_lancer(file_hash):
            return
        _reprises.pop(file_hash, None)
        t = threading.Thread(target=_convertir_en_pages, args=(file_bytes, file_hash),
                             name=f"original-{file_hash[:8]}", daemon=True)
        _conversions[file_hash] = t
        t.start()


def fiche_original(file_bytes: bytes, ext: str, file_hash: str | None = None) -> dict | None:
    """Fiche de l'original servi page par page, au format de
    `/partial/{job}/pages` ; lance la conversion si elle n'a pas lieu.

    None : document servi d'un bloc (pas un PPTX, ou un deck assez petit pour
    être converti d'un coup, déjà rapide). `echec` : la conversion a échoué,
    le lecteur retombe sur la conversion d'un bloc. Les routes passent par
    `fiche_du_chemin` ; cette enveloppe sert aux tests du service."""
    if ext != "pptx":
        return None
    return fiche_par_empreinte(file_hash or get_file_hash(file_bytes), lambda: file_bytes)


# Format de chaque deck déjà lu : empreinte -> (diapos, largeur, hauteur).
# Le lecteur sonde la fiche toutes les 2 s ; le contenu d'une empreinte ne
# change pas, le fichier n'est donc relu que pour lancer la conversion.
_formats: dict[str, tuple[int, float | None, float | None]] = {}


def _a_lancer(file_hash: str) -> bool:
    """Vrai si `_lancer` démarrerait une conversion : évite de relire le
    fichier quand elle tourne déjà ou qu'elle est en pause."""
    with _conversions_mutex:
        return _peut_lancer(file_hash)


def _noter_regard(file_hash: str) -> None:
    """Un lecteur regarde ce document (voir `_sans_lecteur`)."""
    maintenant = time.monotonic()
    if len(_regards) > 256 and ORIGINAL_SANS_LECTEUR_S is not None:
        for h, t in list(_regards.items()):
            if maintenant - t > ORIGINAL_SANS_LECTEUR_S:
                _regards.pop(h, None)
    _regards[file_hash] = maintenant


def fiche_par_empreinte(file_hash: str, lire) -> dict | None:
    """`fiche_original` d'un PPTX connu par son empreinte. `lire()` rend son
    contenu ; il n'est appelé qu'à la première fiche, puis pour lancer une
    conversion, jamais à chaque sondage."""
    fmt = _formats.get(file_hash)
    contenu = None
    if fmt is None:
        contenu = lire()
        total = _nb_diapos(contenu)
        if total <= DIAPOS_D_UN_COUP:
            fmt = (total, None, None)
        else:
            from app.services.progressive_preview import taille_diapositive
            fmt = (total, *taille_diapositive(BytesIO(contenu)))
        if len(_formats) > 256:
            _formats.clear()
        _formats[file_hash] = fmt
    total, largeur, hauteur = fmt
    if total <= DIAPOS_D_UN_COUP:
        return None
    versions = versions_pages(dossier_pages(file_hash))
    pretes = sorted(int(n) for n in versions if 1 <= int(n) <= total)
    if len(pretes) < total:
        _noter_regard(file_hash)
        if _a_lancer(file_hash):
            _lancer(contenu if contenu is not None else lire(), file_hash)
    else:
        try:   # servi = récent : la borne du cache efface d'abord les plus anciens
            os.utime(os.path.join(PREVIEW_CACHE_DIR, f"{file_hash}.pdf"))
        except OSError:
            pass
    return {"total": total, "largeur": largeur, "hauteur": hauteur,
            "pretes": pretes, "versions": {str(n): versions[str(n)] for n in pretes},
            "filigranees": [], "empreinte": file_hash,
            "echec": len(pretes) < total and file_hash in _echecs
                     and file_hash not in _conversions}


_empreintes: dict[tuple, str] = {}   # (chemin, mtime, taille) -> empreinte


def empreinte_fichier(chemin: str, contenu: bytes | None = None) -> str:
    """Empreinte d'un fichier stocké, sans le relire ni le rehacher à chaque
    sondage du lecteur (toutes les 2 s, pour un deck de plusieurs Mo)."""
    st = os.stat(chemin)
    cle = (chemin, st.st_mtime_ns, st.st_size)
    empreinte = _empreintes.get(cle)
    if empreinte is None:
        if contenu is None:
            with open(chemin, "rb") as f:
                contenu = f.read()
        empreinte = get_file_hash(contenu)
        if len(_empreintes) > 256:
            _empreintes.clear()
        _empreintes[cle] = empreinte
    return empreinte


def lire_fichier(chemin: str) -> bytes:
    with open(chemin, "rb") as f:
        return f.read()


def fiche_du_chemin(chemin: str) -> dict | None:
    """Fiche d'un PPTX stocké. À la première fiche, le fichier est lu UNE fois
    pour l'empreinte, le format et le lancement (même contenu pour les trois) ;
    ensuite, ni relu ni rehaché. OSError si le fichier a disparu."""
    lu: list[bytes] = []

    def lire() -> bytes:
        if not lu:
            lu.append(lire_fichier(chemin))
        return lu[0]
    st = os.stat(chemin)
    empreinte = _empreintes.get((chemin, st.st_mtime_ns, st.st_size))
    if empreinte is None:
        empreinte = empreinte_fichier(chemin, lire())
    return fiche_par_empreinte(empreinte, lire)


def page_original(file_hash: str, n: int) -> bytes | None:
    """PDF de la page `n` de l'original, None si elle n'est pas encore prête."""
    chemin = os.path.join(dossier_pages(file_hash), f"{n}.pdf")
    try:
        with open(chemin, "rb") as f:
            return f.read()
    except OSError:
        return None
