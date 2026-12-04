import { useState, useCallback, useEffect, useMemo, useRef } from 'react';
import { useAuth } from '../contexts/AuthContext';
import api, { authFetch } from '../services/api';
import i18n from '../i18n';
import { SourcePages } from '../lib/apercuPages';
import { showToast } from '../components/ui/Toast';
import type { PageStatus } from './useStreamingTranslation';
import type { Avis } from '../lib/avis';
import { useSondage } from './useSondage';
import { estSature, issueDe, lireRetryAfter, type IssueSondage } from '../services/sondage';

/** Le serveur refuse l'accès à un document archivé (plus de 30 jours, compte
 *  sans stockage) par un 403 `stockage_requis`. On le dit à l'utilisateur au
 *  lieu de laisser l'action sans effet. Retourne vrai si la réponse était ce refus. */
export async function signalerStockageRequis(res: Response): Promise<boolean> {
  if (res.status !== 403) return false;
  try {
    const corps = await res.clone().json();
    if (corps?.detail !== 'stockage_requis') return false;
  } catch {
    return false;
  }
  showToast('error', i18n.t('library.storage_required'));
  stockageSignale = true;
  return true;
}

let stockageSignale = false;
/** Vrai si « stockage requis » a été affiché depuis le dernier appel : l'appelant
 *  n'ajoute pas alors un second message d'erreur pour le même échec. */
export function consommerSignalStockage(): boolean {
  const v = stockageSignale;
  stockageSignale = false;
  return v;
}

/** Réponse de `/preview`. `pretes` / `etats` ne sont remplis que pour un
 *  document EN COURS de traduction. */
export interface PreviewResult {
  blob: Blob | null;
  full: boolean;
  inProgress: boolean;
  pretes: Record<number, true>;
  etats: Record<number, PageStatus>;
  /** En file d'attente (`X-File-Attente`) : rang et attente estimée. */
  attente?: FileAttente | null;
  /** 404 : la traduction n'existe plus sur le serveur. */
  missing?: boolean;
  /** 429/503 : le serveur demande d'attendre ; `Retry-After` en secondes, ou
   *  null s'il n'en donne pas. Absent pour toute autre réponse. */
  sature?: number | null;
}

/** Lecture refusée : le statut et `Retry-After` servent au rythme du suivi. */
export class ErreurLecture extends Error {
  readonly status: number;
  readonly retryAfter: number | null;
  constructor(status: number, retryAfter: number | null) {
    super(`lecture refusée ${status}`);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

/** Place d'un document dans la file d'attente du serveur. */
export interface FileAttente { ahead: number; attenteS: number; seuilS: number | null }

/** Image traduite d'un document (`GET /api/documents/{id}/images`). */
export interface DocImage {
  cle: string;
  /** Remise à l'original : le rendu montre l'image d'origine. */
  originale: boolean;
  pages: number[];
  vignette_traduite: string | null;
  vignette_originale: string | null;
}

/** Choix sur une page illisible (`vide`) ou hors sélection (`retirer`). */
export type ChoixPage = 'original' | 'vide' | 'traduire' | 'retirer';

/** Page de scan non lue (`GET /api/documents/{id}/pages-illisibles`). */
export interface PageIllisible {
  page: number;
  /** `solde` si le solde manquait à la lecture, `hors_selection` pour une
   *  page laissée hors de la sélection, sinon `null`. */
  motif: string | null;
  /** `null` : le client n'a pas encore décidé pour cette page. */
  choix: Exclude<ChoixPage, 'traduire'> | null;
}

export interface PagesIllisibles {
  pages: PageIllisible[];
  /** Pages en cours de lecture forcée. */
  en_cours: number[];
  /** Traduction en cours : pages déjà lues, choix possible seulement à la fin. */
  provisoire?: boolean;
  /** Pages lues sans aucun texte : rien à traduire ni à décider. */
  blanches?: number[];
}

/** Réponse d'un choix : l'état à jour, ou le message d'un refus. */
export type ResultatChoix = { ok: true; etat: PagesIllisibles } | { ok: false; message: string | null };

export interface DocMeta {
  id: string;
  filename: string;
  originalName: string;
  targetLang: string;
  date: string;
  sizeByes: number;
  ext: string;
  /** Ce document est-il PAYÉ ? C'est lui, et non le plan, qui ouvre le
   *  téléchargement et l'aperçu en clair (miroir de `_may_read_clear`). */
  paid: boolean;
  /** Pages traduites mais non payées (mode libre) : visibles en aperçu
   *  filigrané, absentes du fichier tant qu'elles ne sont pas achetées. */
  pagesLibres: number;
  /** Numéros de ces pages libres : l'aperçu les voile une à une. */
  pagesLibresNumeros: number[];
  /** Nombre de pages — sert à calculer ce que coûtera son déblocage. */
  pageCount: number;
  /** `translating` · `done` · `error` · `interrupted` (serveur arrêté en
   *  cours de route : à reprendre) · `paused` / `cancelled` (arrêt demandé
   *  par le client : à reprendre aussi) · `resumed` (repris par une autre
   *  traduction, qui porte la suite). C'est la SEULE source de vérité sur
   *  l'état d'une traduction : elle vit en base, donc elle survit à une
   *  déconnexion comme à un redémarrage du serveur. */
  status: string;
  /** Pages terminées, à comparer à `pageCount`. */
  pagesDone: number;
  /** Job vivant d'un document `translating` : sert à Pause / Annuler. */
  jobId?: string | null;
  /** Scan terminé : pages illisibles sans choix du client. */
  pagesADecider?: number;
  /** Scan terminé : pages en relecture (« traduire quand même »). */
  pagesRelues?: number;
  /** Messages de la traduction, réaffichés à la réouverture (lib/avis). */
  avis?: Avis[];
  /** En file d'attente : pas encore commencé, en attente d'une place. */
  attente?: FileAttente | null;
  /** Langue source déclarée à l'envoi (`auto` quand elle a été détectée). */
  sourceLang: string;
  /** Document archivé : listé, mais son contenu demande un forfait avec stockage. */
  archive: boolean;
  /** Date (ISO) jusqu'à laquelle le document restait accessible, si connue. */
  accesJusquAu: string | null;
  /** Réglages d'origine : « Reprendre » relance avec eux, donc sur les pages
   *  déjà traduites. Absents sur les documents d'avant leur enregistrement. */
  reglages?: { pages: string; precise: boolean; beta: boolean; qsuffix?: string } | null;
  /** blob dispo uniquement pour les visiteurs (en mémoire) */
  _blob?: Blob;
}

/** Statuts d'un document arrêté avant la fin (miroir de
 *  `jobs.STATUTS_REPRENABLES`) : ses pages faites sont gardées et livrées,
 *  « Reprendre » ne débite que le reste. */
export const STATUTS_REPRENABLES: readonly string[] = ['interrupted', 'paused', 'cancelled'];

/** UNE traduction de la réponse serveur. Elle existait en double dans ce
 *  fichier : le jour où un champ s'ajoute, une des deux copies l'oublie —
 *  c'est exactement ce qui serait arrivé à `paid`. */
function toMeta(d: any): DocMeta {
  return {
    id: d.id,
    filename: d.original_name,
    originalName: d.original_name,
    targetLang: d.target_lang,
    date: d.created_at,
    sizeByes: d.size_bytes,
    ext: d.original_name.split('.').pop()?.toLowerCase() ?? 'pdf',
    paid: !!d.paid,
    pagesLibres: d.pages_libres ?? 0,
    pagesLibresNumeros: Array.isArray(d.pages_libres_numeros) ? d.pages_libres_numeros : [],
    pageCount: d.page_count ?? 1,
    status: d.status ?? 'done',
    pagesDone: d.pages_done ?? 0,
    reglages: d.reglages ?? null,
    jobId: d.job_id ?? null,
    pagesADecider: d.pages_a_decider ?? 0,
    pagesRelues: d.pages_relues ?? 0,
    avis: Array.isArray(d.avis) ? d.avis : [],
    attente: d.attente ? { ahead: d.attente.ahead, attenteS: d.attente.attente_s, seuilS: d.attente.seuil_s ?? null } : null,
    sourceLang: d.source_lang ?? 'auto',
    archive: !!d.archive,
    accesJusquAu: d.acces_jusqu_au ?? null,
    _blob: undefined,
  };
}

const LS_LEGACY = 'precis_doc_library';

/** Temps laissé pour annuler une suppression avant qu'elle parte au serveur. */
export const DELAI_ANNULATION_MS = 5000;

/**
 * Bibliothèque de documents.
 *
 * - Visiteur (non connecté) : stockage mémoire uniquement, rien n'est persisté.
 *   Fermer l'onglet = tout est perdu.
 * - Connecté : documents chargés depuis /api/documents, téléchargement via
 *   /api/documents/{id}/download. Pas de localStorage, pas d'IndexedDB.
 */
export function useDocumentLibrary() {
  const { user, refreshUser } = useAuth();
  const [tousDocuments, setDocuments] = useState<DocMeta[]>([]);
  // Suppressions annulables en cours : la ligne est masquée tout de suite, la
  // requête ne part qu'au bout du délai, et seulement si rien n'a été annulé.
  const [masques, setMasques] = useState<ReadonlySet<string>>(() => new Set());
  const documents = useMemo(
    () => (masques.size ? tousDocuments.filter(d => !masques.has(d.id)) : tousDocuments),
    [tousDocuments, masques]);
  const enAttente = useRef(new Map<string, number>());
  const userRef = useRef(user);
  userRef.current = user;
  const [loading, setLoading] = useState(false);
  /** La liste du serveur a été lue au moins une fois (distingue « vide » de « pas encore là »). */
  const [charge, setCharge] = useState(false);
  /** La dernière lecture de la liste a échoué (réseau ou serveur). */
  const [erreur, setErreur] = useState(false);

  // Nettoyer les anciennes données localStorage au montage
  useEffect(() => {
    try { localStorage.removeItem(LS_LEGACY); } catch { /* ignore */ }
  }, []);

  /** Relire la liste au serveur. Après un paiement, `paid` a changé côté
   *  base : sans relecture, le bouton continuerait d'afficher « Payer » sur un
   *  document que l'utilisateur vient de régler. */
  const refresh = useCallback(async (): Promise<IssueSondage> => {
    if (!user) return { etat: 'ok' };
    try {
      const res = await api.get('/api/documents');
      if (res.ok) setDocuments((res.data as any[]).map(toMeta));
      setErreur(!res.ok);
      return issueDe(res.status, res.ok, res.retryAfter);
    } catch {
      setErreur(true);
      return { etat: 'echec' };
    } finally {
      setCharge(true);
    }
  }, [user]);

  // Connecté → charger depuis l'API
  useEffect(() => {
    if (!user) return;
    (async () => {
      setLoading(true);
      await refresh();
      setLoading(false);
    })();
  }, [user, refresh]);

  /** Y a-t-il au moins une traduction en cours ? */
  const enCours = documents.some(d => d.status === 'translating' || (d.pagesRelues ?? 0) > 0);

  // Une relecture « traduire quand même » s'achève : la page a pu être
  // débitée, le solde affiché doit suivre.
  const relues = documents.reduce((n, d) => n + (d.pagesRelues ?? 0), 0);
  const reluesAvant = useRef(relues);
  useEffect(() => {
    if (relues < reluesAvant.current) refreshUser();
    reluesAvant.current = relues;
  }, [relues, refreshUser]);

  // Tant qu'une traduction tourne, on relit la liste. C'est ce qui rend le
  // suivi INDÉPENDANT de la session qui a lancé le travail : l'avancement est
  // en base, donc un autre onglet, un autre appareil, ou la même personne
  // après reconnexion, le voient avancer.
  //
  // On n'interroge QUE s'il y a quelque chose à suivre — un intervalle qui
  // tourne en permanence sur une bibliothèque au repos ne fait que du bruit.
  // Ni onglet caché, ni rythme fixe : `useSondage` espace après un refus et
  // respecte `Retry-After` (lot 5, M7).
  const { sature: ralenti } = useSondage(!!user && enCours, 4000, refresh);

  /** Ajouter un document (blob + meta). Visiteur = mémoire, Connecté = déjà fait côté backend. */
  const saveDocument = useCallback(async (
    blob: Blob, filename: string,
    // `paid` et `pageCount` ne sont PAS demandés à l'appelant : ils viennent du
    // serveur pour un compte connecté, et n'ont pas de sens pour un visiteur
    // (rien n'est persisté, donc rien n'est payé).
    meta: Omit<DocMeta,
      'id' | 'date' | 'sizeByes' | 'filename' | '_blob'
      | 'paid' | 'pagesLibres' | 'pagesLibresNumeros' | 'pageCount' | 'status' | 'pagesDone'
      | 'sourceLang' | 'archive' | 'accesJusquAu'> & { sourceLang?: string },
  ): Promise<string> => {
    const id = crypto.randomUUID();
    const doc: DocMeta = {
      ...meta, id, filename,
      date: new Date().toISOString(),
      sizeByes: blob.size,
      paid: false,
      pagesLibres: 0,
      pagesLibresNumeros: [],
      pageCount: 1,
      status: 'done',
      pagesDone: 1,
      sourceLang: meta.sourceLang ?? 'auto',
      archive: false,
      accesJusquAu: null,
      _blob: blob,
    };
    if (user) {
      // Pour les connectés, le blob est déjà sauvegardé côté backend
      // lors de la traduction. On recharge la liste.
      const res = await api.get('/api/documents');
      if (res.ok) setDocuments((res.data as any[]).map(toMeta));
      return id;
    }
    setDocuments(prev => [doc, ...prev]);
    return id;
  }, [user]);

  /** Récupérer le blob d'un document. Connecté = download API, Visiteur = mémoire.
   *
   *  `authFetch` et pas `api.get` : ce dernier fait `res.json()` et ne peut donc
   *  JAMAIS rendre un blob (`res.data instanceof Blob` était toujours faux, le
   *  premier appel était perdu à chaque fois). Le repli lisait le token dans
   *  `localStorage` — donc l'ANCIEN après un refresh, d'où des 401 sur une
   *  session pourtant valide. `authFetch` prend le token en mémoire et rejoue
   *  l'appel après refresh. */
  const getBlob = useCallback(async (id: string): Promise<Blob | undefined> => {
    if (user) {
      const res = await authFetch(`/api/documents/${id}/download`);
      if (!res.ok) { await signalerStockageRequis(res); return undefined; }
      return res.blob();
    }
    return documents.find(d => d.id === id)?._blob;
  }, [user, documents]);

  /** Blob d'AFFICHAGE : passe par /preview, qui rastérise et filigrane pour un
   *  plan d'essai. « Aperçu » ne doit jamais emprunter /download — c'est par là
   *  qu'un compte gratuit récupérait sa traduction en clair. */
  const getPreviewBlob = useCallback(async (
    id: string, page?: number,
  ): Promise<PreviewResult | undefined> => {
    if (user) {
      // `page` restreint le RENDU à la page regardée (280 s le document
      // entier contre ~10 s la page seule, mesuré sur 285 pages). Mais si le
      // serveur possède le rendu COMPLET en cache, il l'envoie directement et
      // le dit par `X-Render: full` : le client a alors tout le document
      // traduit et n'a PLUS RIEN à demander pendant la navigation.
      //
      // Document encore EN COURS de traduction : `partial` (pages déjà
      // traduites) ou `pending` (aucune encore, 202 sans corps). Ni l'un ni
      // l'autre ne se garde en cache : l'appelant redemande jusqu'au rendu final.
      const q = page && page > 0 ? `?page=${page}` : '';
      const res = await authFetch(`/api/documents/${id}/preview${q}`);
      if (res.status === 404) {
        return { blob: null, full: false, inProgress: false, pretes: {}, etats: {}, missing: true };
      }
      if (estSature(res.status)) {
        return { blob: null, full: false, inProgress: true, pretes: {}, etats: {},
                 sature: lireRetryAfter(res.headers.get('Retry-After')) };
      }
      if (!res.ok) { await signalerStockageRequis(res); return undefined; }
      const render = res.headers.get('X-Render');
      // 202 = rien encore : même si `X-Render` n'est pas lisible (autre origine),
      // un corps vide ne doit jamais passer pour la traduction.
      const pending = render === 'pending' || res.status === 202;
      // En cours : le serveur dit quelles pages le fichier montre VRAIMENT
      // traduites, et l'étape de chacune — l'aperçu rouvert n'a pas le flux.
      const pretes: Record<number, true> = {};
      for (const p of (res.headers.get('X-Pages-Pretes') ?? '').split(',')) {
        if (p) pretes[Number(p)] = true;
      }
      const etats: Record<number, PageStatus> = {};
      for (const e of (res.headers.get('X-Pages-Etats') ?? '').split(',')) {
        const [p, s] = e.split(':');
        if (p && s) etats[Number(p)] = s as PageStatus;
      }
      // En file : « rang:attente_s:seuil_s » — l'aperçu rouvert n'a pas
      // l'événement `queued` du flux, il n'aurait rien dit de l'attente.
      const [rang, attenteS, seuilS] = (res.headers.get('X-File-Attente') ?? '').split(':');
      const attente = rang ? { ahead: Number(rang), attenteS: Number(attenteS), seuilS: seuilS ? Number(seuilS) : null } : null;
      return {
        attente,
        blob: pending ? null : await res.blob(),
        full: render === 'full',
        inProgress: pending || render === 'partial',
        pretes,
        etats,
      };
    }
    const blob = documents.find(d => d.id === id)?._blob;
    return blob ? { blob, full: true, inProgress: false, pretes: {}, etats: {} } : undefined;
  }, [user, documents]);

  /** Le fichier SOURCE tel que déposé — panneau gauche de l'aperçu.
   *  `/download` rend la traduction dès qu'elle existe : il ne peut pas servir
   *  à ça. Sans cette route, le viewer n'avait pas de source et affichait le
   *  PDF de DÉMO à côté du document de l'utilisateur. */
  /** @param asPdf demander la source DÉJÀ convertie en PDF (panneau gauche de
   *   l'aperçu). Sans lui, le client téléchargeait le fichier natif puis le
   *   renvoyait au serveur pour conversion : trois transferts, et un panneau
   *   blanc dès que ce détour échouait. La relance d'une traduction, elle, a
   *   besoin du fichier NATIF — elle appelle donc sans ce drapeau. */
  const getOriginalBlob = useCallback(async (
    id: string, asPdf = false, ext?: string,
  ): Promise<Blob | undefined> => {
    if (!user) return undefined;
    const telecharger = async (q: string) => {
      const res = await authFetch(`/api/documents/${id}/original${q}`);
      if (!res.ok) { await signalerStockageRequis(res); return undefined; }
      return res.blob();
    };
    // Présentation : l'original se lit page par page ; le PDF entier ne sert
    // que si le serveur ne la découpe pas (20 diapositives ou moins).
    if (asPdf && ext === 'pptx') {
      return new SourcePages(`${id}.pptx`, `/api/documents/${id}/original/pages`, '',
        () => telecharger('?as=pdf'));
    }
    return telecharger(asPdf ? '?as=pdf' : '');
  }, [user]);

  const masquer = useCallback((id: string) => {
    setMasques(prev => new Set(prev).add(id));
  }, []);
  const demasquer = useCallback((id: string) => {
    setMasques(prev => {
      if (!prev.has(id)) return prev;
      const suite = new Set(prev);
      suite.delete(id);
      return suite;
    });
  }, []);

  /** Suppression côté serveur. Un document déjà parti (404) compte comme supprimé. */
  const supprimerSurServeur = useCallback(async (id: string): Promise<boolean> => {
    if (!user) return true;
    try {
      const res = await api.delete(`/api/documents/${id}`);
      return res.ok || res.status === 404;
    } catch {
      return false;
    }
  }, [user]);

  /** Supprime sans délai (relance acceptée, sélection, « Tout effacer »). Les
   *  documents qui échouent restent dans la liste ; un bilan le dit. */
  const supprimerLot = useCallback(async (ids: string[]) => {
    const lancer = async (lot: string[]): Promise<void> => {
      const partis = new Set<string>();
      for (const id of lot) if (await supprimerSurServeur(id)) partis.add(id);
      if (partis.size) setDocuments(prev => prev.filter(d => !partis.has(d.id)));
      const restants = lot.filter(id => !partis.has(id));
      if (restants.length > 0) {
        showToast('error', i18n.t('library.delete_report', {
          done: partis.size, total: lot.length, count: restants.length,
        }), undefined, { label: i18n.t('common.retry'), onClick: () => { void lancer(restants); } });
      }
    };
    await lancer(ids);
  }, [supprimerSurServeur]);

  /** Par défaut, la suppression est annulable pendant `DELAI_ANNULATION_MS` ;
   *  `immediat` la fait partir tout de suite et lève une erreur si elle échoue. */
  const deleteDocument = useCallback(async (id: string, options?: { immediat?: boolean }) => {
    if (options?.immediat) {
      if (!(await supprimerSurServeur(id))) throw new Error('delete_failed');
      setDocuments(prev => prev.filter(d => d.id !== id));
      return;
    }
    if (enAttente.current.has(id)) return;
    masquer(id);
    const envoyer = async () => {
      enAttente.current.delete(id);
      if (await supprimerSurServeur(id)) {
        setDocuments(prev => prev.filter(d => d.id !== id));
        demasquer(id);
      } else {
        demasquer(id);
        showToast('error', i18n.t('library.delete_failed'));
      }
    };
    enAttente.current.set(id, window.setTimeout(envoyer, DELAI_ANNULATION_MS));
    showToast('info', i18n.t('library.deleted'), undefined, {
      label: i18n.t('library.undo'),
      onClick: () => {
        const minuteur = enAttente.current.get(id);
        if (minuteur === undefined) return;   // déjà parti : trop tard
        window.clearTimeout(minuteur);
        enAttente.current.delete(id);
        demasquer(id);
      },
    }, { duration: DELAI_ANNULATION_MS });
  }, [supprimerSurServeur, masquer, demasquer]);

  // Page quittée ou onglet fermé pendant le délai : on n'attend plus, la
  // suppression part tout de suite (`keepalive` la laisse finir après la
  // fermeture). Sans cela, un document que l'utilisateur a supprimé reviendrait.
  useEffect(() => {
    const envoyerTout = () => {
      const ids = Array.from(enAttente.current.keys());
      for (const minuteur of enAttente.current.values()) window.clearTimeout(minuteur);
      enAttente.current.clear();
      if (!userRef.current) return;
      for (const id of ids) {
        authFetch(`/api/documents/${id}`, { method: 'DELETE', keepalive: true }).catch(() => { /* rien à faire */ });
      }
    };
    window.addEventListener('pagehide', envoyerTout);
    return () => {
      window.removeEventListener('pagehide', envoyerTout);
      envoyerTout();
    };
  }, []);

  const deleteDocuments = useCallback(
    (ids: string[]) => supprimerLot(ids), [supprimerLot]);

  const clearAll = useCallback(
    () => supprimerLot(documents.map(d => d.id)), [supprimerLot, documents]);

  /** Images traduites d'un document du compte ; `[]` si aucune ou hors ligne. */
  const getDocumentImages = useCallback(async (id: string): Promise<DocImage[]> => {
    if (!user) return [];
    const res = await api.get(`/api/documents/${id}/images`);
    return res.ok ? ((res.data as { images?: DocImage[] }).images ?? []) : [];
  }, [user]);

  /** Remet une image à l'original (`true`) ou rétablit sa traduction. */
  const setImageOriginal = useCallback(async (
    id: string, cle: string, originale: boolean,
  ): Promise<boolean> => {
    if (!user) return false;
    return (await api.patch(`/api/documents/${id}/images`, { cle, originale })).ok;
  }, [user]);

  /** Pages de scan illisibles d'un document ; vide si aucune ou sans compte.
   *  Lève une erreur si la lecture échoue (réseau, serveur). */
  const getIllegiblePages = useCallback(async (id: string): Promise<PagesIllisibles> => {
    const vide = { pages: [], en_cours: [] };
    if (!user) return vide;
    const res = await api.get(`/api/documents/${id}/pages-illisibles`);
    if (res.status === 404) return vide;
    if (!res.ok) throw new ErreurLecture(res.status, res.retryAfter);
    return { ...vide, ...(res.data as Partial<PagesIllisibles>) };
  }, [user]);

  /** Garde l'original, laisse vide ou relance la lecture des pages données. */
  const setIllegiblePages = useCallback(async (
    id: string, pages: number[], choix: ChoixPage,
  ): Promise<ResultatChoix> => {
    if (!user) return { ok: false, message: null };
    const res = await api.patch(`/api/documents/${id}/pages-illisibles`, { pages, choix });
    if (res.ok) {
      // La carte de la bibliothèque suit le choix (à décider → relecture).
      refresh();
      return { ok: true, etat: res.data as PagesIllisibles };
    }
    const corps = (res.data ?? {}) as { message?: unknown; detail?: unknown };
    const message = typeof corps.message === 'string' ? corps.message
      : typeof corps.detail === 'string' ? corps.detail : null;
    return { ok: false, message: res.status === 402 || res.status === 409 ? message : null };
  }, [user, refresh]);

  return { documents, loading, charge, erreur, ralenti, refresh, saveDocument, getBlob, getPreviewBlob,
           getOriginalBlob, deleteDocument, deleteDocuments, clearAll, getDocumentImages, setImageOriginal,
           getIllegiblePages, setIllegiblePages };
}
