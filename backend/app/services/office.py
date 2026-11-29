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

import logging
import os
import re
import threading
import zipfile
from contextlib import contextmanager
from io import BytesIO

from app.config import PREVIEW_CACHE_DIR, note
from app.core.files import get_file_hash
from engines.office import SOFFICE_PATH, preview_lock, prewarm

__all__ = ["SOFFICE_PATH", "preview_lock", "prewarm", "convert_to_pdf_bytes"]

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


def office_illisible(data: bytes, ext: str) -> bool:
    """Vrai si `data` n'est pas un document Office lisible pour `ext`.

    Un .docx/.pptx/.xlsx est une archive ZIP dont la table des matières est À
    LA FIN : un envoi coupé en route (réseau, redémarrage du serveur) donne un
    fichier qui a la bonne extension mais qu'aucun moteur ne peut ouvrir. Le
    refuser au dépôt évite un job qui échoue plus loin sur « File is not a zip
    file ». Les autres extensions ne sont pas concernées (Faux)."""
    partie = _PARTIE_PRINCIPALE.get(ext)
    if partie is None:
        return False
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            return partie not in archive.namelist()
    except (zipfile.BadZipFile, ValueError, OSError, EOFError):
        return True


def convert_to_pdf_bytes(file_bytes: bytes, ext: str,
                         use_cache: bool = True) -> bytes:
    """Convertit un document en PDF (bytes) pour l'aperçu. Les PDF sont
    renvoyés tels quels. Lève une exception si la conversion échoue.

    `use_cache=False` pour les documents JETABLES et uniques — le PPTX partiel
    d'un job, qui change à chaque diapositive traduite : le mettre en cache
    emplirait `_previews` d'un fichier par état intermédiaire, dont aucun ne
    resservira jamais.
    """
    if ext == "pdf":
        return file_bytes

    if not use_cache:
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
    with _verrou_fichier(file_hash):
        data = _lire_cache(cache_path)
        if data is not None:
            return data
        data = _convertir(file_bytes, ext)
        tmp = f"{cache_path}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, cache_path)   # jamais un PDF à moitié écrit lu ailleurs
    from app.services.stockage import limiter_apercus
    limiter_apercus()
    return data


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


def _convertir(file_bytes: bytes, ext: str) -> bytes:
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
    return _pptx_par_diapos(file_bytes, convert_to_pdf)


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


def _pptx_par_diapos(file_bytes: bytes, convert_to_pdf) -> bytes:
    """Un PPTX converti `DIAPOS_PAR_CONVERSION` diapositives à la fois, puis
    réassemblé : le PDF du deck entier, sans son pic de mémoire.

    Une diapositive masquée, que LibreOffice n'exporte pas, est remplacée par
    une page blanche à sa place : la page n reste la diapositive n, comme dans
    l'aperçu progressif."""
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
                for debut in range(1, total + 1, DIAPOS_PAR_CONVERSION):
                    nums = set(range(debut, min(total, debut + DIAPOS_PAR_CONVERSION - 1) + 1))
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


_RELATION = re.compile(rb"<Relationship\b[^>]*>")


def _attribut(balise: bytes, nom: bytes) -> str | None:
    m = re.search(rb"\b" + nom + rb'="([^"]*)"', balise)
    return m.group(1).decode("utf-8") if m else None


def _cibles(contenu: bytes, rels: str) -> list[tuple[bytes, str]]:
    """(balise, partie visée) de chaque relation interne d'un fichier .rels."""
    from posixpath import dirname, join, normpath
    from urllib.parse import unquote
    source = dirname(dirname(rels))          # ppt/slides/_rels/x.rels -> ppt/slides
    sortie = []
    for balise in _RELATION.findall(contenu):
        cible = _attribut(balise, b"Target")
        if cible is None or _attribut(balise, b"TargetMode") == "External":
            continue
        cible = unquote(cible)
        partie = cible.lstrip("/") if cible.startswith("/") else normpath(join(source, cible))
        sortie.append((balise, partie))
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
                    utilises |= {p for _, p in _cibles(archive.read(n), n)
                                 if p.startswith("ppt/slideLayouts/")}
            modifies: dict[str, bytes] = {}
            for n in noms:
                if not re.fullmatch(r"ppt/slideMasters/_rels/slideMaster\d+\.xml\.rels", n):
                    continue
                contenu = archive.read(n)
                retires = set()
                for balise, partie in _cibles(contenu, n):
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
                for _, partie in _cibles(lire(rels), rels):
                    if partie in presents and partie not in gardees:
                        gardees.add(partie)
                        a_voir.append(_rels_de(partie))
            types = re.sub(rb'<Override\b[^>]*PartName="/([^"]+)"[^>]*/>',
                           lambda m: m.group(0) if m.group(1).decode("utf-8") in gardees
                           else b"", archive.read("[Content_Types].xml"))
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
                             "ppt/_rels/presentation.xml.rels")}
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
                for _, p in _cibles(archive.read(rels), rels):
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
