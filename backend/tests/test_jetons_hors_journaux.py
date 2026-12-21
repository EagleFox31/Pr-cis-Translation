"""Aucun jeton ne s'écrit dans un journal d'accès.

Trois jetons voyagent dans l'adresse, faute d'autre moyen : le jeton d'accès du
flux de progression (`EventSource` n'envoie pas d'en-tête), le lien de
vérification d'e-mail et le lien de désabonnement. Le journal de l'application
ne garde que le chemin. Restent les deux journaux d'accès : celui d'uvicorn,
coupé, et celui de nginx, dont le format ne garde ni la query ni le `Referer`
(une page ouverte par un lien à jeton le renvoie dans ses requêtes suivantes).
"""
import os
import re
import unittest

import racine  # noqa: F401

_RACINE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
NGINX = os.path.join(_RACINE, "frontend", "nginx.conf")
ENTREE = os.path.join(_RACINE, "backend", "docker-entrypoint.sh")

# Variables nginx qui portent la query ou une adresse complète.
_AVEC_QUERY = ("$request", "$request_uri", "$args", "$query_string",
               "$http_referer", "$arg_")


def lire(chemin):
    """Directives seules : les commentaires peuvent citer les variables écartées."""
    with open(chemin, encoding="utf-8") as f:
        return "\n".join(l for l in f.read().splitlines() if not l.lstrip().startswith("#"))


def formats(conf):
    """{nom: corps} des `log_format` (corps sur plusieurs lignes jusqu'au `;`)."""
    return {m.group(1): m.group(2)
            for m in re.finditer(r"log_format\s+(\S+)\s+(.*?);", conf, re.S)}


def variables(corps):
    return set(re.findall(r"\$[a-z_]+", corps))


class JournalUvicorn(unittest.TestCase):
    def test_journal_d_acces_coupe(self):
        self.assertIn("--no-access-log", lire(ENTREE))


class JournalNginx(unittest.TestCase):
    def setUp(self):
        self.conf = lire(NGINX)
        self.formats = formats(self.conf)

    def test_un_journal_d_acces_explicite(self):
        # Sans directive, nginx écrit le format `combined`, adresse complète.
        journaux = re.findall(r"access_log\s+([^;]+);", self.conf)
        self.assertTrue(journaux, "aucune directive access_log")
        for j in journaux:
            parties = j.split()
            if parties[0] == "off":
                continue
            self.assertGreaterEqual(len(parties), 2, f"access_log sans format : {j}")
            self.assertIn(parties[1], self.formats, f"format inconnu : {parties[1]}")

    def test_aucun_format_ne_garde_la_query(self):
        self.assertTrue(self.formats)
        for nom, corps in self.formats.items():
            for v in variables(corps):
                garde = v in _AVEC_QUERY or v.startswith("$arg_")
                self.assertFalse(garde, f"log_format {nom} garde {v}")

    def test_le_journal_garde_l_essentiel(self):
        corps = " ".join(self.formats.values())
        for v in ("$remote_addr", "$request_method", "$uri", "$status"):
            self.assertIn(v, variables(corps))


if __name__ == "__main__":
    unittest.main()
