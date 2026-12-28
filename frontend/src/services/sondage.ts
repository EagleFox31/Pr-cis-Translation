/**
 * Rythme des relectures de suivi (lot 5, M7 — docs/etude-tenue-en-charge.md).
 *
 * Un onglet qui relit le serveur à rythme fixe, même caché et même quand le
 * serveur demande d'attendre, fait 50 requêtes par seconde pour 200
 * bibliothèques ouvertes. Ici :
 * - réponse normale : la base, plus ou moins 20 % de hasard, pour que les
 *   onglets ne tombent pas tous en même temps ;
 * - refus ou échec : un hasard entre la base et min(60 s, base × 2^échecs)
 *   (« full jitter »), jamais moins que le `Retry-After` du serveur ;
 * - onglet caché : aucune relecture. Au retour, une relecture part tout de
 *   suite, sauf si le serveur a demandé d'attendre plus longtemps.
 *
 * Fonctions pures : `scripts/test-sondage.mts` les vérifie. Le crochet qui
 * les applique est dans `hooks/useSondage.ts`.
 */
/** Attente la plus longue entre deux relectures, `Retry-After` compris. */
export const ATTENTE_MAX_MS = 60_000;

/** Issue d'une relecture : normale, refusée faute de place (429/503), ou échouée. */
export type IssueSondage =
  | { etat: 'ok' }
  | { etat: 'sature'; retryAfter: number | null }
  | { etat: 'echec'; retryAfter?: number | null };

/** Un refus « revenez plus tard » : limite de débit (429) ou serveur plein (503). */
export const estSature = (status: number) => status === 429 || status === 503;

/** `Retry-After` en secondes (le serveur n'envoie que cette forme), ou null. */
export function lireRetryAfter(valeur: string | null | undefined): number | null {
  if (!valeur) return null;
  const n = Number(valeur);
  return Number.isFinite(n) && n > 0 ? n : null;
}

/** Issue d'une réponse HTTP, pour un sondage. */
export function issueDe(status: number, ok: boolean, retryAfter: number | null): IssueSondage {
  if (ok) return { etat: 'ok' };
  if (estSature(status)) return { etat: 'sature', retryAfter };
  return { etat: 'echec', retryAfter };
}

/** Délai avant la prochaine relecture, en millisecondes. */
export function prochainDelai(
  baseMs: number, echecs: number, retryAfterS: number | null = null,
  hasard: () => number = Math.random,
): number {
  if (echecs <= 0) return Math.round(baseMs * (0.8 + 0.4 * hasard()));
  const plafond = Math.min(ATTENTE_MAX_MS, baseMs * 2 ** echecs);
  const tire = baseMs + (plafond - baseMs) * hasard();
  const plancher = retryAfterS ? Math.min(ATTENTE_MAX_MS, retryAfterS * 1000) : 0;
  return Math.round(Math.max(tire, plancher));
}
