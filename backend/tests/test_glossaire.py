"""Glossaire du document : fixé sur le texte ENTIER avant la première page.

Vérifie, sans aucun appel réseau (modèle FACTICE) :
  • la fiche transporte description + glossaire, et une fiche d'avant le
    glossaire reste lisible ;
  • chaque lot ne reçoit QUE les entrées dont le terme y figure, et la
    description reste dans le message système (cache) ;
  • un mot à deux sens donne deux entrées, jamais contrôlées en fin de
    traduction ;
  • l'écart au glossaire déclenche une reprise ; un autre sens gardé tel quel
    n'est pas compté comme correction ;
  • l'extraction en échec ne bloque rien ; fusion et arbitrage.

Exécution :  cd backend && venv/Scripts/python.exe tests/test_glossaire.py
"""
from __future__ import annotations
import json
import sys
from types import SimpleNamespace

import racine  # noqa: F401  -- met backend/ sur le chemin

from engines import runtags, translation_ai                   # noqa: E402

translation_ai._client_deepseek = lambda: object()   # jamais appelé : `_appel` est factice


def _rep(contenu: str):
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="stop", message=SimpleNamespace(content=contenu))])


def _traducteur(appel):
    tr = translation_ai.TranslatorAI()
    tr._appel = appel
    return tr


GLOSSAIRE = [
    {"source": "gerbeur", "sens": "chariot de manutention", "cible": "stacker"},
    {"source": "charge", "sens": "poids porté par le chariot", "cible": "load"},
    {"source": "charge", "sens": "dépense d'une facture", "cible": "expense"},
    {"source": "IA", "sens": "intelligence artificielle", "cible": "AI"},
]


def run() -> int:
    checks = []

    def ok(nom, cond, detail=""):
        checks.append((nom, bool(cond), detail))

    # ── Fiche : jonction / séparation ───────────────────────────────────────
    fiche = runtags.joindre_fiche("Manuel de cariste.", GLOSSAIRE)
    desc, entrees = runtags.separer_fiche(fiche)
    ok("FICHE  description et glossaire se séparent",
       desc == "Manuel de cariste." and entrees == GLOSSAIRE, str(entrees)[:120])
    ok("FICHE  une fiche d'avant le glossaire reste lisible",
       runtags.separer_fiche("Ancienne fiche.") == ("Ancienne fiche.", []))
    ok("FICHE  glossaire illisible : description gardée, aucune entrée",
       runtags.separer_fiche("D." + runtags._GLOSSAIRE_SEP + "{pas du json")
       == ("D.", []))
    ok("FICHE  sans entrée, la fiche est la description seule",
       runtags.joindre_fiche("D.", []) == "D.")

    # ── Correspondance des termes ───────────────────────────────────────────
    lot = runtags.glossaire_pour(GLOSSAIRE, "[[0]]Les gerbeurs de l'hébergeur[[/0]]")
    ok("TERME  « gerbeur » trouve « gerbeurs »",
       [e["source"] for e in lot] == ["gerbeur"], str(lot))
    ok("TERME  « gerbeur » ne trouve pas « hébergeur »",
       runtags.glossaire_pour(GLOSSAIRE, "Un hébergeur") == [])
    ok("TERME  un sigle doit former un mot entier",
       runtags.glossaire_pour(GLOSSAIRE, "Iasi, ville") == []
       and len(runtags.glossaire_pour(GLOSSAIRE, "L'IA aide")) == 1)
    deux = runtags.glossaire_pour(GLOSSAIRE, "La charge maximale")
    ok("TERME  mot à deux sens : les deux entrées partent avec leur sens",
       len(deux) == 2 and "dépense" in runtags.bloc_glossaire(deux), str(deux))

    # ── Contrôle de fin : seuls les termes à un seul sens ───────────────────
    univ = runtags.glossaire_univoque(GLOSSAIRE)
    ok("CONTROLE  un mot à deux sens n'est jamais contrôlé",
       [e["source"] for e in univ] == ["gerbeur", "IA"], str(univ))
    ok("CONTROLE  un nom gardé tel quel (cible = source) n'est pas contrôlé",
       runtags.glossaire_univoque(
           [{"source": "Renault", "sens": "marque", "cible": "Renault"}]) == [])
    ok("CONTROLE  terme oublié : écart signalé",
       runtags.ecarts_glossaire("Le gerbeur roule", "The gerbeur moves", univ)
       == [GLOSSAIRE[0]])
    ok("CONTROLE  cible accordée (pluriel) : pas d'écart",
       runtags.ecarts_glossaire("Les gerbeurs roulent", "The stackers move",
                                univ) == [])
    ok("CONTROLE  terme absent de la source : pas d'écart",
       runtags.ecarts_glossaire("La charge", "The fee", univ) == [])

    # ── Lot : le glossaire ne voyage que s'il sert ──────────────────────────
    vus = []

    def appel_lot(messages, model, max_tokens, cb):
        vus.append(messages)
        return _rep(json.dumps({"translations": [
            {"id": "a", "translated_text": "[[0]]The stacker moves[[/0]]"}]}))

    tr = _traducteur(appel_lot)
    batch = [{"id": "a", "text": "[[0]]Le gerbeur roule[[/0]]"}]
    tr._translate_batch(batch, "en", None, passes=0, cadre={"fiche": fiche})
    systeme = next((m["content"] for m in vus[0] if m["role"] == "system"), "")
    user = vus[0][-1]["content"]
    ok("LOT  la description est dans le message système",
       "Manuel de cariste." in systeme and "<<GLOSSAIRE>>" not in systeme)
    ok("LOT  l'entrée utile est jointe au lot",
       "GLOSSAIRE DU DOCUMENT" in user and "stacker" in user, user[:200])
    ok("LOT  les entrées absentes du lot n'y sont pas",
       "expense" not in user and "« IA »" not in user)
    ok("LOT  la traduction est écrite", batch[0].get("translated_text")
       == "[[0]]The stacker moves[[/0]]", str(batch))

    vus.clear()
    tr._translate_batch([{"id": "a", "text": "[[0]]Bonjour[[/0]]"}], "en",
                        None, passes=0, cadre={"fiche": fiche})
    ok("LOT  aucun terme présent : aucun bloc glossaire",
       "GLOSSAIRE DU DOCUMENT" not in vus[0][-1]["content"])

    # ── fiche_document : extraction, fusion, arbitrage, échec ───────────────
    def appel_fiche(reponses_termes, arbitrage=None, compteur=None):
        def appel(messages, model, max_tokens, cb):
            c = messages[0]["content"]
            if compteur is not None:
                compteur.append(c[:40])
            if "Ne traduis RIEN" in c:
                return _rep(json.dumps({"fiche": "Manuel." + (
                    " AVEC TERMES" if "termes PROPRES" in c else "")}))
            if "plusieurs traductions" in c:
                if arbitrage is None:
                    raise RuntimeError("arbitrage indisponible")
                return _rep(json.dumps({"termes": arbitrage}))
            r = reponses_termes.pop(0)
            if isinstance(r, Exception):
                raise r
            return _rep(json.dumps({"termes": r}))
        return appel

    # Deux morceaux : un texte long force la découpe.
    p1, p2 = "Le gerbeur porte la charge. " * 200, "La charge de la facture. " * 200
    rep = [[{"source": "gerbeur", "sens": "chariot", "cible": "stacker"},
            {"source": "charge", "sens": "poids porté", "cible": "load"}],
           [{"source": "charge", "sens": "dépense", "cible": "expense"},
            {"source": "Gerbeur", "sens": "chariot", "cible": "Stacker"}]]
    arb = [{"source": "charge", "sens": "poids porté", "cible": "load"},
           {"source": "charge", "sens": "dépense", "cible": "expense"}]
    tr = _traducteur(appel_fiche(rep, arb))
    f = tr.fiche_document(["Titre"], [p1[:300]], "en", textes_complets=[p1, p2])
    d, g = runtags.separer_fiche(f)
    ok("FICHE_DOC  description sans les termes quand le glossaire existe",
       d == "Manuel.", d)
    ok("FICHE_DOC  même terme, même cible : une seule entrée",
       sum(runtags._nu(e["source"]) == "gerbeur" for e in g) == 1, str(g))
    ok("FICHE_DOC  deux sens arbitrés : deux entrées gardées",
       sorted(e["cible"] for e in g if e["source"] == "charge")
       == ["expense", "load"], str(g))

    rep = [[{"source": "projet", "sens": "plan", "cible": "project"}],
           [{"source": "projet", "sens": "plan", "cible": "scheme"}]]
    arb = [{"source": "projet", "sens": "plan", "cible": "project"}]
    tr = _traducteur(appel_fiche(rep, arb))
    _, g = runtags.separer_fiche(tr.fiche_document(
        ["T"], ["x"], "en", textes_complets=["Le projet. " * 800, "Un projet. " * 800]))
    ok("FICHE_DOC  deux traductions d'une même notion : une seule gardée",
       [e["cible"] for e in g] == ["project"], str(g))

    rep = [[{"source": "projet", "sens": "plan", "cible": "project"}],
           [{"source": "projet", "sens": "plan", "cible": "scheme"}]]
    tr = _traducteur(appel_fiche(rep, None))
    _, g = runtags.separer_fiche(tr.fiche_document(
        ["T"], ["x"], "en", textes_complets=["Le projet. " * 800, "Un projet. " * 800]))
    ok("FICHE_DOC  arbitrage en échec : les variantes restent, rien ne casse",
       sorted(e["cible"] for e in g) == ["project", "scheme"], str(g))

    rep = [RuntimeError("réseau"), RuntimeError("réseau")]
    tr = _traducteur(appel_fiche(rep))
    f = tr.fiche_document(["T"], ["x"], "en",
                          textes_complets=["Le projet. " * 800, "Un projet. " * 800])
    ok("FICHE_DOC  extraction en échec : description AVEC termes, sans glossaire",
       f == "Manuel. AVEC TERMES", f)

    appels = []
    tr = _traducteur(appel_fiche([], compteur=appels))
    f = tr.fiche_document(["T"], ["court"], "en", textes_complets=[])
    ok("FICHE_DOC  texte vide : un seul appel (description avec termes)",
       f == "Manuel. AVEC TERMES" and len(appels) == 1, f"{f} {appels}")

    nombreux = ["Paragraphe %d. " % i + "mot " * 400 for i in range(200)]
    morceaux = tr._morceaux_glossaire(nombreux)
    ok("FICHE_DOC  un gros document est plafonné en morceaux",
       len(morceaux) <= tr._GLOSSAIRE_MORCEAUX
       and all(len(m) <= tr._GLOSSAIRE_MORCEAU + 50 for m in morceaux),
       f"{len(morceaux)} morceaux")
    ok("FICHE_DOC  l'échantillon couvre tout le document",
       "Paragraphe 0." in morceaux[0] and "Paragraphe 199." in morceaux[-1])

    # ── PowerPoint : reprise sur écart ; autre sens gardé non compté ────────
    from app.services import translation_runner as appmod

    class _Faux:
        def __init__(self, corrige):
            self.corrige, self.consignes = corrige, []

        def _translate_batch(self, batch, target_lang, cb=None, **kw):
            for b in batch:
                self.consignes.append(b.get("consigne", ""))
                if self.corrige:
                    b["translated_text"] = b["translated_text"].replace(
                        "gerbeur", "stacker")
            return True

    class _Moteur:
        def __init__(self):
            self.reinjections = []

        def inject_slide(self, sn, tmap):
            self.reinjections.append(sn)

    def slides():
        return {1: {"text_elements": [{"id": "a", "text": "[[0]]Le gerbeur roule[[/0]]",
                                       "translated_text": "[[0]]The gerbeur moves[[/0]]"}]},
                2: {"text_elements": [{"id": "b", "text": "[[0]]La charge[[/0]]",
                                       "translated_text": "[[0]]The fee[[/0]]"}]}}

    vrai = appmod.ai_translator
    try:
        for corrige in (True, False):
            faux, moteur, s = _Faux(corrige), _Moteur(), slides()
            appmod.ai_translator = faux
            n, touchees = appmod._coherence_document(s, moteur, "en", None,
                                                     fiche=fiche)
            if corrige:
                ok("PPTX  l'écart au glossaire est repris, seul",
                   len(faux.consignes) == 1
                   and "GLOSSAIRE DU DOCUMENT" in faux.consignes[0]
                   and "stacker" in faux.consignes[0], str(faux.consignes))
                ok("PPTX  la diapo corrigée est annoncée et réinjectée",
                   n == 1 and touchees == [1] and moteur.reinjections == [1],
                   f"n={n} {touchees} {moteur.reinjections}")
                ok("PPTX  le mot à deux sens n'est pas repris",
                   s[2]["text_elements"][0]["translated_text"] == "[[0]]The fee[[/0]]")
                ok("PPTX  la consigne ne reste pas dans le JSON",
                   "consigne" not in s[1]["text_elements"][0])
            else:
                ok("PPTX  autre sens gardé tel quel : rien d'annoncé",
                   n == 0 and touchees == [] and moteur.reinjections == [],
                   f"n={n} {touchees}")
    finally:
        appmod.ai_translator = vrai

    # ── PDF : même contrôle sur les pages ───────────────────────────────────
    import os, re, shutil, tempfile
    import fitz
    from engines.pdf import stream, translate as pdftr

    lex = {"le": "the", "consulat": "consulate", "est": "is",
           "ouvert": "open", "ferme": "closed", "charge": "fee", "la": "the"}
    reprises, fiches_vues = [], []

    def batch_pdf(self, batch, target_lang, cb=None, *a, **k):
        for b in batch:
            consigne = b.get("consigne") or ""
            if consigne:
                reprises.append(consigne)
            fiches_vues.append(((k.get("cadre") or {}).get("fiche") or ""))
            out = re.sub(r"(?<!\[)\b[\w']+\b(?!\])",
                         lambda m: lex.get(m.group(0).lower(), m.group(0)),
                         b["text"])
            if "GLOSSAIRE DU DOCUMENT" in consigne:
                out = out.replace("consulate", "consular office")
            b["translated_text"] = out
        return True

    fiche_pdf = runtags.joindre_fiche("Avis consulaire.", [
        {"source": "consulat", "sens": "bureau consulaire",
         "cible": "consular office"},
        {"source": "charge", "sens": "frais", "cible": "fee"},
        {"source": "charge", "sens": "poids", "cible": "load"}])
    texte_complet = []
    sauve = (translation_ai.TranslatorAI._translate_batch,
             translation_ai.TranslatorAI.fiche_document)
    translation_ai.TranslatorAI._translate_batch = batch_pdf

    def fiche_factice(self, titres, textes, lang, *a, textes_complets=None, **k):
        texte_complet.append(textes_complets)
        return fiche_pdf
    translation_ai.TranslatorAI.fiche_document = fiche_factice
    tmp = tempfile.mkdtemp(prefix="glossaire_pdf_")
    try:
        src = os.path.join(tmp, "o.pdf")
        doc = fitz.open()
        for t in ("Le consulat est ouvert.", "La charge est ferme."):
            doc.new_page(width=400, height=300).insert_text((30, 60), t, fontsize=12)
        doc.save(src)
        doc.close()
        out = os.path.join(tmp, "out.pdf")
        stream.translate_pdf_progressive(
            src, out, target_lang="en", cache_path=os.path.join(tmp, "c.json"),
            partial_path=os.path.join(tmp, "p.pdf"), on_event=lambda e: None)
        with fitz.open(out) as d:
            p1, p2 = d[0].get_text(), d[1].get_text()
        ok("PDF  la fiche reçoit le texte intégral des pages",
           texte_complet and texte_complet[0]
           and "consulat" in " ".join(texte_complet[0]), str(texte_complet)[:120])
        ok("PDF  l'écart au glossaire est repris, seul",
           len(reprises) == 1 and "consular office" in reprises[0], str(reprises))
        ok("PDF  la page livrée porte le terme du glossaire",
           "consular office" in p1, p1)
        ok("PDF  le mot à deux sens n'est pas repris", "fee" in p2, p2)
    finally:
        (translation_ai.TranslatorAI._translate_batch,
         translation_ai.TranslatorAI.fiche_document) = sauve
        shutil.rmtree(tmp, ignore_errors=True)

    echecs = [c for c in checks if not c[1]]
    for nom, bon, detail in checks:
        print(("OK   " if bon else "ECHEC") + " " + nom
              + ("" if bon or not detail else f"  -> {detail}"))
    print(f"\n{len(checks) - len(echecs)}/{len(checks)} vérifications")
    return 1 if echecs else 0


if __name__ == "__main__":
    sys.exit(run())
