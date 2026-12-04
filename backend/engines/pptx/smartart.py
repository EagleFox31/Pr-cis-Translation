"""SmartArt : le dessin mis en cache doit dire la même chose que le modèle.

Un SmartArt garde ses textes dans `dataN.xml` (le modèle, seul traduit) et une
copie déjà dessinée dans `drawingN.xml`. LibreOffice, et donc l'aperçu, comme la
plupart des visionneuses, n'affichent que ce dessin : sans recopie, le SmartArt
restait en langue d'origine. PowerPoint, lui, le recalcule à la modification.

Le `modelId` d'une forme du dessin ne désigne pas toujours l'élément dont elle
affiche le texte (« Sep » dessiné pour l'élément « 1 ») : la correspondance se
fait donc par le texte d'origine du paragraphe. Voir docs/etude-smartart-dessin.md.
"""
from __future__ import annotations

from pathlib import Path

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
DSP = "http://schemas.microsoft.com/office/drawing/2008/diagram"
_NS = {"a": A, "dsp": DSP}


def _noeuds(p) -> list:
    return p.xpath(".//a:t", namespaces=_NS)


def releve(root) -> list[list[str]]:
    """Textes de chaque `a:t`, paragraphe par paragraphe, dans l'ordre du document."""
    return [[t.text or "" for t in _noeuds(p)] for p in root.iter(f"{{{A}}}p")]


def table(avant: list[list[str]], root_apres) -> dict[str, list[str]]:
    """Texte d'origine d'un paragraphe -> textes traduits de ses `a:t`.

    La réinjection n'ajoute ni ne retire de paragraphe : on apparie par rang.
    Un même texte d'origine garde la première traduction rencontrée.
    """
    apres = releve(root_apres)
    tab: dict[str, list[str]] = {}
    if len(avant) != len(apres):
        return tab
    for a, b in zip(avant, apres):
        cle = "".join(a)
        if cle.strip() and a != b and cle not in tab:
            tab[cle] = b
    return tab


def recopier(dessin_root, tab: dict[str, list[str]]) -> bool:
    """Écrit la traduction dans chaque paragraphe du dessin qui a un équivalent.

    Même découpage en `a:t` : texte par texte (la mise en forme de chaque run
    suit). Sinon tout va dans le premier. Sans équivalent : rien ne change.
    """
    par_coeur = {}
    for cle, val in tab.items():
        par_coeur.setdefault(cle.strip(), val)
    modifie = False
    for p in dessin_root.iter(f"{{{A}}}p"):
        noeuds = _noeuds(p)
        cle = "".join(t.text or "" for t in noeuds)
        cible = tab.get(cle)
        if cible is None:
            cible = par_coeur.get(cle.strip()) if cle.strip() else None
            if cible is not None:
                cible = ["".join(cible)]        # découpage inconnu : un seul bloc
        if cible is None:
            continue
        if len(noeuds) == len(cible):
            for t, texte in zip(noeuds, cible):
                t.text = texte
        else:
            noeuds[0].text = "".join(cible)
            for t in noeuds[1:]:
                t.text = ""
        modifie = True
    return modifie


def chemin_dessin(data_root, rels_tree, base: Path) -> Path | None:
    """Partie `drawingN.xml` d'un modèle : `dsp:dataModelExt/@relId` désigne
    sa relation dans les relations de la diapositive."""
    rel_ids = data_root.xpath(".//dsp:dataModelExt/@relId", namespaces=_NS)
    if not rel_ids:
        return None
    for rel in rels_tree.getroot():
        if rel.get("Id") == rel_ids[0] and rel.get("Target"):
            return (base / rel.get("Target")).resolve()
    return None
