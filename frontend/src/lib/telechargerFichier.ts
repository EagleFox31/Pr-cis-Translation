/**
 * Remet un fichier en main propre : lien temporaire vers le blob, clic, nettoyage.
 * Point d'entrée UNIQUE — plus de copie du même code dans chaque bouton.
 */
export function telechargerFichier(blob: Blob, nom: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = nom;
  document.body.appendChild(a);
  a.click();
  URL.revokeObjectURL(url);
  document.body.removeChild(a);
}
