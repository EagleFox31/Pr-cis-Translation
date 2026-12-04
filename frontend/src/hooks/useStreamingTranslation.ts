import { useState, useRef, useCallback } from 'react';
import { useTranslation } from 'react-i18next';
import { authHeader, accessToken, refreshAccessToken } from '../services/api';
import { postAvecFichier } from '../services/depot';
import i18n from '../i18n';
import { messageServeur } from '../lib/erreurServeur';
import { deviceHeaders } from '../lib/device';
import { messageErreur } from '../lib/messageErreur';
import { phrasesAvis, TYPES_AVIS } from '../lib/avis';
import { ApercuPages, type FichePages, type Secours } from '../lib/apercuPages';

// Pas de valeur de repli : cf. usePdfPreview.ts — une clé écrite ici part dans
// le dépôt, et le repli rendait l'oubli de `VITE_API_KEY` invisible.
const API_KEY = import.meta.env.VITE_API_KEY || '';
const API_BASE = import.meta.env.VITE_API_BASE || '';
/** Reconnexions du flux d'événements avant de déclarer la connexion perdue. */
const MAX_RECONNEXIONS = 5;
/** Refus de débit (429) tolérés sur une lecture de suivi avant de rendre la réponse. */
const ESSAIS_SUIVI = 5;

/**
 * GET de suivi (`/partial`, `/result`) qui patiente quand le serveur demande
 * de ralentir : le délai `Retry-After` écoulé, la même lecture repart. Sans
 * ça, un 429 sur le dernier partiel laissait l'aperçu en retard d'une page,
 * et un 429 sur `/result` faisait passer une traduction réussie pour un échec.
 */
async function lireSuivi(url: string, signal: AbortSignal, init: RequestInit = {}): Promise<Response> {
  const lire = () => fetch(url, { ...init, headers: { 'X-API-Key': API_KEY, ...authHeader() }, signal });
  let res = await lire();
  for (let essai = 0; res.status === 429 && essai < ESSAIS_SUIVI; essai++) {
    const secondes = Math.min(30, Math.max(1, Number(res.headers.get('Retry-After')) || 2));
    // L'attente cède à l'abandon du suivi (nouvelle traduction, retour) : sans
    // ça, la lecture d'un job quitté repartait jusqu'à 2 min 30 plus tard.
    await new Promise<void>((ok, ko) => {
      const minuteur = setTimeout(() => { signal.removeEventListener('abort', abandon); ok(); }, secondes * 1000);
      const abandon = () => { clearTimeout(minuteur); ko(new DOMException('abandon', 'AbortError')); };
      if (signal.aborted) abandon();
      else signal.addEventListener('abort', abandon, { once: true });
    });
    res = await lire();
  }
  return res;
}

export type StopMode = 'pause' | 'cancel';

/** DEMANDE l'arrêt d'une traduction. Le serveur finit la page en cours, garde
 *  et débite les pages faites, rend le reste ; le flux émet alors `stopped`.
 *  Lève une erreur au message du serveur (409 : déjà terminée ou arrêtée). */
export async function stopTranslation(jobId: string, mode: StopMode): Promise<void> {
  const res = await fetch(`${API_BASE}/api/translate/${jobId}/${mode}`, {
    method: 'POST',
    headers: { 'X-API-Key': API_KEY, ...authHeader() },
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || i18n.t('story.stop_failed'));
  }
}

/** État d'une page dans le pipeline progressif. */
export type PageStatus =
  | 'waiting'      // pas encore commencée
  | 'ocr_attente'  // scan : en file pour la lecture
  | 'ocr'          // scan : lecture de la page
  | 'extracting'   // extraction des objets
  | 'translating'  // traduction DeepSeek
  | 'rendering'    // reconstruction du PDF
  | 'done'         // page traduite, affichable
  | 'copied';      // hors sélection : copiée de l'original (déjà affichable)

export interface StreamingState {
  /** Droit de CE document, confirmé par le serveur après réservation. */
  canReadClear: boolean;
  /** Pages traduites en aperçu sans être payées (mode libre). */
  pagesLibres: number;
  /** Numéros de ces pages libres : l'aperçu les voile une à une. */
  pagesLibresNumeros: number[];
  /** Document enregistré pour cette traduction (réponse de `/api/translate`) :
   *  permet d'agir sur ses pages illisibles avant même la fin. */
  documentId: string | null;
  /** Pages scannées lues pendant cette traduction (0 : aucun scan). */
  ocrPages: number;
  isTranslating: boolean;
  totalPages: number | null;
  /** Statut par numéro de page (1-basé). */
  pageStatuses: Record<number, PageStatus>;
  /** PDF partiel, mis à jour au fil de l'eau. */
  partialBlob: Blob | null;
  /** Pages dont `partialBlob` montre VRAIMENT la traduction. Un ensemble, pas
   *  un « jusqu'à N » : les diapositives PPTX se traduisent en parallèle et
   *  dans le désordre, et le partiel PPTX contient TOUTES les pages (celles
   *  pas encore traduites y sont l'original). « Pages 1..N prêtes » y faisait
   *  passer des pages en langue source pour traduites. */
  readyPages: Record<number, true>;
  /** Résultat final complet (quand terminé). */
  result: { blob: Blob; filename: string } | null;
  error: string | null;
  notice: string | null;
  /** L'erreur vient d'un 402 (limite de forfait atteinte) → afficher un CTA. */
  limitReached: boolean;
  /** 402 « crédits insuffisants » : nombre de pages à ACHETER pour traduire
   *  tout le document. `null` = pas ce cas. */
  creditsNeeded: number | null;
  /** Même 402 : pages que le solde couvre déjà, si le serveur accepte de ne
   *  traduire qu'elles (`covered_only`). `null` = aucun partiel possible. */
  pagesCovered: number | null;
  /** Même 402, pages offertes refusées par l'anti-abus : motif affiché à la
   *  place du simple manque. `null` = manque de crédits ordinaire. */
  creditsReason: string | null;
  /** En file d'attente : aucun worker libre. `null` = pas en file (démarré ou
   *  terminé). Le nombre est une estimation des demandes devant la vôtre. */
  queuePosition: number | null;
  /** Début estimé (s), seuil au-delà duquel rester vague (s, `null` = aucun),
   *  et heure de réception : l'écran décompte le temps écoulé depuis. */
  queueEta: { attenteS: number; seuilS: number | null; recuA: number } | null;
  /** 402 : pages du manque dues aux images demandées. `null` = sans images. */
  imagesNeeded: number | null;
}

const EMPTY: StreamingState = {
  canReadClear: false,
  pagesLibres: 0,
  pagesLibresNumeros: [],
  documentId: null,
  ocrPages: 0,
  isTranslating: false,
  totalPages: null,
  pageStatuses: {},
  partialBlob: null,
  readyPages: {},
  result: null,
  error: null,
  notice: null,
  limitReached: false,
  creditsNeeded: null,
  pagesCovered: null,
  creditsReason: null,
  queuePosition: null,
  queueEta: null,
  imagesNeeded: null,
};

// `deviceSignals` : seules les pages OFFERTES passent par l'anti-abus ; un
// compte payant n'attend pas le calcul de l'empreinte (jusqu'à 1,5 s).
export function useStreamingTranslation(deviceSignals = true) {
  const { t } = useTranslation();
  const [state, setState] = useState<StreamingState>(EMPTY);
  const deviceSignalsRef = useRef(deviceSignals);
  deviceSignalsRef.current = deviceSignals;
  const esRef = useRef<EventSource | null>(null);
  const reconnectTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const jobIdRef = useRef<string | null>(null);
  /** Abandonne les lectures de suivi (`/partial`, `/result`) du job quitté. */
  const suiviRef = useRef(new AbortController());
  // Évite les fetch de partiel concurrents (une page peut terminer pendant
  // qu'on télécharge encore le partiel de la précédente).
  const fetchingRef = useRef(false);
  const pendingFetchRef = useRef(false);
  // Dernier partiel reçu. En essai, /result est refusé (402) : c'est lui qui
  // fait office de résultat. Un ref, pas un state : on le lit dans le
  // gestionnaire SSE, hors du cycle de rendu.
  const lastPartialRef = useRef<Blob | null>(null);
  // Statuts vus par le gestionnaire SSE, lus hors du cycle de rendu.
  const statusesRef = useRef<Record<number, PageStatus>>({});
  // Pages terminées dont l'aperçu progressif a échoué (`apercu: false`) : le
  // partiel les montre encore en langue source, jusqu'au résultat final.
  const noPreviewRef = useRef<Set<number>>(new Set());
  // Forme de l'aperçu du job suivi : découpé en pages (présentation) ou
  // fichier entier (`/partial`). Inconnue tant que le serveur n'a rien dit.
  const modeRef = useRef<'inconnu' | 'pages' | 'blob'>('inconnu');
  const pagesRef = useRef<ApercuPages | null>(null);
  // Document enregistré du job suivi : son aperçu entier prend le relais
  // quand le serveur a oublié le job et ses pages.
  const documentIdRef = useRef<string | null>(null);

  /** Aperçu entier du document enregistré, pour `ApercuPages`. */
  const secours = useCallback((): Secours => {
    const docId = documentIdRef.current;
    if (!docId) return null;
    return async () => {
      const res = await fetch(`${API_BASE}/api/documents/${docId}/preview`, {
        headers: { 'X-API-Key': API_KEY, ...authHeader() }, cache: 'no-store',
      });
      if (res.status !== 200) throw new Error(`Aperçu : ${res.status}`);
      return res.arrayBuffer();
    };
  }, []);

  /** Fiche à jour de l'aperçu page par page de `jobId`. `null` : ce job n'a
   *  pas d'aperçu découpé (ou pas encore). Ne télécharge aucune page. */
  const lireFiche = useCallback(async (jobId: string, signal: AbortSignal): Promise<ApercuPages | null> => {
    const res = await lireSuivi(`${API_BASE}/api/translate/partial/${jobId}/pages`, signal,
      { cache: 'no-store' });
    if (res.status !== 200) return null;
    const fiche = (await res.json()) as FichePages;
    // Un autre job a pris la suite pendant la requête : ne rien écraser.
    if (jobIdRef.current !== jobId) return null;
    const prev = pagesRef.current;
    const apercu = prev && prev.jobId === jobId
      ? prev.avec(fiche)
      : new ApercuPages(
        jobId, fiche,
        (n) => `${API_BASE}/api/translate/partial/${jobId}/pages/${n}`,
        () => ({ 'X-API-Key': API_KEY, ...authHeader() }),
        secours(),
      );
    modeRef.current = 'pages';
    pagesRef.current = apercu;
    lastPartialRef.current = apercu;
    return apercu;
  }, [secours]);

  /** Oublie l'aperçu page par page du job précédent et ferme ses pages. */
  const oublierPages = useCallback(() => {
    pagesRef.current?.detruire();
    pagesRef.current = null;
    modeRef.current = 'inconnu';
  }, []);

  const cancel = useCallback(() => {
    esRef.current?.close();
    esRef.current = null;
    if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
    reconnectTimerRef.current = null;
    setState((s) => ({ ...s, isTranslating: false }));
  }, []);

  /** Pause ou annulation de la traduction suivie. L'état ne bouge qu'à
   *  l'événement `stopped` : la page en cours doit d'abord finir. */
  const stop = useCallback(async (mode: StopMode) => {
    const jobId = jobIdRef.current;
    if (!jobId) return;
    await stopTranslation(jobId, mode);
  }, []);

  const fetchPartial = useCallback(async () => {
    const jobId = jobIdRef.current;
    const signal = suiviRef.current.signal;
    if (!jobId) return;
    if (fetchingRef.current) {
      pendingFetchRef.current = true;      // coalescer : on refera après
      return;
    }
    fetchingRef.current = true;
    // Relevé AVANT la requête : le serveur écrit le partiel puis émet `done`,
    // donc toute page déjà terminée à cet instant est dans ce qu'on va lire.
    // Relevée après, une page finie pendant le transfert serait déclarée
    // prête sur un fichier qui la montre encore en langue source.
    const ready: Record<number, true> = {};
    for (const [p, st] of Object.entries(statusesRef.current)) {
      const n = Number(p);
      if ((st === 'done' || st === 'copied') && !noPreviewRef.current.has(n)) ready[n] = true;
    }
    try {
      // Présentation : seule la fiche (quelques octets) est relue à chaque
      // page ; le lecteur télécharge lui-même les pages qu'il affiche.
      if (modeRef.current !== 'blob') {
        const apercu = await lireFiche(jobId, signal);
        if (jobIdRef.current !== jobId) return;
        if (apercu) {
          const exact: Record<number, true> = {};
          for (const p of apercu.fiche.pretes) exact[p] = true;
          setState((s) => ({ ...s, partialBlob: apercu, readyPages: exact }));
          return;
        }
        // Fiche momentanément indisponible : pas de repli sur le fichier entier.
        if (modeRef.current === 'pages') return;
      }
      const res = await lireSuivi(`${API_BASE}/api/translate/partial/${jobId}`, signal);
      if (res.status === 200 && jobIdRef.current === jobId) {
        // PPTX : le serveur DIT quelles pages ce fichier montre traduites,
        // diapositives sans texte (`copied`) comprises : elles aussi sont
        // greffées, et une greffe échouée les laisse hors de la liste. On ne
        // devine plus d'après les événements.
        const header = res.headers.get('X-Pages-Pretes');
        const exact: Record<number, true> | null = header === null ? null : {};
        if (exact && header) {
          for (const p of header.split(',')) exact[Number(p)] = true;
        }
        const blob = await res.blob();
        // Job remplacé pendant la lecture : ce partiel n'est pas le sien.
        if (jobIdRef.current !== jobId) return;
        modeRef.current = 'blob';
        lastPartialRef.current = blob;   // repli si /result est refusé (essai)
        setState((s) => ({
          ...s,
          partialBlob: blob,
          readyPages: exact ?? { ...s.readyPages, ...ready },
        }));
      }
    } catch {
      // Le partiel peut être momentanément indisponible (réécriture atomique),
      // ou le suivi abandonné.
    } finally {
      // `start` a déjà remis le verrou à zéro pour le job suivant : le relâcher
      // ici laisserait deux lectures de partiel tourner en parallèle.
      if (jobIdRef.current === jobId) {
        fetchingRef.current = false;
        if (pendingFetchRef.current) {
          pendingFetchRef.current = false;
          fetchPartial();
        }
      }
    }
  }, [lireFiche]);

  const start = useCallback(
    (
      file: File,
      targetLang: string,
      pages: string = '',
      debug: boolean = false,
      precise: boolean = false,
      onAccepted?: () => void,
      coverOnly: boolean = false,
      useBeta?: boolean,
      resumeOf?: string,
      images: boolean = false,
      nbPages?: number,
    ): Promise<{ blob: Blob; filename: string; apercu?: Blob | null }> => {
      return new Promise(async (resolve, reject) => {
        // Fermer TOUT flux encore ouvert avant d'en démarrer un nouveau. Relancer
        // une traduction alors qu'une était en cours (ou quittée par Retour)
        // laissait l'ancien `EventSource` ouvert : une connexion fuitée, et ses
        // événements `page`/`partial` qui venaient se mélanger à ceux du nouveau
        // job. L'ancien job continue côté serveur et reste dans la bibliothèque
        // (voulu) ; seul son SUIVI est abandonné proprement.
        esRef.current?.close();
        esRef.current = null;
        if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
        reconnectTimerRef.current = null;

        // Total connu dès le clic (analyse) : « 0/75 pages » plutôt que « 0/1 ».
        // L'événement `start` du serveur le confirme ou le corrige.
        setState({ ...EMPTY, isTranslating: true, totalPages: nbPages ?? null });
        // Sans ça, un 402 survenant avant le premier partiel du NOUVEAU
        // document résoudrait avec celui du PRÉCÉDENT — on afficherait le
        // mauvais document sans que rien ne signale l'erreur.
        lastPartialRef.current = null;
        oublierPages();
        // Seuls les PDF et les présentations ont un aperçu découpé : inutile de
        // demander la fiche (404 à chaque page) pour les autres formats.
        if (!/\.(pptx|pdf)$/i.test(file.name)) modeRef.current = 'blob';
        jobIdRef.current = null;
        suiviRef.current.abort();
        suiviRef.current = new AbortController();
        const suivi = suiviRef.current;
        documentIdRef.current = null;
        fetchingRef.current = false;
        pendingFetchRef.current = false;
        statusesRef.current = {};
        noPreviewRef.current = new Set();

        try {
          // `quality` et `format_options` ne sont plus envoyés : le moteur PDF v2
          // ne les lit pas (il préserve toujours la mise en page et n'accepte pas
          // de modèle alternatif). Le serveur garde des valeurs par défaut.
          // Fichier déjà déposé : seul son identifiant part (voir services/depot).
          const champs = (formData: FormData) => {
            formData.append('target_lang', targetLang);
            if (debug) formData.append('debug', '1');
            if (precise) formData.append('precise', '1');
            if (pages && pages.trim()) formData.append('pages', pages.trim());
            // Choix explicite de l'utilisateur après un 402 : ne traduire que les
            // pages couvertes. Jamais envoyé d'office.
            if (coverOnly) formData.append('covered_only', '1');
            if (typeof useBeta === 'boolean') formData.append('use_beta', useBeta ? '1' : '0');
            if (resumeOf) formData.append('resume_of', resumeOf);
            if (images) formData.append('images', '1');
            // Choix explicite après un 402 « limite d'aperçu » : traduire jusqu'à
            // la limite, le serveur met le document en pause tout seul.
          };

          // `authHeader()` est INDISPENSABLE ici, pas décoratif : le backend lit
          // l'utilisateur via `optional_auth`. Sans token il voit un visiteur
          // anonyme, n'enregistre AUCUN `Document` (la bibliothèque reste vide)
          // et n'applique pas le quota freemium. Un visiteur envoie `{}` et
          // reste anonyme, comme avant.
          const startRes = await postAvecFichier(`${API_BASE}/api/translate`, file, file.name, champs, {
            headers: { 'X-API-Key': API_KEY, ...authHeader(),
              ...(deviceSignalsRef.current ? await deviceHeaders() : {}) },
          });
          if (!startRes.ok) {
            const err = await startRes.json().catch(() => ({}));
            const betaError = String(err.reason || '').startsWith('beta_');
            // Pages offertes refusées par l'anti-abus : même issue qu'un manque
            // de crédits (achat), avec son propre message.
            const deviceLimit = err.reason === 'free_limit_device';
            const minutes = Math.max(1, Math.ceil(Number(startRes.headers.get('Retry-After') || 60) / 60));
            const detail = err.reason === 'beta_inactive' ? t('beta.inactive_error')
              : deviceLimit ? t('story.free_limit_device')
              : err.detail === 'service_sature' ? t('story.service_busy', { minutes })
              : err.detail === 'trop_de_requetes' ? t('story.rate_limited', { minutes })
              : err.detail === 'stockage_requis' ? t('library.storage_required')
              : betaError ? t('beta.translation_error') : err.detail || err.error || t('story.error_default');
            const is402 = startRes.status === 402;
            // 402 « crédits insuffisants » : le serveur dit COMBIEN de pages
            // acheter, et combien sont déjà couvertes si un partiel est possible.
            const credits = (err.reason === 'need_credits' || deviceLimit) && typeof err.pages_missing === 'number';
            const needed = credits ? err.pages_missing as number : null;
            const covered = (credits || betaError) && err.partial_possible === true
              && typeof err.pages_available === 'number' ? err.pages_available as number : null;
            setState((s) => ({
              ...s, isTranslating: false, error: detail,
              limitReached: is402 && !betaError, creditsNeeded: needed, pagesCovered: covered,
              creditsReason: deviceLimit ? detail : null,
              imagesNeeded: credits && Number(err.images_needed) > 0 ? Number(err.images_needed) : null,
            }));
            throw new Error(detail);
          }
          const { job_id, document_id, ocr_pages, can_download, read_clear, pages_libres,
            pages_libres_numeros, images: imagesAcceptees } = await startRes.json();
          setState((s) => ({
            ...s,
            // Pages payées en clair, même s'il reste des pages libres : le
            // serveur filigrane celles-ci page par page.
            canReadClear: (read_clear ?? can_download) === true,
            pagesLibres: typeof pages_libres === 'number' ? pages_libres : 0,
            pagesLibresNumeros: Array.isArray(pages_libres_numeros) ? pages_libres_numeros : [],
            documentId: typeof document_id === 'string' ? document_id : null,
            ocrPages: typeof ocr_pages === 'number' ? ocr_pages : 0,
          }));
          // Images demandées mais écartées par le serveur (scan, par exemple) :
          // l'utilisateur doit le savoir, sa figure restera dans la langue d'origine.
          const avis = [
            ...phrasesAvis({ type: 'ocr', pages: ocr_pages }, t),
            images && imagesAcceptees === undefined ? t('story.images_skipped') : '',
          ].filter(Boolean).join(' ');
          if (avis) setState((s) => ({ ...s, notice: avis }));
          jobIdRef.current = job_id;
          documentIdRef.current = typeof document_id === 'string' ? document_id : null;
          // Le serveur a enregistré le Document AVANT de répondre : ce qui
          // dépendait de son existence peut maintenant se faire.
          onAccepted?.();

          // Une coupure du flux (veille, réseau, jeton expiré) n'arrête PAS le
          // travail côté serveur : les événements restent dans son journal. On
          // se reconnecte donc avant de conclure à l'échec — sinon l'indicateur
          // disparaissait et l'aperçu se figeait sur une traduction en cours.
          let tentatives = 0;
          let fini = false;          // done/error reçu : plus de reconnexion
          // Numéro du dernier événement reçu : la reconnexion demande la suite
          // (`depuis`), sans rejouer les pages déjà traitées.
          let dernierRecu = 0;

          const ouvrir = () => {
            // Le JWT passe en query : EventSource ne porte pas de header, et le
            // backend n'accepte pas un flux anonyme (il dévoilerait le nom du
            // fichier et l'avancement d'autrui).
            const es = new EventSource(
              `${API_BASE}/api/translate/events/${job_id}?token=${encodeURIComponent(accessToken() ?? '')}`
              + `&depuis=${dernierRecu}`,
            );
            esRef.current = es;
            // Reconnecté : rattraper l'aperçu produit pendant la coupure.
            es.onopen = () => { if (tentatives > 0) fetchPartial(); };

            es.onmessage = async (e) => {
              if (!e.data || e.data.startsWith(':')) return;
              tentatives = 0;
              const numero = Number(e.lastEventId);
              if (numero > dernierRecu) dernierRecu = numero;
              let msg: Record<string, unknown>;
              try { msg = JSON.parse(e.data); } catch { return; }
              const type = msg.type as string;

              if (type === 'queued') {
                // Aucun worker libre : le job attend son tour dans la file de
                // priorité. On l'affiche sans rien changer d'autre.
                const ahead = (msg.ahead as number) ?? 0;
                const queueEta = typeof msg.attente_s === 'number'
                  ? { attenteS: msg.attente_s, seuilS: (msg.seuil_s as number | null) ?? null, recuA: Date.now() }
                  : null;
                setState((s) => ({ ...s, queuePosition: ahead, queueEta }));
                return;
              }
              // Tout autre événement veut dire que le job a QUITTÉ la file (un
              // worker l'a pris) : on efface l'état d'attente une bonne fois.
              setState((s) => (s.queuePosition === null ? s : { ...s, queuePosition: null, queueEta: null }));

              // Bilans (images, objets, termes harmonisés) : même phrase qu'à la
              // réouverture depuis « Mes documents » (lib/avis).
              if (TYPES_AVIS.includes(type)) {
                const phrases = phrasesAvis(msg, t);
                if (phrases.length) {
                  setState((s) => ({ ...s, notice: [s.notice, ...phrases].filter(Boolean).join(' ') }));
                }
                return;
              }

              if (type === 'start') {
                const total = (msg.total as number) ?? null;
                setState((s) => {
                  const statuses: Record<number, PageStatus> = {};
                  if (total) for (let i = 1; i <= total; i++) statuses[i] = 'waiting';
                  return { ...s, totalPages: total, pageStatuses: statuses };
                });
              } else if (type === 'page') {
                const page = msg.page as number;
                const status = msg.status as PageStatus;
                statusesRef.current[page] = status;
                if ((status === 'done' || status === 'copied') && msg.apercu === false) noPreviewRef.current.add(page);
                setState((s) => ({
                  ...s,
                  pageStatuses: { ...s.pageStatuses, [page]: status },
                  totalPages: (msg.total as number) ?? s.totalPages,
                }));
                if (status === 'done' || status === 'copied') {
                  fetchPartial();
                }
              } else if (type === 'partial') {
                // PPTX PROGRESSIF : le backend signale qu'un nouveau PDF partiel
                // est PRÊT à être récupéré — d'abord le SOCLE (le document
                // d'origine, `pages: 0`), puis chaque lot de diapositives
                // greffées. C'est LE signal d'affichage progressif.
                //
                // Sans ce handler, l'aperçu ne se rafraîchissait que sur les
                // événements `page`. En traduction IA (lente), ça suffisait par
                // hasard : les `page` s'espaçaient assez pour laisser le partiel
                // se préparer. Mais en mode STRUCTURE (sans IA), toutes les pages
                // « terminent » en quelques millisecondes — AVANT que LibreOffice
                // ait converti la moindre diapositive. Les `fetchPartial` de ces
                // `page` tombaient dans le vide, et les partiels réellement prêts
                // (émis APRÈS, en `partial`) étaient ignorés : on ne voyait donc
                // RIEN jusqu'à la fin. En écoutant `partial`, l'original apparaît
                // dès que le socle est prêt, puis l'aperçu se remplit au rythme
                // réel des conversions — quelle que soit la vitesse de traduction.
                fetchPartial();
              } else if (type === 'done') {
                fini = true;
                es.close();
                esRef.current = null;
                try {
                  const dlRes = await lireSuivi(`${API_BASE}/api/translate/result/${job_id}`, suivi.signal);
                  const filename = (msg.filename as string) ||
                    file.name.replace(/\.[^/.]+$/, '') + '_TRADUIT.' + file.name.split('.').pop();

                  // 402 = le FORFAIT parle, ce n'est pas une panne. Un plan
                  // d'essai n'a pas droit au résultat téléchargeable ; il a droit
                  // à l'aperçu (partiel rastérisé et filigrané). Traiter ce refus
                  // comme une erreur laissait la traduction bloquée sur « page en
                  // attente » alors qu'elle avait parfaitement abouti.
                  //
                  // On REDEMANDE le partiel ICI, maintenant qu'il est GARANTI
                  // complet côté serveur. Indispensable pour le PPTX : son partiel
                  // est converti en PDF de façon asynchrone (LibreOffice, ~10 s) et
                  // n'était souvent pas encore prêt au dernier événement `page` —
                  // `lastPartialRef` restait alors vide et l'essai voyait une
                  // erreur au lieu de son aperçu.
                  if (dlRes.status === 402) {
                    let blob = lastPartialRef.current;
                    try {
                      const fiche = modeRef.current === 'blob' ? null : await lireFiche(job_id, suivi.signal);
                      if (fiche) blob = fiche.terminee();
                      else if (modeRef.current !== 'pages') {
                        const pr = await lireSuivi(`${API_BASE}/api/translate/partial/${job_id}`, suivi.signal);
                        if (pr.status === 200) blob = await pr.blob();
                      }
                    } catch {
                      // réseau : on se rabat sur le dernier partiel connu
                    }
                    // Suivi abandonné pendant la lecture (nouveau job, Retour) :
                    // le partiel de ce job ne doit pas s'écrire dans le suivant.
                    if (suivi.signal.aborted) { reject(new Error('stopped')); return; }
                    if (jobIdRef.current !== job_id) return;   // un autre job a pris la suite
                    if (blob) {
                      // Partiel complet côté serveur : toutes les pages terminées
                      // y sont, sauf celles dont la greffe a échoué.
                      const ready: Record<number, true> = {};
                      for (const p of Object.keys(statusesRef.current).map(Number)) {
                        if (!noPreviewRef.current.has(p)) ready[p] = true;
                      }
                      const parPages = blob instanceof ApercuPages ? blob : null;
                      if (parPages && !parPages.complet) {
                        // Seules les pages que le serveur détient sont montrées.
                        for (const p of Object.keys(ready).map(Number)) {
                          if (!parPages.fiche.pretes.includes(p)) delete ready[p];
                        }
                      }
                      const final = blob;
                      setState((s) => ({ ...s, isTranslating: false, partialBlob: final, readyPages: ready, result: { blob: final, filename } }));
                      // Aperçu par pages : ce n'est pas un fichier, l'accueil
                      // doit le montrer comme aperçu, pas comme résultat.
                      resolve(parPages ? { blob, filename, apercu: parPages } : { blob, filename });
                      return;
                    }
                  }
                  if (!dlRes.ok) {
                    const err = await dlRes.json().catch(() => ({}));
                    throw new Error(messageServeur(err, i18n.t('common.download_failed')));
                  }
                  const blob = await dlRes.blob();
                  // Aperçu : le résultat se montre tel quel, sauf pour une
                  // présentation : on garde l'aperçu PDF du serveur, complet à
                  // ce stade ; reconvertir le fichier final laissait les pages
                  // en « Préparation de l'aperçu… » après « Traduction terminée ».
                  // Les autres formats (DOCX, XLSX) n'ont pas d'aperçu progressif.
                  let apercu: Blob | null = blob;
                  if (filename.toLowerCase().endsWith('.pptx')) {
                    apercu = lastPartialRef.current;
                    try {
                      const fiche = modeRef.current === 'blob' ? null : await lireFiche(job_id, suivi.signal);
                      if (fiche) apercu = fiche.terminee();
                      else if (modeRef.current !== 'pages') {
                        const pr = await lireSuivi(`${API_BASE}/api/translate/partial/${job_id}`, suivi.signal);
                        if (pr.status === 200) apercu = await pr.blob();
                      }
                    } catch {
                      // réseau : on garde le dernier partiel reçu
                    }
                  }
                  if (jobIdRef.current !== job_id) return;   // un autre job a pris la suite
                  setState((s) => {
                    // Résultat final : toutes les pages sont traduites.
                    const ready: Record<number, true> = {};
                    for (let p = 1; p <= (s.totalPages ?? 0); p++) ready[p] = true;
                    // Aperçu par pages : une page que le serveur n'a pas rendue
                    // resterait blanche ; elle garde son état « en préparation ».
                    if (apercu instanceof ApercuPages && !apercu.complet) {
                      for (const p of Object.keys(ready).map(Number)) {
                        if (!apercu.fiche.pretes.includes(p)) delete ready[p];
                      }
                    }
                    return { ...s, isTranslating: false, partialBlob: apercu, readyPages: ready, result: { blob, filename } };
                  });
                  // Hors présentation, l'aperçu est le fichier lui-même.
                  resolve(apercu === blob ? { blob, filename } : { blob, filename, apercu });
                } catch (dlErr) {
                  // Suivi abandonné (nouvelle traduction, retour) : l'écran
                  // appartient déjà à un autre job, rien à y écrire.
                  if (suivi.signal.aborted) {
                    reject(new Error('stopped'));
                    return;
                  }
                  const m = dlErr instanceof Error ? dlErr.message : t('story.error_translation_failed');
                  setState((s) => ({ ...s, isTranslating: false, error: m }));
                  reject(new Error(m));
                }
              } else if (type === 'error') {
                fini = true;
                es.close();
                esRef.current = null;
                const m = (msg.message as string) || t('story.error_translation_failed');
                setState((s) => ({ ...s, isTranslating: false, error: m }));
                reject(new Error(m));
              } else if (type === 'stopped') {
                // Pause ou annulation : les pages faites restent à l'écran
                // (dernier partiel), le document se reprend depuis la
                // bibliothèque. Ni erreur ni résultat.
                fini = true;
                es.close();
                esRef.current = null;
                await fetchPartial();
                if (suivi.signal.aborted) {
                  reject(new Error('stopped'));
                  return;
                }
                // Les pages en vol sont abandonnées par le serveur : elles
                // repassent « en attente », sans quoi leurs vignettes tournaient.
                setState((s) => ({
                  ...s, isTranslating: false, queuePosition: null, queueEta: null,
                  pageStatuses: Object.fromEntries(Object.entries(s.pageStatuses).map(
                    ([p, st]) => [p, st === 'done' || st === 'copied' ? st : 'waiting'])),
                  notice: t(msg.mode === 'cancelled' ? 'story.stopped_cancelled' : 'story.stopped_paused'),
                }));
                reject(new Error('stopped'));
              }
            };

            es.onerror = () => {
              es.close();
              if (esRef.current !== es) return;   // annulé ou remplacé entre-temps
              esRef.current = null;
              if (fini) return;
              if (tentatives < MAX_RECONNEXIONS) {
                const delai = 1000 * 2 ** tentatives;   // 1, 2, 4, 8, 16 s
                tentatives += 1;
                const minuterie = setTimeout(async () => {
                  // Le jeton a pu expirer pendant la traduction : le serveur
                  // refuserait alors le flux, indéfiniment.
                  await refreshAccessToken().catch(() => null);
                  // Annulé pendant le rafraîchissement : ne pas rouvrir.
                  if (reconnectTimerRef.current !== minuterie) return;
                  reconnectTimerRef.current = null;
                  if (jobIdRef.current === job_id && !fini) ouvrir();
                }, delai);
                reconnectTimerRef.current = minuterie;
                return;
              }
              setState((s) => {
                // Une coupure APRÈS le done final n'est pas une erreur.
                if (!s.isTranslating) return s;
                return { ...s, isTranslating: false, error: t('story.error_connection_lost') };
              });
              reject(new Error(t('story.error_connection_lost')));
            };
          };
          ouvrir();
        } catch (err) {
          const m = messageErreur(err, t('story.error_unknown'));
          setState((s) => ({ ...s, isTranslating: false, error: m }));
          reject(new Error(m));
        }
      });
    },
    [fetchPartial, lireFiche, oublierPages],
  );

  const reset = useCallback(() => {
    esRef.current?.close();
    esRef.current = null;
    if (reconnectTimerRef.current) clearTimeout(reconnectTimerRef.current);
    reconnectTimerRef.current = null;
    jobIdRef.current = null;
    suiviRef.current.abort();
    suiviRef.current = new AbortController();
    documentIdRef.current = null;
    lastPartialRef.current = null;
    oublierPages();
    setState(EMPTY);
  }, [oublierPages]);

  return { ...state, start, cancel, stop, reset };
}
