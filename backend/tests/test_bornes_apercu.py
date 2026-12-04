"""Bornes des aperçus page par page (revue de l'intégration 03/12).

- cache des aperçus assemblés borné en octets, pas seulement en nombre ;
- conversion de fond de l'original : file « à l'avance », abandon quand plus
  aucun lecteur ne sonde, refus de la file qui n'est pas un échec ;
- première fiche d'un chemin lue sous le budget des lectures ;
- page filigranée : rastérisation à refaire détectée avant le thread.
"""
import asyncio
import contextlib
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app.config as config  # noqa: E402
from app.services import memoire, office  # noqa: E402
from app.services import progressive_preview as pp  # noqa: E402
from app.services.file_libreoffice import ConversionAbandonnee  # noqa: E402

echecs = []


def ok(nom, cond, detail=""):
    print(("OK   " if cond else "ECHEC") + f"  {nom}" + (f"   [{detail}]" if not cond else ""))
    if not cond:
        echecs.append(nom)


def test_cache_borne_en_octets():
    avant = config.APERCU_ASSEMBLES_MAX_BYTES
    config.APERCU_ASSEMBLES_MAX_BYTES = 100
    pp._cache_assemblages.clear()
    pp._octets_assemblages = 0
    try:
        for i in range(3):
            pp._garder_assemblage((f"d{i}", "pdf"), b"x" * 40)
        ok("CACHE  total en octets sous le plafond",
           pp._octets_assemblages <= 100 and len(pp._cache_assemblages) == 2,
           f"{pp._octets_assemblages} {len(pp._cache_assemblages)}")
        ok("CACHE  le plus ancien part d'abord", ("d0", "pdf") not in pp._cache_assemblages)
        pp._garder_assemblage(("d1", "pdf", "v2"), b"y" * 10)
        ok("CACHE  un seul état par dossier, octets recomptés",
           ("d1", "pdf") not in pp._cache_assemblages and pp._octets_assemblages == 50,
           pp._octets_assemblages)
        pp._garder_assemblage(("gros", "pdf"), b"z" * 101)
        ok("CACHE  assemblage plus gros que le plafond : servi, pas gardé",
           ("gros", "pdf") not in pp._cache_assemblages and pp._octets_assemblages == 50)
        config.APERCU_ASSEMBLES_MAX_BYTES = None
        pp._garder_assemblage(("gros", "pdf"), b"z" * 1000)
        ok("CACHE  none : aucune limite de taille", ("gros", "pdf") in pp._cache_assemblages)
    finally:
        config.APERCU_ASSEMBLES_MAX_BYTES = avant
        pp._cache_assemblages.clear()
        pp._octets_assemblages = 0


class FausseFile:
    """Remplace la file LibreOffice : note les demandes, refuse sur ordre, et
    applique `abandon()` comme la vraie file le fait pendant l'attente."""

    def __init__(self):
        self.demandes = []
        self.pleine = False

    @contextlib.contextmanager
    def tour(self, a_l_avance=False, abandon=None):
        self.demandes.append((a_l_avance, abandon))
        if self.pleine:
            raise ConversionAbandonnee("file LibreOffice pleine")
        if abandon is not None and abandon():
            raise ConversionAbandonnee("fichier remplacé ou supprimé")
        yield


def test_conversion_de_fond():
    file, conv = FausseFile(), office.convert_to_pdf_bytes
    vraie_file, lectures = office.file_conversions, []
    office.file_conversions = file
    office.convert_to_pdf_bytes = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("stop"))
    try:
        h = "f" * 64
        office._echecs.pop(h, None)
        office._sondages[h] = time.monotonic()
        office._convertir_en_pages(lambda: lectures.append(1) or b"", h)
        a_l_avance, abandon = file.demandes[-1]
        ok("FOND  priorité « à l'avance », avec abandon", a_l_avance and abandon is not None)
        ok("FOND  fichier lu une fois le tour obtenu", lectures == [1], lectures)
        office._echecs.pop(h, None)

        file.pleine = True
        lectures.clear()
        office._convertir_en_pages(lambda: lectures.append(1) or b"", h)
        ok("FOND  file pleine : ni lecture ni échec enregistré",
           not lectures and h not in office._echecs, f"{lectures} {h in office._echecs}")
        file.pleine = False

        office._sondages[h] = time.monotonic() - office._ABANDON_SANS_SONDAGE_S - 1
        office._convertir_en_pages(lambda: lectures.append(1) or b"", h)
        ok("FOND  plus aucun sondage : abandonnée, sans lecture ni échec",
           not lectures and h not in office._echecs)

        vieux = "e" * 64
        office._echecs[vieux] = time.monotonic() - office._PAUSE_APRES_ECHEC - 1
        office._sondages[h] = time.monotonic()
        office._convertir_en_pages(lambda: b"", h)
        ok("FOND  échec : enregistré, les pauses écoulées sont purgées",
           h in office._echecs and vieux not in office._echecs)
        office._echecs.pop(h, None)
    finally:
        office.file_conversions, office.convert_to_pdf_bytes = vraie_file, conv


def test_fiche_sous_budget():
    dossier = tempfile.mkdtemp(prefix="borne-")
    chemin = os.path.join(dossier, "x.pptx")
    with open(chemin, "wb") as f:
        f.write(b"pas un pptx")
    pris, vraie_prise, vraie_fiche = [], memoire.lectures.prendre, office.fiche_du_chemin

    async def prendre(besoin, *a, **k):
        pris.append(besoin)
        return lambda: None
    memoire.lectures.prendre = prendre
    office.fiche_du_chemin = lambda c: None
    try:
        asyncio.run(office.fiche_du_chemin_bornee(chemin))
        ok("BUDGET  1re fiche : place prise pour la taille du fichier",
           pris == [os.path.getsize(chemin)], pris)
        st = os.stat(chemin)
        office._empreintes[(chemin, st.st_mtime_ns, st.st_size)] = "a" * 64
        office._formats["a" * 64] = (30, 960.0, 540.0)
        pris.clear()
        asyncio.run(office.fiche_du_chemin_bornee(chemin))
        ok("BUDGET  empreinte et format connus : aucune place", pris == [], pris)
    finally:
        memoire.lectures.prendre, office.fiche_du_chemin = vraie_prise, vraie_fiche


def test_filigrane_a_refaire():
    from app.api.translate import _filigrane_a_refaire
    dossier = tempfile.mkdtemp(prefix="wm-")
    page = os.path.join(dossier, "1.pdf")
    with open(page, "wb") as f:
        f.write(b"%PDF")
    ok("FILIGRANE  absent : à refaire", _filigrane_a_refaire(page))
    from app.api.translate import _A_RASTERISER, _lire_page_servie
    ok("FILIGRANE  lecture sans place : rend la main au lieu de rastériser",
       _lire_page_servie(page, True, False) is _A_RASTERISER)
    ok("FILIGRANE  page en clair : lue telle quelle", _lire_page_servie(page, False, False) == b"%PDF")
    wm = os.path.join(dossier, "1.wm.pdf")
    with open(wm, "wb") as f:
        f.write(b"%PDF")
    st = os.stat(page)
    os.utime(wm, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    ok("FILIGRANE  plus récent que la page : rien à refaire", not _filigrane_a_refaire(page))
    os.utime(wm, ns=(st.st_atime_ns, st.st_mtime_ns))
    ok("FILIGRANE  même date : à refaire", _filigrane_a_refaire(page))


if __name__ == "__main__":
    test_cache_borne_en_octets()
    test_conversion_de_fond()
    test_fiche_sous_budget()
    test_filigrane_a_refaire()
    print(f"  {'ECHEC' if echecs else 'OK'} test_bornes_apercu ({len(echecs)} échec(s))")
    sys.exit(1 if echecs else 0)
