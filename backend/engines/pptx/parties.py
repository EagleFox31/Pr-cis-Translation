"""Parties d'un paquet OPC (PPTX) : résolution des cibles de relations et
types de contenu. Partagé par l'extrait (`build_partial_pptx`) et
l'allègement de l'aperçu (`app.services.office.alleger_pptx`)."""
import re
from posixpath import join, normpath
from urllib.parse import unquote

_OVERRIDE = re.compile(rb'<Override\b[^>]*PartName="/([^"]+)"[^>]*/>')


def partie_visee(cible: str, source: str, presentes=None) -> str:
    """Nom dans le zip de la partie visée par `cible` depuis le dossier
    `source`. Une cible est normalement encodée (`image%201.png` pour
    « image 1.png »), mais certains outils écrivent le nom encodé tel quel dans
    le zip : on retient la forme qui existe, décodée d'abord. La norme OPC
    compare les noms sans la casse (`Image1.png` vise `image1.png`) : si
    aucune forme n'existe telle quelle, on cherche sans la casse."""
    def resoudre(c: str) -> str:
        return c.lstrip("/") if c.startswith("/") else normpath(join(source, c))
    decodee = resoudre(unquote(cible))
    if presentes is None or decodee in presentes:
        return decodee
    brute = resoudre(cible)
    if brute in presentes:
        return brute
    for forme in (decodee.lower(), brute.lower()):
        for nom in presentes:
            if nom.lower() == forme:
                return nom
    return decodee


def garder_overrides(content_types: bytes, gardees) -> bytes:
    """`[Content_Types].xml` sans les Override des parties absentes de
    `gardees` ; le PartName est comparé brut et décodé, sans la casse."""
    gardees = {g.lower() for g in gardees}

    def filtre(m):
        nom = m.group(1).decode("utf-8").lower()
        return m.group(0) if nom in gardees or unquote(nom) in gardees else b""
    return _OVERRIDE.sub(filtre, content_types)
