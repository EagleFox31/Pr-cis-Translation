# Étude — Extension : sous-titres traduits et voix traduite pour les vidéos

> Statut : étude, rien n'est livré. Date : 30/11/2026.
> Dépend de [etude-extension-navigateur.md](etude-extension-navigateur.md) (calque
> sur la vidéo en pause, déjà livré) et de
> [etude-extension-gratuite-forfaits.md](etude-extension-gratuite-forfaits.md)
> (forfaits de l'extension).
> Les prix cités viennent en partie de comparateurs tiers : ils sont à
> confirmer sur les pages officielles avant tout chiffrage commercial.

---

## 1. Le besoin

Pendant qu'il regarde une vidéo dans son navigateur, l'utilisateur veut :

1. **des sous-titres dans sa langue**, même quand la vidéo n'en a pas ;
2. **une voix dans sa langue** à la place de la voix d'origine, en option
   payante.

Aujourd'hui, l'extension traduit seulement l'**image** d'une vidéo en pause
(`extension/src/contenu/video.ts`, option B de l'étude navigateur). Le son
n'est pas traité.

---

## 2. Ce que le marché propose (novembre 2026)

| Acteur | Ce qu'il fait | Prix, limites |
|---|---|---|
| Microsoft Edge | Traduction et doublage en direct de vidéos, intégrés au navigateur ; disponible depuis octobre 2025 | Gratuit, Edge seulement ; un test de 2024 notait des échecs avec musique forte ou plusieurs voix |
| YouTube | Doublage automatique dans 27 langues, ouvert à tous en février 2026 ; pistes audio multiples pour tous les créateurs depuis septembre 2025 | Gratuit ; dépend du créateur, YouTube seulement |
| Google Meet / Gemini 3.5 Live Translate | Traduction voix à voix, 63 langues dans Meet (octobre 2026), plus de 70 via l'API | Abonnements Google AI Pro et Ultra ; API en préversion |
| Extensions de doublage (EarDub, AI Video Dub, PolyDub, Fydub, TranslateTube…) | Doublage de vidéos, surtout YouTube, souvent à partir des sous-titres existants | EarDub : 30 min gratuites par jour ; fiches très semblables, peu de tests indépendants |
| Immersive Translate | Sous-titres bilingues sur plus de 60 plateformes ; sous-titres générés surtout sur YouTube | Abonnement |
| Outils pour créateurs (Vozo, ElevenLabs Dubbing, Rask) | Doublage de fichiers vidéo, hors direct | Vozo : 99 $ par mois pour environ 200 min |

**Constat.** Sur YouTube, le doublage devient gratuit et intégré. Le terrain
libre est ailleurs :

- les vidéos **hors YouTube** : plateformes de cours, lecteurs SCORM,
  formations d'entreprise, Vimeo, vidéos sans sous-titres ;
- les navigateurs **autres qu'Edge** (Chrome d'abord) ;
- le **paiement par mobile money** (Campay, Fapshi), que les concurrents
  n'offrent pas ;
- le **public francophone**, et la traduction du **texte à l'écran** que
  Précis fait déjà (calque sur l'image).

---

## 3. Briques techniques

### 3.1 Capter le son de l'onglet

- `chrome.tabCapture` donne le flux audio de l'onglet. Le flux s'exploite
  dans un **document `offscreen`**, qui reçoit l'identifiant de flux
  obtenu par le service worker.
- Dès que le flux est capté, **Chrome coupe le son de l'onglet** : il faut
  le renvoyer vers les haut-parleurs par un `AudioContext` (méthode
  documentée par Chrome).
- Permissions à ajouter : `tabCapture`, `offscreen`. À déclarer dans les
  fiches des boutiques.
- **Inconnu à tester** : les vidéos protégées (Netflix et autres DRM).
  Aucune documentation ne dit si leur son est capté.

### 3.2 Sous-titres

Deux chemins, du moins cher au plus cher :

1. **La vidéo a déjà des sous-titres** (piste `<track>`, sous-titres
   YouTube) : on traduit le texte avec le moteur actuel (DeepSeek). Coût
   presque nul et synchronisation parfaite, car le texte est connu à
   l'avance.
2. **La vidéo n'en a pas** : transcription en direct du son capté, puis
   traduction, puis affichage dans un bandeau sous la vidéo (même calque
   que `poserCalque`).

Transcription en direct, prix relevés (tiers, à confirmer) :

| Fournisseur | Prix indicatif par minute |
|---|---|
| Soniox (temps réel) | ~0,002 $ |
| AssemblyAI (streaming) | ~0,0025 $ |
| Deepgram Nova-3 (streaming) | ~0,0048 à 0,0077 $ |
| OpenAI (transcription) | ~0,0045 à 0,006 $ ; temps réel ~0,017 $ |

Variante gratuite à évaluer : transcription **dans le navigateur** (Whisper
via `transformers.js` et WebGPU, voir `whisper-web`). Coût serveur nul,
mais charge lourde pour la machine de l'utilisateur et modèle à
télécharger.

### 3.3 Voix traduite

Deux architectures :

| Architecture | Exemple | Prix indicatif par minute | Avantages | Limites |
|---|---|---|---|---|
| **Modèle voix à voix** | OpenAI `gpt-realtime-translate` (70 langues en entrée, 13 en sortie) ; Gemini 3.5 Live Translate (70+ langues, préversion) | ~0,034 $ ; ~0,037 $ | Un seul appel, latence faible | Peu de langues de sortie (OpenAI), préversion (Google), dépendance à un fournisseur |
| **Chaîne transcription → traduction → synthèse vocale** | Deepgram ou Soniox + DeepSeek + ElevenLabs Flash ou autre | ~0,005 $ + quasi nul + ~0,036 $ (ElevenLabs Flash, 0,04 $ / 1 000 caractères) | Chaque brique remplaçable ; réutilise DeepSeek ; synthèse moins chère possible | Plus de latence, plus de code |

À éviter : `gpt-4o-mini-tts` et `tts-1` d'OpenAI, arrêtés le 6 janvier 2027.

**Ordre de grandeur** : une heure doublée coûte environ **2 $** (environ
1 300 FCFA) en appels d'API. Le doublage doit donc être **payant, vendu en
minutes**.

### 3.4 Décalage en direct

- La voix traduite arrive 1 à 3 secondes après l'image. On **baisse** le son
  d'origine (sans le couper) pendant que la voix traduite parle.
- Si des sous-titres existent, la voix est préparée **à l'avance**, phrase
  par phrase, et reste synchronisée.
- Sinon, option « léger retard » : mettre la vidéo en pause un court instant
  au début pour prendre de l'avance.

### 3.5 Ce que le VPS ne peut pas porter

Pas de carte graphique et 3,7 Go de RAM partagés : ni transcription ni
synthèse vocale locales en temps réel. Le backend Précis sert seulement de
**relais** : authentification, forfait, décompte des minutes, appel aux API,
et garde des clés côté serveur. Le flux audio transite en WebSocket, sans
stockage.

---

## 4. Projets open source étudiés

Relevé du 30/11/2026 (étoiles GitHub, dernière activité).

### Chaînes complètes (fichier vidéo → vidéo doublée, hors direct)

| Projet | Étoiles | Licence | Intérêt pour Précis |
|---|---|---|---|
| [jianchang512/pyvideotrans](https://github.com/jianchang512/pyvideotrans) | 19,9 k | GPL-3.0 | Référence fonctionnelle ; **licence incompatible** avec un usage fermé |
| [Huanshere/VideoLingo](https://github.com/Huanshere/VideoLingo) | 19,4 k | Apache-2.0 | Découpe des phrases, alignement des sous-titres : à étudier |
| [krillinai/OpenCreator](https://github.com/krillinai/OpenCreator) (ex-KrillinAI) | 14,6 k | Apache-2.0 | Même usage, 120+ langues |
| [WEIFENG2333/VideoCaptioner](https://github.com/WEIFENG2333/VideoCaptioner) | 16,7 k | GPL-3.0 | Correction des sous-titres par LLM ; licence incompatible |
| [R3gm/SoniTranslate](https://github.com/R3gm/SoniTranslate) | 1,4 k | Apache-2.0 | Synchronisation voix / vidéo |
| [Softcatala/open-dubbing](https://github.com/Softcatala/open-dubbing) | 0,4 k | Apache-2.0 | Chaîne simple et lisible (faster-whisper, NLLB, TTS) |

### Transcription en direct

| Projet | Étoiles | Licence | Intérêt |
|---|---|---|---|
| [ggml-org/whisper.cpp](https://github.com/ggml-org/whisper.cpp) | 55,7 k | MIT | Moteur local de référence |
| [SYSTRAN/faster-whisper](https://github.com/SYSTRAN/faster-whisper) | 27,1 k | MIT | Whisper rapide sur serveur |
| [collabora/WhisperLive](https://github.com/collabora/WhisperLive) | 4,4 k | MIT | Serveur de transcription en flux |
| [ufal/whisper_streaming](https://github.com/ufal/whisper_streaming) | 3,7 k | MIT | Algorithme de transcription en flux |
| [xenova/whisper-web](https://github.com/xenova/whisper-web) | 3,3 k | non indiquée | Whisper dans le navigateur |

### Synthèse vocale et traduction de la parole

| Projet | Étoiles | Licence | Remarque |
|---|---|---|---|
| [hexgrad/kokoro](https://github.com/hexgrad/kokoro) | 10,5 k | Apache-2.0 | Très léger, usage commercial possible |
| [QwenAudio/CosyVoice](https://github.com/QwenAudio/CosyVoice) | 24,6 k | Apache-2.0 | Multilingue |
| [OHF-Voice/piper1-gpl](https://github.com/OHF-Voice/piper1-gpl) | 6,5 k | GPL-3.0 | Léger ; licence GPL |
| [SWivid/F5-TTS](https://github.com/SWivid/F5-TTS) | 15,7 k | code MIT | **Poids du modèle sous licence distincte** : vérifier l'usage commercial |
| [facebookresearch/seamless_communication](https://github.com/facebookresearch/seamless_communication) | 11,9 k | non standard | Traduction de la parole ; **poids non commerciaux** à vérifier |
| [kyutai-labs/hibiki](https://github.com/kyutai-labs/hibiki) | 1,5 k | Apache-2.0 | Traduction simultanée français → anglais |
| [myshell-ai/OpenVoice](https://github.com/myshell-ai/OpenVoice) | 38,4 k | MIT | Clonage de voix (voir §6) |

### Extensions

| Projet | Étoiles | Remarque |
|---|---|---|
| [egnake/LocalDub](https://github.com/egnake/LocalDub) | 7 | Extension Chrome + serveur local (faster-whisper, Ollama, Edge-TTS) : exemple de branchement de la capture audio |
| [immersive-translate/immersive-translate](https://github.com/immersive-translate/immersive-translate) | 19,9 k | Dépôt de publication, code non ouvert |

### GitLab et Bitbucket

- **GitLab** : aucun projet mûr (0 à 1 étoile). Seul à surveiller :
  [open-dubapp/OpenDub](https://gitlab.com/open-dubapp/OpenDub).
- **Bitbucket** : aucun résultat. Bitbucket n'offre plus de recherche
  publique de dépôts et la recherche web n'a rien remonté.

**Décision de réutilisation** : *Adopt* les API de transcription et de voix
(aucun auto-hébergement possible sur le VPS) ; *Learn* de VideoLingo et
open-dubbing pour la découpe et la synchronisation des phrases ; *Build*
seulement la capture audio, le relais backend et l'affichage, propres à
l'extension.

---

## 5. Offre proposée

| | Gratuit (et bêta) | Starter | Pro |
|---|---|---|---|
| Sous-titres traduits, vidéo **avec** sous-titres | oui, dans les limites par page | oui | oui |
| Sous-titres traduits, vidéo **sans** sous-titres (transcription) | quelques minutes d'essai | quota mensuel | quota élevé |
| Voix traduite | non | forfaits de minutes en option | forfaits de minutes en option |

- Les minutes de voix se paient par mobile money ou par carte, comme les
  forfaits actuels.
- Prix à fixer après mesure du coût réel par minute (cible : au moins trois
  fois le coût des API).

---

## 6. Risques et points à trancher

- **Signalement des voix générées** : le règlement européen sur l'IA impose
  d'indiquer qu'un son est généré. Mention visible pendant la lecture.
- **Clonage de voix** : exige le consentement de l'orateur. Recommandation :
  voix de synthèse standard uniquement.
- **Contenus protégés** : la traduction est faite pour l'utilisateur, à la
  volée, sans enregistrer ni redistribuer la vidéo. Aucun stockage du son.
- **Concurrence gratuite** : Edge et YouTube rendent le doublage YouTube peu
  vendable ; l'offre vise les autres vidéos.
- **Dépendance à un fournisseur** : passer par une interface commune côté
  backend pour pouvoir changer de fournisseur.
- **Coût incontrôlé** : décompte des minutes côté serveur, coupure au quota,
  et plafond par session.

---

## 7. Recommandation et étapes

1. **Prototype technique (sans vente)** : capture du son d'un onglet Chrome
   dans un document `offscreen`, retour du son vers les haut-parleurs,
   transcription en direct, bandeau de sous-titres traduits. Mesurer la
   latence et le coût réel par minute, et tester une vidéo protégée.
2. **Sous-titres traduits** dans les forfaits : d'abord les vidéos qui ont
   déjà des sous-titres, puis la transcription.
3. **Voix traduite payante**, vendue en minutes, avec un modèle voix à voix
   ou la chaîne complète selon les mesures du prototype.
4. **Mise en avant** : vidéos de formation et plateformes de cours, avec la
   traduction du texte à l'écran déjà disponible.

---

## Sources

- Edge : [fonction de traduction vidéo](https://www.microsoft.com/en-gb/edge/features/real-time-video-translation),
  [feuille de route Microsoft 365](https://mc.merill.net/message/RM503301)
- YouTube : [doublage automatique](https://blog.youtube/creator-and-artist-stories/youtube-auto-dubbing-explained/),
  [pistes audio multiples](https://techcrunch.com/2025/09/10/youtubes-multi-language-audio-feature-for-dubbing-videos-rolls-out-to-all-creators/)
- Google Meet : [63 langues](https://workspaceupdates.googleblog.com/2026/10/real-time-speech-translation-in-google-Meet-expands-to-63-languages-with-automatic-language-detection.html) ;
  Gemini : [Live Translate](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/gemini/3-5-live-translate)
- OpenAI : [gpt-realtime-translate](https://developers.openai.com/api/docs/models/gpt-realtime-translate)
- Extensions : [EarDub](https://www.eardub.com/video-translator-extension),
  [AI Video Dub](https://aivideodub.com/), [PolyDub](https://www.polydub.app/),
  [Immersive Translate](https://immersivetranslate.com/en/video/real-time-subtitle-translation/)
- Prix : [Vozo](https://vozo.ai/pricing), [ElevenLabs API](https://elevenlabs.io/pricing/api),
  [comparatif de transcription](https://deepgram.com/learn/speech-to-text-api-pricing-breakdown-2025),
  [Soniox](https://soniox.com/compare/stt/pricing)
- Chrome : [tabCapture](https://developer.chrome.com/docs/extensions/reference/api/tabCapture)
