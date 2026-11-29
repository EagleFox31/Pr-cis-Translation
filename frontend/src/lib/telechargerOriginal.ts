/**
 * « Télécharger l'original » : le fichier tel que l'utilisateur l'a déposé.
 * Point d'entrée UNIQUE de la barre de l'aperçu et du menu de la carte : même
 * réservation du document (anti double clic, état partagé) et même message
 * en cas d'échec, jamais un clic sans effet ni raison.
 */
import i18n from '../i18n';
import { lancerAction } from '../hooks/useActionDocument';
import { consommerSignalStockage } from '../hooks/useDocumentLibrary';
import { showToast } from '../components/ui/Toast';
import { telechargerFichier } from './telechargerFichier';

export interface FichierOriginal { blob: Blob; nom: string }

/**
 * `obtenir` rend le fichier, ou `undefined` s'il est introuvable. `id` réserve
 * le document ; sans lui (fichier local), l'action s'exécute sans réservation.
 * Renvoie `true` si le fichier a été remis.
 */
export async function telechargerOriginal(
  id: string | null | undefined,
  obtenir: () => Promise<FichierOriginal | undefined>,
): Promise<boolean> {
  const executer = async (): Promise<boolean> => {
    consommerSignalStockage();
    try {
      const fichier = await obtenir();
      if (fichier) {
        telechargerFichier(fichier.blob, fichier.nom);
        return true;
      }
    } catch { /* même message que l'absence du fichier */ }
    if (!consommerSignalStockage()) showToast('error', i18n.t('viewer.download_original_error'));
    return false;
  };
  const ok = id ? await lancerAction(id, 'original', executer) : await executer();
  return ok === true;
}
