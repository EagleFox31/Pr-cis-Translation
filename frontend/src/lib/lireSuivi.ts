import { refreshAccessToken } from '../services/api';

/** Refus de débit (429) tolérés sur une lecture de suivi avant de rendre la réponse. */
const ESSAIS_SUIVI = 5;

/**
 * GET de suivi (`/partial`, `/result`, fiches et pages d'aperçu) qui patiente
 * quand le serveur demande de ralentir : le délai `Retry-After` écoulé, la même
 * lecture repart. Sans ça, un 429 sur le dernier partiel laissait l'aperçu en
 * retard d'une page, un 429 sur `/result` faisait passer une traduction
 * réussie pour un échec, et un 429 sur la fiche de l'original déclenchait la
 * conversion entière au moment où le serveur demandait de ralentir.
 */
export async function lireSuivi(
  url: string,
  enTetes: () => Record<string, string>,
  signal?: AbortSignal,
  init: RequestInit = {},
): Promise<Response> {
  const lire = () => fetch(url, { ...init, headers: enTetes(), signal });
  let res = await lire();
  // Session expirée pendant un long aperçu : le jeton est renouvelé et
  // `enTetes()` le relit, au lieu de figer les pages sur un 401.
  if (res.status === 401 && await refreshAccessToken()) res = await lire();
  // 503 avec `Retry-After` : service saturé (budget des lectures), même attente.
  const patienter = (r: Response) =>
    r.status === 429 || (r.status === 503 && r.headers.has('Retry-After'));
  for (let essai = 0; patienter(res) && essai < ESSAIS_SUIVI; essai++) {
    const secondes = Math.min(30, Math.max(1, Number(res.headers.get('Retry-After')) || 2));
    // L'attente cède à l'abandon du suivi (nouvelle traduction, retour) : sans
    // ça, la lecture d'un job quitté repartait jusqu'à 2 min 30 plus tard.
    await new Promise<void>((ok, ko) => {
      const abandon = () => { clearTimeout(minuteur); ko(new DOMException('abandon', 'AbortError')); };
      const minuteur = setTimeout(() => { signal?.removeEventListener('abort', abandon); ok(); }, secondes * 1000);
      if (signal?.aborted) abandon();
      else signal?.addEventListener('abort', abandon, { once: true });
    });
    res = await lire();
  }
  return res;
}
