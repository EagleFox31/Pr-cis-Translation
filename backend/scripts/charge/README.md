# Mesure de charge

Scripts qui simulent plusieurs utilisateurs à la fois sur un backend local, pour vérifier qu'il tient la charge.
Ils ne doivent jamais viser la production ni le vrai DeepSeek.

## Préparer
1. Créer une base dédiée (par exemple `precis_charge`) et un `.env` qui la vise, avec `DEEPSEEK_BASE_URL` pointant vers le faux serveur (port 9099).
2. Installer Locust dans un environnement à part, puis indiquer son exécutable par `CHARGE_LOCUST` (sinon `locust` est cherché dans le PATH).
3. `python preparer.py <dossier backend>` recrée la base et crée 20 comptes entreprise et 10 comptes gratuits ; `python jetons.py` écrit `jetons.json` et les fichiers d'essai (`petit.pdf`, `gros.pdf` de 100 Mo, `lourd.pdf` de 40 pages illustrées, `diapos.pptx` de 75 diapositives, `rapport.docx`).

Variables utiles :
- `CHARGE_ENV` : le `.env` à utiliser (par défaut `backend/.env`).
- `CHARGE_MDP` : le mot de passe des comptes de test. Sans elle, un mot de passe est tiré au hasard une fois et gardé dans `donnees/mdp.txt` (exclu du dépôt).
- `CHARGE_PYTHON` : l'interpréteur que lance `campagne.ps1`.

## Lancer
`campagne.ps1 <dossier backend> <etiquette> S1 S2 S3 S6` démarre le backend sur le port 8012, joue chaque scénario, mesure la mémoire et écrit les résultats dans `resultats/<etiquette>/`.

## Scénarios
- S1 : des visiteurs parcourent leur bibliothèque.
- S2 : dix traductions suivies en direct, pendant que d'autres parcourent la bibliothèque.
- S3 : dix envois de 100 Mo en même temps. Au-delà de la capacité, un refus 503 avec Retry-After est attendu.
- S6 : un script appelle l'aperçu en boucle. Avec une limite de débit, des refus 429 sont attendus.

`python rendus.py <etiquette> S4 S5 S7` joue les scénarios qui suivent des documents précis, contre un backend déjà lancé sur le port 8012 (Python système avec `requests`, `psutil` et PyMuPDF) :
- S4 : dix visiteurs gratuits suivent la traduction de `diapos.pptx` ; chaque page traduite relance l'aperçu partiel filigrané, comme le site.
- S5 : cinq `lourd.pdf` traduits, leurs rendus effacés, puis quatre téléchargements simultanés par document. Un seul rendu par document est attendu.
- S7 : PPTX et DOCX traduits et ouverts, puis rouverts après une mise à jour simulée des moteurs PPTX et DOCX (rendus renommés ; depuis M3, une mise à jour du moteur PDF ne touche plus ces aperçus). La mémoire mesurée sert à vérifier le facteur Office ×4 du budget de lecture.

Les fichiers produits (jetons, gros PDF, résultats) ne sont pas versionnés.
