"""Changements de page implicites autour des tableaux flottants.

Certains documents mettent en page une fiche par page avec un tableau flottant
calé sur la page (``w:tblpPr w:vertAnchor="page"``), suivi d'un simple
paragraphe vide : aucun saut de page, c'est la hauteur de la fiche qui pousse
la suite sur la page d'après. Quand la traduction allonge la fiche, LibreOffice
laisse alors la suite sur la même page et les fiches se posent l'une sur
l'autre (32 pages à l'original, 29 traduites, catalogue SAV PART MOBILITY).

On rend explicite le changement de page que l'original produisait déjà, et
seulement là où il est certain ou quasi certain :

- deux tableaux flottants larges dont les zones verticales se chevauchent ne
  peuvent pas partager une page sans se superposer ; ils étaient donc sur deux
  pages ;
- un tableau flottant dont les hauteurs minimales de lignes occupent déjà
  ``SEUIL_PAGE_PLEINE`` de la page ne laisse pas de place à la suite.

Le saut est posé en ``w:pageBreakBefore`` sur le paragraphe qui suit : s'il
était déjà en haut de page, la marque ne change rien au rendu de l'original.
"""
from lxml import etree

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'

# Part de la hauteur de page au-delà de laquelle un tableau flottant est tenu
# pour occuper toute la page (fiches du catalogue : 80 à 89 %).
SEUIL_PAGE_PLEINE = 0.8
# Largeur minimale (part de la zone de texte) pour exclure deux tableaux posés
# côte à côte.
SEUIL_LARGEUR = 0.5


def _w(tag):
    return f'{{{W}}}{tag}'


def _int(elem, attr, defaut=0):
    if elem is None:
        return defaut
    try:
        return int(elem.get(_w(attr)))
    except (TypeError, ValueError):
        return defaut


def _sections(body):
    """Pour chaque enfant du corps, les dimensions (hauteur de page, largeur de
    texte) de la section qui le contient. Une section se termine au paragraphe
    qui porte un ``w:sectPr`` ; la dernière est décrite par le ``w:sectPr`` du
    corps."""
    enfants = list(body)
    dims = [None] * len(enfants)
    debut = 0
    for i, enfant in enumerate(enfants):
        if enfant.tag == _w('sectPr'):
            sect = enfant
        elif enfant.tag == _w('p'):
            sect = enfant.find(f'{_w("pPr")}/{_w("sectPr")}')
        else:
            sect = None
        if sect is None and i < len(enfants) - 1:
            continue
        taille, marges = (sect.find(_w('pgSz')), sect.find(_w('pgMar'))) if sect is not None else (None, None)
        hauteur = _int(taille, 'h', 16838)
        largeur = _int(taille, 'w', 11906) - _int(marges, 'left') - _int(marges, 'right')
        for j in range(debut, i + 1):
            dims[j] = (hauteur, max(largeur, 1))
        debut = i + 1
    return enfants, dims


def _zone_flottante(tbl):
    """(haut, bas minimal, largeur) d'un tableau calé sur la page, sinon None."""
    if tbl.tag != _w('tbl'):
        return None
    pos = tbl.find(f'{_w("tblPr")}/{_w("tblpPr")}')
    if pos is None or pos.get(_w('vertAnchor')) != 'page' or pos.get(_w('tblpYSpec')):
        return None
    haut = _int(pos, 'tblpY')
    hauteur = sum(_int(h, 'val') for h in tbl.findall(f'{_w("tr")}/{_w("trPr")}/{_w("trHeight")}')
                  if h.get(_w('hRule')) != 'auto')
    largeur = sum(_int(c, 'w') for c in tbl.findall(f'{_w("tblGrid")}/{_w("gridCol")}'))
    return haut, haut + hauteur, largeur


def _vide(elem):
    """Paragraphe sans texte ni objet dessiné."""
    if elem.tag != _w('p'):
        return False
    if ''.join(t.text or '' for t in elem.iter(_w('t'))).strip():
        return False
    for tag in ('drawing', 'pict', 'object'):
        if elem.find(f'.//{_w(tag)}') is not None:
            return False
    return True


def _separe(elem, avant=True):
    """Saut de page ou fin de section déjà présents. ``avant=False`` ignore un
    ``w:pageBreakBefore`` : posé sur le paragraphe d'ancrage d'un tableau, il
    déplace ce tableau avec lui et ne le sépare pas de ce qui suit."""
    for br in elem.iter(_w('br')):
        if br.get(_w('type')) == 'page':
            return True
    if elem.find(f'.//{_w("sectPr")}') is not None:
        return True
    return avant and elem.find(f'.//{_w("pageBreakBefore")}') is not None


def _marquer(p):
    ppr = p.find(_w('pPr'))
    if ppr is None:
        ppr = etree.Element(_w('pPr'))
        p.insert(0, ppr)
    if ppr.find(_w('pageBreakBefore')) is not None:
        return False
    rang = 0
    for i, enfant in enumerate(ppr):
        if enfant.tag in (_w('pStyle'), _w('keepNext'), _w('keepLines')):
            rang = i + 1
    ppr.insert(rang, etree.Element(_w('pageBreakBefore')))
    return True


def expliciter_changements_de_page(body):
    """Pose ``w:pageBreakBefore`` là où l'original changeait de page par la seule
    hauteur d'un tableau flottant. Renvoie le nombre de marques posées."""
    enfants, dims = _sections(body)
    poses = 0
    for i, tbl in enumerate(enfants):
        zone = _zone_flottante(tbl)
        if zone is None:
            continue
        haut, bas, largeur = zone
        hauteur_page, largeur_texte = dims[i]
        # Paragraphes vides jusqu'au bloc suivant ; le premier est l'ancre du
        # tableau, sa propre marque éventuelle ne compte pas comme séparation.
        j = i + 1
        while j < len(enfants) and _vide(enfants[j]) and not _separe(enfants[j], avant=j > i + 1):
            j += 1
        if j >= len(enfants) or _separe(enfants[j], avant=j > i + 1):
            continue
        suivant = enfants[j]
        zone_suivante = _zone_flottante(suivant)
        if zone_suivante is not None:
            h2, b2, l2 = zone_suivante
            chevauche = haut < b2 and h2 < bas
            larges = min(largeur, l2) > SEUIL_LARGEUR * largeur_texte
            if not ((chevauche and larges) or bas >= SEUIL_PAGE_PLEINE * hauteur_page):
                continue
            # Le tableau suivant se place sur la page de son paragraphe d'ancrage.
            cible = enfants[j + 1] if j + 1 < len(enfants) and enfants[j + 1].tag == _w('p') else None
        elif suivant.tag == _w('p') and bas >= SEUIL_PAGE_PLEINE * hauteur_page:
            cible = suivant
        else:
            continue
        if cible is not None and not _separe(cible) and _marquer(cible):
            poses += 1
    return poses
