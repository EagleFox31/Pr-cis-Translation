/**
 * État « une action est en cours sur ce document », partagé par TOUS les
 * boutons qui agissent sur lui : carte de la bibliothèque, ligne, menu, barre
 * de l'aperçu, fenêtres. Même document = même état partout.
 *
 * Le magasin vit au niveau du module (et non dans un composant) : le tiroir
 * « Mes documents » et l'aperçu sont deux arbres différents, ils ne partagent
 * aucun parent qui pourrait porter l'état.
 *
 * `lancerAction` pose l'état SYNCHRONEMENT, avant le premier `await` : un
 * second clic, même dans la même milliseconde, trouve l'action déjà prise et
 * ne lance rien. C'est ce qui neutralise le double clic.
 */
import { useCallback, useSyncExternalStore } from 'react';

export type TypeAction =
  | 'telechargement'
  | 'original'
  | 'reprise'
  | 'retraduction'
  | 'arret'
  | 'suppression';

const actions = new Map<string, TypeAction>();
const abonnes = new Set<() => void>();

function notifier() {
  abonnes.forEach((cb) => cb());
}

function abonner(cb: () => void) {
  abonnes.add(cb);
  return () => { abonnes.delete(cb); };
}

/**
 * Exécute `fn` en réservant le document. Une action déjà en cours sur ce
 * document : rien n'est lancé et le résultat est `undefined`. L'état est
 * retiré à la fin, succès ou échec (l'erreur de `fn` est propagée).
 */
export async function lancerAction<T>(
  id: string, type: TypeAction, fn: () => Promise<T>,
): Promise<T | undefined> {
  if (actions.has(id)) return undefined;
  actions.set(id, type);
  notifier();
  try {
    return await fn();
  } finally {
    actions.delete(id);
    notifier();
  }
}

export function useActionDocument(id: string | null | undefined) {
  const action = useSyncExternalStore(
    abonner,
    () => (id ? actions.get(id) ?? null : null),
    () => null,
  );
  // Sans identifiant (fichier local, rien à réserver) : l'action s'exécute telle quelle.
  const lancer = useCallback(
    <T,>(type: TypeAction, fn: () => Promise<T>): Promise<T | undefined> =>
      (id ? lancerAction(id, type, fn) : fn()),
    [id],
  );
  return { action, lancer };
}
