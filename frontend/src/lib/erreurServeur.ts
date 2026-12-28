import i18n from '../i18n';

/**
 * Message d'erreur à afficher pour une réponse refusée par le serveur.
 *
 * Les refus de charge arrivent avec un code stable dans `detail`
 * (`trop_de_requetes` pour une limite de débit, `service_sature` quand le
 * serveur est plein) : on les traduit au lieu d'afficher le code brut. Tout
 * autre `detail` est rendu tel quel, sinon le message de repli.
 */
export function messageServeur(data: unknown, repli: string): string {
  const detail = (data as { detail?: unknown } | null)?.detail;
  if (detail === 'trop_de_requetes') return i18n.t('server_errors.rate_limited');
  if (detail === 'service_sature') return i18n.t('server_errors.service_busy');
  return (detail as string) || repli;
}
