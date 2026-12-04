/**
 * Transforme une erreur en phrase lisible pour l'utilisateur.
 * Les messages techniques (« Failed to fetch », « HTTP 500 », codes internes)
 * ne sont jamais montrés : ils restent dans les journaux.
 */
import i18n from '../i18n';

const RESEAU = /failed to fetch|networkerror|load failed|network request failed/i;
const TECHNIQUE = /^(HTTP\b|\d{3}\b)|\b(status|statut)\s*\d{3}\b|^[a-z0-9]+(?:[_-][a-z0-9]+)+(?:\s+\d{3})?$|^(TypeError|SyntaxError|AbortError)\b|Unexpected token|undefined|null/i;

/** Le message de l'erreur s'il est destiné à un humain, sinon `undefined`. */
export function detailLisible(err: unknown): string | undefined {
  if (!(err instanceof Error) || !err.message) return undefined;
  const m = err.message.trim();
  if (RESEAU.test(m) || TECHNIQUE.test(m)) return undefined;
  return m;
}

/** Une phrase simple : le message lisible, sinon une explication générique. */
export function messageErreur(err: unknown, repli?: string): string {
  const lisible = detailLisible(err);
  if (lisible) return lisible;
  if (err instanceof TypeError || (err instanceof Error && RESEAU.test(err.message))) {
    return i18n.t('common.error_network');
  }
  return repli ?? i18n.t('common.error_server');
}
