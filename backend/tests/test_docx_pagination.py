"""Changements de page autour des tableaux flottants (9.5) — `engines/docx/pagination.py`.

Ce que ce fichier verrouille :
  - deux tableaux flottants larges, calés sur la page à des hauteurs qui se
    chevauchent, reçoivent un changement de page explicite : le paragraphe
    d'ancrage du second porte `w:pageBreakBefore` ;
  - un tableau flottant qui occupe déjà la page fait commencer le paragraphe
    suivant sur une nouvelle page ;
  - rien n'est posé pour un petit tableau, deux tableaux étroits côte à côte, un
    tableau ancré au texte, ou quand un saut de page sépare déjà les blocs ;
  - la marque respecte l'ordre du schéma (après `w:pStyle`) et n'est jamais
    posée deux fois ;
  - le moteur Word l'applique à la réinjection.

Exécution :  PYTHONUTF8=1 <venv>/python.exe tests/test_docx_pagination.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lxml import etree

from engines.docx.pagination import expliciter_changements_de_page

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
NS = f'xmlns:w="{W}"'
SECT = '<w:sectPr><w:pgSz w:w="11900" w:h="16840"/><w:pgMar w:top="993" w:right="400" w:bottom="0" w:left="420"/></w:sectPr>'


def tableau(y, hauteurs, largeur=10000, ancre='page', nom='T'):
    lignes = ''.join(f'<w:tr><w:trPr><w:trHeight w:val="{h}"/></w:trPr><w:tc><w:p><w:r><w:t>{nom}</w:t></w:r></w:p></w:tc></w:tr>'
                     for h in hauteurs)
    return (f'<w:tbl><w:tblPr><w:tblpPr w:vertAnchor="{ancre}" w:horzAnchor="margin" w:tblpXSpec="center" w:tblpY="{y}"/></w:tblPr>'
            f'<w:tblGrid><w:gridCol w:w="{largeur}"/></w:tblGrid>{lignes}</w:tbl>')


VIDE = '<w:p/>'
SAUT = '<w:p><w:r><w:br w:type="page"/></w:r></w:p>'
TEXTE = '<w:p><w:pPr><w:pStyle w:val="Titre"/><w:jc w:val="left"/></w:pPr><w:r><w:t>Suite</w:t></w:r></w:p>'


def corps(*blocs):
    racine = etree.fromstring(f'<w:document {NS}><w:body>{"".join(blocs)}{SECT}</w:body></w:document>')
    return racine.find(f'{{{W}}}body')


def marques(body):
    return [i for i, e in enumerate(body) if e.find(f'{{{W}}}pPr/{{{W}}}pageBreakBefore') is not None]


PLEINE = [1300] * 11   # 1510 + 14300 : 94 % de la page
PETITE = [600] * 5     # 1510 + 3000 : 27 %


class Pagination(unittest.TestCase):
    def test_fiches_superposables(self):
        b = corps(tableau(1510, [1000] * 11), VIDE, tableau(1510, [1000] * 11), VIDE)
        self.assertEqual(expliciter_changements_de_page(b), 1)
        self.assertEqual(marques(b), [3])

    def test_tableau_plein_puis_contenu(self):
        b = corps(tableau(1510, PLEINE), VIDE, VIDE, TEXTE)
        self.assertEqual(expliciter_changements_de_page(b), 1)
        self.assertEqual(marques(b), [3])
        ppr = b[3].find(f'{{{W}}}pPr')
        self.assertEqual([etree.QName(c).localname for c in ppr], ['pStyle', 'pageBreakBefore', 'jc'])

    def test_petit_tableau_puis_contenu(self):
        b = corps(tableau(1510, PETITE), VIDE, TEXTE)
        self.assertEqual(expliciter_changements_de_page(b), 0)

    def test_petits_tableaux_qui_ne_se_chevauchent_pas(self):
        b = corps(tableau(1510, PETITE), VIDE, tableau(6000, PETITE), VIDE)
        self.assertEqual(expliciter_changements_de_page(b), 0)

    def test_tableaux_etroits_cote_a_cote(self):
        b = corps(tableau(1510, PETITE, largeur=4000), VIDE, tableau(1510, PETITE, largeur=4000), VIDE)
        self.assertEqual(expliciter_changements_de_page(b), 0)

    def test_ancre_au_texte(self):
        b = corps(tableau(1510, PLEINE, ancre='text'), VIDE, TEXTE)
        self.assertEqual(expliciter_changements_de_page(b), 0)

    def test_saut_deja_present(self):
        b = corps(tableau(1510, PLEINE), SAUT, tableau(1510, PLEINE), VIDE)
        self.assertEqual(expliciter_changements_de_page(b), 0)
        b = corps(tableau(1510, PLEINE), VIDE, '<w:p><w:pPr><w:pageBreakBefore/></w:pPr></w:p>', TEXTE)
        self.assertEqual(expliciter_changements_de_page(b), 0)

    def test_pas_de_double_marque(self):
        b = corps(tableau(1510, PLEINE), VIDE, tableau(1510, PLEINE), VIDE, tableau(1510, PLEINE), VIDE)
        self.assertEqual(expliciter_changements_de_page(b), 2)
        self.assertEqual(expliciter_changements_de_page(b), 0)
        self.assertEqual(marques(b), [3, 5])

    def test_tableaux_accoles_sans_ancre(self):
        b = corps(tableau(1510, PLEINE), tableau(1510, PLEINE), VIDE)
        self.assertEqual(expliciter_changements_de_page(b), 1)
        self.assertEqual(marques(b), [2])

    def test_moteur_word(self):
        from engines.docx.engine import DOCXTranslatorEngine
        document = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document {NS}><w:body>'
                    f'{tableau(1510, PLEINE, nom="Fiche A")}{VIDE}{tableau(1510, PLEINE, nom="Fiche B")}{VIDE}{SECT}'
                    '</w:body></w:document>')
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            src, out = os.path.join(tmp, 'a.docx'), os.path.join(tmp, 'b.docx')
            with zipfile.ZipFile(src, 'w') as z:
                z.writestr('[Content_Types].xml',
                           '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                           '<Default Extension="xml" ContentType="application/xml"/>'
                           '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
                z.writestr('word/document.xml', document)
            e = DOCXTranslatorEngine()
            e.extract_text(src, output_json=os.path.join(tmp, 'x.json'))
            with open(os.path.join(tmp, 'x.json'), encoding='utf-8') as f:
                data = json.load(f)
            for el in data['document']['elements']:
                el['translated_text'] = el['text'].replace(']]Fiche', ']]Sheet')
            with open(os.path.join(tmp, 'y.json'), 'w', encoding='utf-8') as f:
                json.dump(data, f)
            ok, msg = DOCXTranslatorEngine().inject_translation(src, os.path.join(tmp, 'y.json'), out)
            self.assertTrue(ok, msg)
            with zipfile.ZipFile(out) as z:
                xml = z.read('word/document.xml').decode('utf-8')
        self.assertIn('Sheet B', xml)
        self.assertEqual(xml.count('pageBreakBefore'), 1)


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Pagination)
    return unittest.TextTestRunner(verbosity=1).run(suite).wasSuccessful()


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
