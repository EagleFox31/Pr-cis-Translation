/**
 * Vérifie le rythme des relectures de suivi (src/services/sondage.ts, lot 5 M7).
 *
 * Exécution :  cd frontend && node --experimental-strip-types scripts/test-sondage.mts
 */
import assert from 'node:assert/strict';
import {
  ATTENTE_MAX_MS, estSature, issueDe, lireRetryAfter, prochainDelai,
} from '../src/services/sondage.ts';

let n = 0;
const cas = (nom: string, f: () => void) => { f(); n += 1; console.log(`ok  ${nom}`); };
const fixe = (v: number) => () => v;

cas('réponse normale : base ± 20 %', () => {
  assert.equal(prochainDelai(4000, 0, null, fixe(0)), 3200);
  assert.equal(prochainDelai(4000, 0, null, fixe(0.5)), 4000);
  assert.equal(prochainDelai(4000, 0, null, fixe(0.999999)), 4800);
});

cas('réponse normale : Retry-After ignoré (compteur à zéro)', () => {
  assert.equal(prochainDelai(4000, 0, 30, fixe(0.5)), 4000);
});

cas('échecs : hasard entre la base et base × 2^échecs', () => {
  assert.equal(prochainDelai(4000, 1, null, fixe(0)), 4000);
  assert.equal(prochainDelai(4000, 1, null, fixe(1)), 8000);
  assert.equal(prochainDelai(4000, 3, null, fixe(1)), 32000);
});

cas('échecs : plafond à 60 s', () => {
  assert.equal(prochainDelai(4000, 10, null, fixe(1)), ATTENTE_MAX_MS);
  assert.equal(prochainDelai(3000, 50, null, fixe(1)), ATTENTE_MAX_MS);
});

cas('Retry-After : plancher du délai', () => {
  assert.equal(prochainDelai(4000, 1, 20, fixe(0)), 20000);
  assert.equal(prochainDelai(4000, 1, 2, fixe(1)), 8000);   // le tirage est déjà plus long
});

cas('Retry-After : borné à 60 s', () => {
  assert.equal(prochainDelai(4000, 1, 3600, fixe(0)), ATTENTE_MAX_MS);
});

cas('lireRetryAfter : secondes seulement', () => {
  assert.equal(lireRetryAfter('12'), 12);
  assert.equal(lireRetryAfter(null), null);
  assert.equal(lireRetryAfter(''), null);
  assert.equal(lireRetryAfter('0'), null);
  assert.equal(lireRetryAfter('-3'), null);
  assert.equal(lireRetryAfter('Wed, 21 Oct 2026 07:28:00 GMT'), null);
});

cas('issueDe : 429 et 503 saturés, le reste en échec', () => {
  assert.deepEqual(issueDe(200, true, null), { etat: 'ok' });
  assert.deepEqual(issueDe(429, false, 7), { etat: 'sature', retryAfter: 7 });
  assert.deepEqual(issueDe(503, false, null), { etat: 'sature', retryAfter: null });
  assert.deepEqual(issueDe(500, false, null), { etat: 'echec', retryAfter: null });
  assert.equal(estSature(404), false);
});

cas('dispersion : 1000 tirages normaux restent dans [3200, 4800]', () => {
  for (let i = 0; i < 1000; i++) {
    const d = prochainDelai(4000, 0);
    assert.ok(d >= 3200 && d <= 4800, String(d));
  }
});

console.log(`\n${n}/${n}`);
