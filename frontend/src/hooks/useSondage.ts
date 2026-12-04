/** Applique le rythme de `services/sondage.ts` à une relecture de suivi. */
import { useEffect, useRef, useState } from 'react';
import { ATTENTE_MAX_MS, prochainDelai, type IssueSondage } from '../services/sondage';

const ongletVisible = () => typeof document === 'undefined' || document.visibilityState !== 'hidden';

/** L'onglet est-il affiché ? Suit `visibilitychange`. */
export function useOngletVisible(): boolean {
  const [visible, setVisible] = useState(ongletVisible);
  useEffect(() => {
    const suivre = () => setVisible(ongletVisible());
    document.addEventListener('visibilitychange', suivre);
    return () => document.removeEventListener('visibilitychange', suivre);
  }, []);
  return visible;
}

/**
 * Relit tant que `actif`, au rythme de `services/sondage.ts`. `tour` fait une relecture et
 * dit comment elle s'est passée. La première relecture attend la base : la
 * lecture initiale est faite par l'appelant. Rend `sature` : vrai depuis un
 * refus 429/503, faux dès la première réponse normale.
 */
export function useSondage(
  actif: boolean, baseMs: number, tour: () => Promise<IssueSondage>,
): { sature: boolean } {
  const visible = useOngletVisible();
  const [sature, setSature] = useState(false);
  const tourRef = useRef(tour);
  useEffect(() => { tourRef.current = tour; }, [tour]);
  // Gardés d'un armement à l'autre : cacher puis réafficher l'onglet ne doit
  // ni oublier la croissance du délai, ni passer outre un `Retry-After`.
  const echecs = useRef(0);
  const pasAvant = useRef(0);        // fin du `Retry-After` en cours (0 = aucun)
  const masque = useRef(false);
  const enVol = useRef<Promise<IssueSondage> | null>(null);

  useEffect(() => {
    if (!actif) {
      echecs.current = 0; pasAvant.current = 0; masque.current = false;
      setSature(false);
      return;
    }
    if (!visible) { masque.current = true; return; }
    let vivant = true;
    let minuteur: number | undefined;
    const armer = (delai: number) => { minuteur = window.setTimeout(lancer, delai); };
    const conclure = (issue: IssueSondage) => {
      if (issue.etat === 'ok') echecs.current = 0;
      else echecs.current += 1;
      // Le bandeau ne tombe qu'à une réponse normale : un raté réseau entre
      // deux refus ne dit pas que le service va mieux.
      if (issue.etat === 'ok') setSature(false);
      else if (issue.etat === 'sature') setSature(true);
      const retry = issue.etat === 'ok' ? null : issue.retryAfter ?? null;
      pasAvant.current = retry ? Date.now() + Math.min(ATTENTE_MAX_MS, retry * 1000) : 0;
      armer(prochainDelai(baseMs, echecs.current, retry));
    };
    const lancer = async () => {
      const lecture = tourRef.current().catch((): IssueSondage => ({ etat: 'echec' }));
      enVol.current = lecture;
      const issue = await lecture;
      if (enVol.current === lecture) enVol.current = null;
      if (vivant) conclure(issue);
    };
    if (masque.current) {
      // Retour sur l'onglet : relire tout de suite, sauf si le serveur a
      // demandé d'attendre et que ce délai court encore. Une lecture encore en
      // vol (partie avant que l'onglet soit caché) n'est pas doublée : on
      // attend son issue.
      masque.current = false;
      const enCours = enVol.current;
      if (enCours) enCours.then((issue) => { if (vivant) conclure(issue); });
      else armer(Math.max(0, pasAvant.current - Date.now()));
    } else {
      armer(prochainDelai(baseMs, echecs.current));
    }
    return () => { vivant = false; window.clearTimeout(minuteur); };
  }, [actif, visible, baseMs]);

  return { sature };
}
