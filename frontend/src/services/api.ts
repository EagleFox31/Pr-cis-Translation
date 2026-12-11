/**
 * Client HTTP pour l'API backend — gestion automatique du JWT + refresh.
 */
import i18n from '../i18n';
import { lireRetryAfter } from './sondage';

// Vide = même origine, le proxy Vite redirige /api vers le backend
const API_BASE = import.meta.env.VITE_API_BASE || '';

/**
 * La langue de l'INTERFACE, annoncée à chaque appel.
 *
 * Le backend s'en sert pour écrire ses e-mails : un code de connexion doit
 * arriver dans la langue où l'utilisateur vient de cliquer, et non dans celle
 * de son système d'exploitation. Quelqu'un dont Windows est en anglais mais qui
 * a mis Précis en français attend un e-mail en français.
 *
 * Repli sur `fr` si i18n n'est pas encore initialisé — c'est la langue par
 * défaut de l'interface, donc le repli ne ment jamais.
 */
function uiLanguage(): string {
  return i18n?.language || 'fr';
}

let _accessToken: string | null = null;
let _refreshToken: string | null = null;
let _onTokensRefreshed: ((access: string, refresh: string) => void) | null = null;
let _onForceLogout: (() => void) | null = null;

export function setTokens(access: string | null, refresh: string | null) {
  _accessToken = access;
  _refreshToken = refresh;
}

export function onTokensRefreshed(fn: (access: string, refresh: string) => void) {
  _onTokensRefreshed = fn;
}

export function onForceLogout(fn: () => void) {
  _onForceLogout = fn;
}

/**
 * En-tête d'authentification pour les appels qui NE passent PAS par `request()`
 * — upload multipart, téléchargement de blob, EventSource.
 *
 * À utiliser plutôt que de relire `localStorage` : après un refresh, le token
 * en mémoire est le bon et celui du storage peut être en retard d'un tour.
 * Renvoie `{}` pour un visiteur, ce qui laisse l'appel anonyme.
 */
export function authHeader(): Record<string, string> {
  return _accessToken ? { Authorization: `Bearer ${_accessToken}` } : {};
}

/** Y a-t-il une session ? (sans exposer le token lui-même) */
export function hasSession(): boolean {
  return _accessToken !== null;
}

/**
 * Le token d'accès brut — UNIQUEMENT pour EventSource, qui ne sait pas porter
 * de header. Le backend l'accepte alors en query (`?token=`) et ne journalise
 * jamais la query. Pour tout appel `fetch`, passer par `authHeader()`.
 */
export function accessToken(): string | null {
  return _accessToken;
}

/**
 * `fetch` authentifié pour les réponses NON-JSON (blob, flux). Rejoue l'appel
 * une fois après refresh sur 401, comme `request()` — sans quoi un token expiré
 * ferait échouer un téléchargement alors que la session est valide.
 */
export async function authFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const url = path.startsWith('http') ? path : `${API_BASE}${path}`;
  const send = () => fetch(url, {
    ...init,
    headers: {
      'Accept-Language': uiLanguage(),
      ...(init.headers as Record<string, string> | undefined),
      ...authHeader(),
    },
  });
  // Les échecs vont au Journal, comme ceux de `request()` : un aperçu admin
  // tombé en erreur réseau ne laissait aucune trace.
  const method = init.method || 'GET';
  const signaler = async (message: string, context: Record<string, unknown>, stack?: string) => {
    const { reportClientError } = await import('../lib/errorReporting');
    reportClientError(message, { component: 'api', stack, context: { path, method, ...context } });
  };
  let res: Response;
  try {
    res = await send();
    if (res.status === 401 && _refreshToken) {
      const t = await refreshAccessToken();
      if (t) res = await send();
    }
  } catch (netErr) {
    // Abandon volontaire (page quittée, requête remplacée) : pas une panne.
    if ((netErr as Error)?.name !== 'AbortError') {
      signaler(`Réseau échoué : ${method} ${path}`, { kind: 'network' }, (netErr as Error)?.stack);
    }
    throw netErr;
  }
  if (res.status >= 500) signaler(`API ${res.status} : ${method} ${path}`, { status: res.status });
  return res;
}

/**
 * Un seul refresh à la fois. Le backend fait tourner le refresh token : deux
 * 401 simultanés lançaient deux refresh avec le même jeton, le second était
 * refusé et déconnectait une session pourtant valide (interface encore
 * « connectée », appels suivants anonymes → « Authentification requise »).
 */
let _refreshing: Promise<string | null> | null = null;

export function refreshAccessToken(): Promise<string | null> {
  if (!_refreshing) {
    _refreshing = doRefreshAccessToken().finally(() => { _refreshing = null; });
  }
  return _refreshing;
}

/**
 * Le serveur ne refuse un jeton qu'avec 401 (ou 403). Un 5xx, un 429 ou une
 * coupure réseau (serveur qui redémarre) déconnectait l'utilisateur : on
 * réessaie en espaçant les essais, environ une minute au total.
 */
export const ATTENTES_REPRISE_MS = [1000, 2000, 4000, 8000, 15000, 30000];
export const jetonRefuse = (status: number) => status === 401 || status === 403;
export const attendre = (ms: number) => new Promise<void>((fin) => setTimeout(fin, ms));

async function doRefreshAccessToken(): Promise<string | null> {
  for (let essai = 0; _refreshToken; essai++) {
    try {
      const res = await fetch(`${API_BASE}/api/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: _refreshToken }),
      });
      if (jetonRefuse(res.status)) {
        _onForceLogout?.();
        return null;
      }
      if (res.ok) {
        const data = await res.json();
        _accessToken = data.access_token;
        _refreshToken = data.refresh_token;
        _onTokensRefreshed?.(data.access_token, data.refresh_token);
        return data.access_token;
      }
    } catch { /* réseau coupé : on réessaie */ }
    if (essai >= ATTENTES_REPRISE_MS.length) return null;
    await attendre(ATTENTES_REPRISE_MS[essai]);
  }
  return null;
}

async function request(
  method: string,
  path: string,
  body?: unknown,
  extraHeaders?: Record<string, string>,
): Promise<{ ok: boolean; status: number; data: unknown; retryAfter: number | null }> {
  const url = path.startsWith('http') ? path : `${API_BASE}${path}`;
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    'Accept-Language': uiLanguage(),
    ...extraHeaders,
  };
  if (_accessToken) headers['Authorization'] = `Bearer ${_accessToken}`;

  // Report des échecs vers le journal central — mais JAMAIS pour la route de
  // report elle-même, sinon un backend en panne se rapporterait en boucle.
  const reportable = !path.startsWith('/api/logs');

  let res: Response;
  try {
    res = await fetch(url, { method, headers, body: body ? JSON.stringify(body) : undefined });
    if (res.status === 401 && _refreshToken) {
      const newToken = await refreshAccessToken();
      if (newToken) {
        headers['Authorization'] = `Bearer ${newToken}`;
        res = await fetch(url, { method, headers, body: body ? JSON.stringify(body) : undefined });
      }
    }
  } catch (netErr) {
    if (reportable) {
      const { reportClientError } = await import('../lib/errorReporting');
      reportClientError(`Réseau échoué : ${method} ${path}`, {
        component: 'api', stack: (netErr as Error)?.stack,
        context: { path, method, kind: 'network' },
      });
    }
    throw netErr;
  }

  // Un 5xx est une défaillance SERVEUR : elle a sa trace côté backend, mais on
  // la double côté client pour savoir qu'un utilisateur l'a vécue, et quand.
  if (reportable && res.status >= 500) {
    const { reportClientError } = await import('../lib/errorReporting');
    reportClientError(`API ${res.status} : ${method} ${path}`, {
      component: 'api', context: { status: res.status, path, method },
    });
  }

  let data: unknown = null;
  try { data = await res.json(); } catch { /* pas de JSON */ }

  // `Retry-After` (secondes) : lu par les relectures de suivi après un 429/503.
  return { ok: res.ok, status: res.status, data, retryAfter: lireRetryAfter(res.headers.get('Retry-After')) };
}

const api = {
  get: (path: string) => request('GET', path),
  post: (path: string, body?: unknown, headers?: Record<string, string>) =>
    request('POST', path, body, headers),
  put: (path: string, body?: unknown) => request('PUT', path, body),
  patch: (path: string, body?: unknown) => request('PATCH', path, body),
  // DELETE avec corps facultatif : certaines routes (purge du journal) ciblent
  // une LISTE d'éléments, pas une ressource unique dans l'URL.
  delete: (path: string, body?: unknown) => request('DELETE', path, body),
};

export default api;
