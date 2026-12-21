# Revue — aperçu page par page, lot 2

Branche `feat/apercu-lecteur-par-page`. Revue du code du lot 2 (et de deux restes du lot 1).

| N° | Endroit | Classe d'erreur | Correction | Statut |
|---|---|---|---|---|
| 1 | `useStreamingTranslation.ts` (chemin 402), `Home.tsx` | Aperçu pris pour un fichier | L'aperçu par pages (0 octet) n'est plus enregistré pour un visiteur ni proposé au téléchargement : le premier fichier non vide est retenu. | corrigé |
| 2 | `useStreamingTranslation.ts` (fin de traduction) | Règle d'un format appliquée à tous | L'aperçu du serveur ne remplace le résultat que pour un `.pptx`. DOCX et XLSX se montrent comme avant le lot 1. | corrigé |
| 3 | `apercuPages.ts` | Ressource serveur supposée éternelle | Quand une page renvoie 404 (job oublié après 30 min), l'aperçu entier du document enregistré est chargé une fois et sert toutes les pages. | corrigé |
| 4 | `useStreamingTranslation.ts` (`lireFiche`, `fetchPartial`, fin) | Réponse tardive d'un ancien job | Après chaque attente, le job suivi est revérifié. La réponse d'un ancien job ne touche plus l'état. | corrigé |
| 5 | `translation_runner.py` (diapo sans texte), `useStreamingTranslation.ts` | Page déclarée prête sans preuve | Le serveur signale l'échec de greffe d'une diapo sans texte (`apercu`). Le navigateur ne croit que la liste du serveur (fiche ou `X-Pages-Pretes`). | corrigé |
| 6 | `office.py` (`_convertir`) | Découpage appliqué à tout | Un deck de 20 diapos ou moins est converti d'un coup, avec contrôle du nombre de pages. Au-delà, ou si ce nombre ne colle pas, conversion diapo par diapo. Une diapo sans page reçoit une page blanche, ce qui garde la numérotation. | corrigé |
| 7 | `translation_runner.py` (`assembler()` à chaque diapo) | Coût qui croît avec le document | Le partiel assemblé sert encore au repli `/partial`. À traiter avec la refonte du partiel. | différé (lot 3, `PASSATION.md`) |
| 8 | `useStreamingTranslation.ts` (`start`) | Requête inutile répétée | Hors `.pptx`, le mode « fichier entier » est fixé dès le départ : plus de demande de fiche en 404. | corrigé |
| 9 | `stockage.py` | Dossiers vides laissés | Le balayage du magasin appelle déjà `_elaguer_dossiers_vides`. | rejeté (déjà couvert) |
| 10 | `translate.py` (fiche, page filigranée) | Cache jugé à jour à tort | Le cache filigrané est refait si sa date n'est pas strictement plus récente. La fiche n'annonce que les pages dont le fichier existe. | corrigé |

## Contre-revue

Les écarts 1 à 6, 8 et 10 sont confirmés clos. Écarts nouveaux :

| N° | Endroit | Classe d'erreur | Correction | Statut |
|---|---|---|---|---|
| 11 | `apercuPages.ts`, `useStreamingTranslation.ts` (fin, 402) | État sans affichage | Une fois la traduction finie (`terminee()`), une page absente de la fiche vient de l'aperçu entier du document au lieu de rester « en préparation ». | corrigé |
| 12 | `apercuPages.ts` (`ouvrir`) | Repli déclenché trop tôt | L'aperçu entier ne sert qu'après la fin de la traduction : un 404 passager en cours de route ne fait plus basculer tout l'aperçu. | corrigé |
| 13 | `Home.tsx` (téléchargement) | Clic sans effet | Sans fichier téléchargeable (résultat refusé, 402), le clic mène aux tarifs. | corrigé |
| 14 | `PASSATION.md` | Chemin temporaire dans un document | Fichier non versionné. | rejeté (hors dépôt) |

Points non vérifiés : `_convertir` sans test dédié ; mémoire (~600 Mo) estimée, non mesurée ; numéro de page de l'aperçu entier avec une sélection de pages ; accès visiteur à `/preview`.
