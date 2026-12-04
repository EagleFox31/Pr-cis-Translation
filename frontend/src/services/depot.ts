import { authHeader, refreshAccessToken } from './api';

const API_KEY = import.meta.env.VITE_API_KEY || '';
const API_BASE = import.meta.env.VITE_API_BASE || '';

/**
 * Envoi unique du fichier (docs/etude-test-gros-fichier.md, option C).
 *
 * Le fichier part UNE fois, dès qu'il est choisi. L'analyse, l'aperçu de
 * l'original et la traduction envoient ensuite son identifiant au lieu du
 * fichier. Si le dépôt échoue ou a expiré, chacun renvoie le fichier lui-même,
 * comme avant : le dépôt ne peut que faire gagner du temps.
 */
const depots = new WeakMap<Blob, string>();

/**
 * Dépôts faits depuis un document de la bibliothèque (« Relancer », « Traduire
 * à nouveau ») : le File est un simple repère VIDE, le contenu reste sur le
 * serveur. On retient le document d'origine pour refaire le dépôt s'il expire.
 */
const sourcesDocument = new WeakMap<Blob, string>();

export function depotDe(blob: Blob): string | undefined {
  return depots.get(blob);
}

/** Refus de débit (429) tolérés avant de rendre la main. */
const ESSAIS_APRES_REFUS = 5;

function attendre(secondes: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    if (signal.aborted) { reject(new DOMException('aborted', 'AbortError')); return; }
    const t = setTimeout(() => { signal.removeEventListener('abort', stop); resolve(); }, secondes * 1000);
    const stop = () => { clearTimeout(t); reject(new DOMException('aborted', 'AbortError')); };
    signal.addEventListener('abort', stop, { once: true });
  });
}

/** Identifiant du document de la bibliothèque d'où vient ce dépôt, s'il y en a un. */
export function documentSourceDe(blob: Blob): string | undefined {
  return sourcesDocument.get(blob);
}

/** Dépôt depuis la bibliothèque refusé : `statut` distingue un original
 *  disparu (404, 410) d'un serveur qui demande d'attendre (429, 503). */
export class ErreurDepotDocument extends Error {
  readonly statut: number;

  constructor(statut: number) {
    super(`depot_document_${statut}`);
    this.statut = statut;
  }

  get sature(): boolean {
    return this.statut === 429 || this.statut === 503;
  }
}

async function creerDepotDocument(docId: string): Promise<string> {
  const appel = () => fetch(`${API_BASE}/api/upload/document/${encodeURIComponent(docId)}`, {
    method: 'POST',
    headers: { 'X-API-Key': API_KEY, ...authHeader() },
  });
  let res = await appel();
  if (res.status === 401 && await refreshAccessToken()) res = await appel();
  // Refus de débit ou service saturé : le serveur demande d'attendre, pas de
  // renvoyer le fichier. Même patience que le dépôt d'un fichier choisi.
  for (let essai = 0; (res.status === 429 || res.status === 503) && essai < ESSAIS_APRES_REFUS; essai++) {
    const secondes = Math.min(30, Math.max(1, Number(res.headers.get('Retry-After')) || 5));
    await new Promise((r) => setTimeout(r, secondes * 1000));
    res = await appel();
  }
  if (!res.ok) throw new ErreurDepotDocument(res.status);
  const id = ((await res.json()) as { upload_id?: string }).upload_id;
  if (!id) throw new Error('depot_document_sans_id');
  return id;
}

/**
 * Dépose l'original d'un document de la bibliothèque, sans qu'il transite par
 * le navigateur. Renvoie un File vide qui ne sert que de repère : il ne doit
 * jamais être lu ni envoyé. Lève une erreur si l'original n'est plus là.
 */
export async function deposerDocument(docId: string, nom: string): Promise<File> {
  const id = await creerDepotDocument(docId);
  const f = new File([], nom);
  depots.set(f, id);
  sourcesDocument.set(f, docId);
  return f;
}

function envoyer(file: File, onProgress: (pct: number) => void, signal: AbortSignal) {
  return new Promise<{ status: number; body: { upload_id?: string }; retryAfter: number }>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `${API_BASE}/api/upload?nom=${encodeURIComponent(file.name)}`);
    xhr.setRequestHeader('X-API-Key', API_KEY);
    for (const [k, v] of Object.entries(authHeader())) xhr.setRequestHeader(k, v);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(Math.min(99, Math.floor((e.loaded / e.total) * 100)));
    };
    xhr.onload = () => {
      let body = {};
      try { body = JSON.parse(xhr.responseText); } catch { /* corps vide */ }
      resolve({ status: xhr.status, body, retryAfter: Number(xhr.getResponseHeader('Retry-After')) || 0 });
    };
    xhr.onerror = () => reject(new Error('network'));
    xhr.onabort = () => reject(new DOMException('aborted', 'AbortError'));
    signal.addEventListener('abort', () => xhr.abort());
    xhr.send(file);
  });
}

/**
 * Dépose le fichier ; renvoie son identifiant, ou null si le dépôt a échoué.
 *
 * Un refus de débit (429) n'est pas un échec du dépôt : retomber sur l'envoi
 * direct ferait partir le fichier trois fois (analyse, aperçu, traduction)
 * au moment où le serveur demande de ralentir. On attend le délai annoncé
 * (`onAttente` le signale à l'écran) puis on redépose.
 */
export async function deposer(
  file: File, onProgress: (pct: number) => void, signal: AbortSignal,
  onAttente?: (secondes: number) => void,
): Promise<string | null> {
  const deja = depots.get(file);
  if (deja) return deja;
  let res = await envoyer(file, onProgress, signal);
  if (res.status === 401 && await refreshAccessToken()) res = await envoyer(file, onProgress, signal);
  for (let essai = 0; res.status === 429 && essai < ESSAIS_APRES_REFUS; essai++) {
    const secondes = Math.min(60, Math.max(1, res.retryAfter || 5));
    onAttente?.(secondes);
    await attendre(secondes, signal);
    onProgress(0);
    res = await envoyer(file, onProgress, signal);
  }
  const id = res.status === 200 ? res.body.upload_id : undefined;
  if (!id) return null;
  depots.set(file, id);
  onProgress(100);
  return id;
}

/**
 * POST d'un formulaire qui porte le fichier : par son identifiant s'il est
 * déposé, sinon le fichier lui-même. Un dépôt expiré (410) est oublié et la
 * requête repart avec le fichier.
 */
export async function postAvecFichier(
  url: string, file: Blob, nom: string, champs: (form: FormData) => void, init: RequestInit,
): Promise<Response> {
  const appel = (id: string | undefined) => {
    const form = new FormData();
    if (id) form.append('upload_id', id);
    else form.append('file', file, nom);
    champs(form);
    return fetch(url, { ...init, method: 'POST', body: form });
  };
  const id = depots.get(file);
  const res = await appel(id);
  if (id && res.status === 410) {
    // Source = document de la bibliothèque : le File est vide, on ne le renvoie
    // jamais ; le dépôt est refait depuis l'original conservé par le serveur.
    const docId = sourcesDocument.get(file);
    if (docId) {
      const neuf = await creerDepotDocument(docId);
      depots.set(file, neuf);
      return appel(neuf);
    }
    depots.delete(file);
    return appel(undefined);
  }
  return res;
}

/** Relance un appel refusé faute de place (503 `service_sature`, 429) après le
 *  délai annoncé par `Retry-After` (borné à 30 s), au plus `essais` fois : le
 *  serveur demande d'attendre, pas d'abandonner. */
export async function reessayerSiSature(
  appel: () => Promise<Response>, signal?: AbortSignal, essais = 3,
): Promise<Response> {
  let res = await appel();
  for (let i = 0; (res.status === 503 || res.status === 429) && i < essais; i++) {
    const secondes = Math.min(30, Math.max(1, Number(res.headers.get('Retry-After')) || 5));
    if (signal) await attendre(secondes, signal);
    else await new Promise((r) => setTimeout(r, secondes * 1000));
    res = await appel();
  }
  return res;
}
