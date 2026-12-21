import { lazy, Suspense } from 'react';
import { useTranslation } from 'react-i18next';
import { motion } from 'motion/react';
import { Loader2, AlertTriangle } from 'lucide-react';
import type { Ajustement } from './ViewerToolbar';
import { usePdfPreview } from '../../hooks/usePdfPreview';
import type { PagesIllisiblesVue } from '../../hooks/usePagesIllisibles';

const PdfViewer = lazy(() => import('./PdfViewer'));

interface DocumentPreviewProps {
  sourceFile?: File | null;
  translatedBlob?: Blob | null;
  /** Format du document (pdf, docx, pptx, txt). */
  ext: string;
  /** Extension du blob traduit. Si absente, utilise `ext`.
   *   Utile pour le streaming PPTX : le partial est déjà un PDF. */
  translatedExt?: string;
  currentPage: number;
  zoom: number;
  /** Ajustement du zoom (voir PdfViewer) et rideau de comparaison. */
  ajustement?: Ajustement;
  onZoomAjuste?: (zoom: number) => void;
  rideau?: boolean;
  isTrialMode: boolean;
  pagesVoilees?: number[];
  onPagesLoaded?: (numPages: number) => void;
  /** La page courante est-elle déjà traduite (streaming page par page) ? */
  translatedPageReady?: boolean;
  /** Statut de la page courante côté traduction (pour le placeholder). */
  translatedPageStatus?: string;
  sourceLabel?: string;
  targetLabel?: string;
  /** true = chargement en cours (ne PAS afficher la démo). */
  previewLoading?: boolean;
  /** Fichier disparu du serveur (cf. PdfViewer). */
  fileMissing?: 'translation' | 'all' | null;
  /** Format des cadres tant qu'aucun PDF n'est chargé. */
  formatHint?: 'landscape' | 'portrait';
  /** Manque de crédits (402) : pages à régler pour ce document. Affiché dans le
   *  panneau traduit, à la place du message de progression. */
  creditsNeeded?: number | null;
  /** Ouvre le paiement à la page pour `n` pages. */
  onBuyPages?: (pages: number) => void;
  /** Pages déjà couvertes par le solde, si on peut ne traduire qu'elles. */
  pagesCovered?: number | null;
  /** Motif du refus à afficher au-dessus de l'achat (pages offertes refusées
   *  par l'anti-abus). `null` = manque de crédits ordinaire. */
  creditsReason?: string | null;
  /** Relance en ne traduisant que les pages couvertes. */
  onTranslateCovered?: () => void;
  /** Pages du manque dues aux images demandées. */
  imagesNeeded?: number | null;
  /** Relance du document sans ses images. */
  onTranslateWithoutImages?: () => void;
  /** Essai : quitter l'aperçu pour les tarifs. */
  onUnlock?: () => void;
  /** Pages d'aperçu non payées du document, et leur règlement. */
  pagesLibres?: number;
  onBuyLibres?: () => void | Promise<unknown>;
  /** Pages illisibles du scan : carte de décision sur la page traduite. */
  scanPages?: PagesIllisiblesVue;
}

/**
 * Aperçu unifié pour tous les formats. Les formats non-PDF (DOCX, PPTX, TXT)
 * sont convertis en PDF côté serveur (LibreOffice) pour un rendu EXACT, puis
 * affichés avec le même viewer pdf.js que les PDF natifs.
 */
export default function DocumentPreview({
  sourceFile,
  translatedBlob,
  ext,
  translatedExt,
  currentPage,
  zoom,
  ajustement,
  onZoomAjuste,
  rideau,
  isTrialMode,
  pagesVoilees,
  onPagesLoaded,
  translatedPageReady = true,
  translatedPageStatus,
  sourceLabel,
  targetLabel,
  previewLoading,
  fileMissing,
  formatHint,
  creditsNeeded,
  onBuyPages,
  pagesCovered,
  creditsReason,
  onTranslateCovered,
  imagesNeeded,
  onTranslateWithoutImages,
  onUnlock,
  pagesLibres,
  onBuyLibres,
  scanPages,
}: DocumentPreviewProps) {
  const { t } = useTranslation();
  const { sourcePdf, translatedPdf, loading, error } = usePdfPreview(sourceFile, translatedBlob, ext, translatedExt);

  // Original encore en conversion : l'attente plein cadre seulement s'il n'y a
  // rien de traduit à montrer ; sinon le lecteur affiche déjà la traduction.
  if (loading && !translatedPdf) {
    return (
      <div
        style={{
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          gap: '14px',
          minHeight: '300px',
          width: '100%',
          color: 'var(--color-text-secondary)',
        }}
      >
        <motion.span
          animate={{ rotate: 360 }}
          transition={{ duration: 1, repeat: Infinity, ease: 'linear' }}
          style={{ display: 'inline-flex' }}
        >
          <Loader2 size={28} strokeWidth={2.2} />
        </motion.span>
        <span style={{ fontSize: '13px' }}>{t('preview.loading')}</span>
      </div>
    );
  }

  if (error) {
    return (
      <div
        role="alert"
        style={{
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          gap: '8px',
          minHeight: '300px',
          width: '100%',
          padding: '24px',
          textAlign: 'center',
          color: '#dc2626',
        }}
      >
        <AlertTriangle size={26} strokeWidth={2} />
        <span style={{ fontSize: '13px' }}>{t('preview.error')}</span>
        <span style={{ fontSize: '12px', color: 'var(--color-text-secondary)' }}>
          {t('preview.error_hint')}
        </span>
      </div>
    );
  }

  // Visionneuse (et pdf.js) chargée à la 1re ouverture d'un aperçu seulement.
  const attente = (
    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'center', minHeight: '300px', width: '100%', color: 'var(--color-text-secondary)' }}>
      <Loader2 size={28} strokeWidth={2.2} className="animate-spin" aria-label={t('preview.loading')} />
    </div>
  );

  return (
    <Suspense fallback={attente}>
    <PdfViewer
      sourceFile={sourcePdf}
      translatedBlob={translatedPdf}
      currentPage={currentPage}
      zoom={zoom}
      ajustement={ajustement}
      onZoomAjuste={onZoomAjuste}
      rideau={rideau}
      isTrialMode={isTrialMode}
      pagesVoilees={pagesVoilees}
      onPagesLoaded={onPagesLoaded}
      translatedPageReady={translatedPageReady}
      translatedPageStatus={translatedPageStatus}
      sourceLabel={sourceLabel}
      previewLoading={previewLoading}
      sourceLoading={loading}
      fileMissing={fileMissing}
      formatHint={formatHint}
      targetLabel={targetLabel}
      creditsNeeded={creditsNeeded}
      onBuyPages={onBuyPages}
      pagesCovered={pagesCovered}
      creditsReason={creditsReason}
      onTranslateCovered={onTranslateCovered}
      imagesNeeded={imagesNeeded}
      onTranslateWithoutImages={onTranslateWithoutImages}
      onUnlock={onUnlock}
      pagesLibres={pagesLibres}
      onBuyLibres={onBuyLibres}
      scanPages={scanPages}
    />
    </Suspense>
  );
}
