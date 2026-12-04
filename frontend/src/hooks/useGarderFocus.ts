/**
 * Garde le focus clavier à l'intérieur d'une fenêtre modale.
 *
 * À l'ouverture : mémorise l'élément qui avait le focus, puis place le focus
 * dans la fenêtre (premier élément focalisable, ou celui que désigne
 * `focusInitial`). Tab et Maj+Tab bouclent dans la fenêtre. Échap appelle
 * `onClose` sans laisser la touche atteindre ce qui est derrière. À la fermeture : le focus revient à l'élément mémorisé.
 *
 * L'effet ne tourne qu'une fois par ouverture : `onClose` est lu par une
 * référence, une fonction recréée à chaque rendu ne relance donc rien.
 */
import { useEffect, useRef } from 'react';
import type { RefObject } from 'react';

const FOCALISABLES = [
  'a[href]', 'button', 'input', 'select', 'textarea', '[tabindex]',
].map((s) => `${s}:not([disabled]):not([tabindex="-1"])`).join(',');

export function useGarderFocus(
  boite: RefObject<HTMLElement | null>,
  onClose?: () => void,
  /** Sélecteur de l'élément qui reçoit le focus à l'ouverture (défaut : le premier focalisable). */
  focusInitial?: string,
) {
  const fermer = useRef(onClose);
  fermer.current = onClose;
  // Mémorisé une seule fois : en développement, React rejoue l'effet et le
  // second passage verrait déjà le focus dans la fenêtre.
  const origine = useRef<HTMLElement | null>(null);

  useEffect(() => {
    const racine = boite.current;
    if (!racine) return;
    if (!origine.current && document.activeElement instanceof HTMLElement
        && !racine.contains(document.activeElement)) {
      origine.current = document.activeElement;
    }
    const precedent = origine.current;
    const focalisables = () => Array.from(racine.querySelectorAll<HTMLElement>(FOCALISABLES))
      .filter((el) => el.getClientRects().length > 0);

    const initial = (focusInitial ? racine.querySelector<HTMLElement>(focusInitial) : null)
      ?? focalisables()[0] ?? racine;
    if (initial === racine && !racine.hasAttribute('tabindex')) racine.tabIndex = -1;
    initial.focus();

    const touche = (e: KeyboardEvent) => {
      // Capté en premier et arrêté : Échap ferme la fenêtre, pas le lecteur derrière.
      if (e.key === 'Escape') { e.stopPropagation(); fermer.current?.(); return; }
      if (e.key !== 'Tab') return;
      const liste = focalisables();
      if (liste.length === 0) { e.preventDefault(); return; }
      const premier = liste[0];
      const dernier = liste[liste.length - 1];
      const actif = document.activeElement;
      if (!actif || !racine.contains(actif)) {
        e.preventDefault();
        (e.shiftKey ? dernier : premier).focus();
      } else if (e.shiftKey && actif === premier) {
        e.preventDefault();
        dernier.focus();
      } else if (!e.shiftKey && actif === dernier) {
        e.preventDefault();
        premier.focus();
      }
    };
    document.addEventListener('keydown', touche, true);
    return () => {
      document.removeEventListener('keydown', touche, true);
      if (precedent?.isConnected) precedent.focus();
    };
    // Une fois par ouverture : la fenêtre est montée à l'ouverture, démontée à la fermeture.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
}
