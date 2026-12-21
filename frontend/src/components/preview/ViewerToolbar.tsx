import { useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowLeft, ZoomIn, ZoomOut, ChevronLeft, ChevronRight,
  Download, Loader2, CheckCircle2,
  Maximize2, Minimize2, Flag, FileDown, Languages, Pause, X,
  RectangleVertical, MoveHorizontal, SquareSplitHorizontal, CopyPlus,
} from 'lucide-react';

import type { StopMode } from '../../hooks/useStreamingTranslation';
import { useActionDocument } from '../../hooks/useActionDocument';

import { baseCode } from '../../lib/languages';
import ProgressBar from '../ui/ProgressBar';
import { showToast } from '../ui/Toast';
import { openSupport } from '../support/supportBus';

// Le badge de langue passait par une table `LANG_LABELS` codée à la main —
// dix entrées, à tenir à jour à chaque langue ajoutée, et un doublon de ce que
// `baseCode` fait déjà (et que `DocumentCard` utilise). « en-US » -> « EN ».

/** Mode d'ajustement du zoom : `null` = zoom manuel. */
export type Ajustement = 'page' | 'largeur' | null;

interface ViewerToolbarProps {
  zoom: number;
  /** Ajustement actif (le zoom est alors recalculé par la visionneuse). */
  ajustement?: Ajustement;
  onAjustementChange?: (mode: Ajustement) => void;
  /** Rideau de comparaison actif ? */
  rideau?: boolean;
  /** La traduction de la page est-elle prête (sinon rien à comparer) ? */
  rideauDispo?: boolean;
  onRideauChange?: (actif: boolean) => void;
  currentPage: number;
  numPages: number;
  sourceFilename?: string;
  translatedFilename?: string;
  targetLang?: string;
  /** Progression du streaming : pages traduites / total. */
  isTranslating?: boolean;
  doneCount?: number;
  /** Mode agrandi (focus) actif ? */
  focus?: boolean;
  onZoomChange: (zoom: number) => void;
  onPageChange: (page: number) => void;
  onBack: () => void;
  onDownload: () => void;
  /** Récupérer le fichier d'origine tel qu'il a été déposé. */
  onDownloadOriginal?: () => void;
  /** « Traduire à nouveau » ce document (langue au choix). */
  onRetranslate?: () => void;
  onToggleFocus?: () => void;
  /** Pause / Annuler la traduction en cours. Absent : pas de job à arrêter. */
  onStop?: (mode: StopMode) => Promise<void>;
  /** Traduction pas encore acceptée par le serveur : « Démarrage… » à la
   *  place de Pause / Annuler, qui n'auraient encore rien à arrêter. */
  demarrage?: boolean;
  /** Admin regardant le document d'un client : en garder une copie à son nom. */
  onCopy?: () => void;
  copyBusy?: boolean;
  /** Document de la traduction affichée : son état d'action est partagé avec la bibliothèque. */
  actionDocId?: string | null;
  /** Document dont on télécharge l'original (peut différer : traduction lancée depuis un autre). */
  actionOriginalId?: string | null;
}

export default function ViewerToolbar({
  zoom,
  ajustement = null,
  onAjustementChange,
  rideau = false,
  rideauDispo = true,
  onRideauChange,
  currentPage,
  numPages,
  sourceFilename,
  translatedFilename,
  targetLang,
  isTranslating = false,
  doneCount = 0,
  focus = false,
  onZoomChange,
  onPageChange,
  onBack,
  onDownload,
  onDownloadOriginal,
  onRetranslate,
  onToggleFocus,
  onStop,
  demarrage = false,
  onCopy,
  copyBusy = false,
  actionDocId = null,
  actionOriginalId = null,
}: ViewerToolbarProps) {
  const { t } = useTranslation();
  // Même état que les cartes du document : un téléchargement lancé d'un côté
  // se voit de l'autre, un second clic est ignoré.
  const { action: actionTrad, lancer } = useActionDocument(actionDocId);
  const { action: actionOrig } = useActionDocument(actionOriginalId);
  // Traduction et original peuvent être le même document : la roue ne tourne
  // que sur le bouton de l'action lancée ; l'autre est seulement grisé (son
  // clic serait ignoré tant que l'action en cours n'est pas finie).
  const tradBloquee = actionTrad !== null && actionTrad !== 'arret';
  const origBloque = actionOrig !== null && actionOrig !== 'arret';
  const tradOccupee = tradBloquee && actionTrad !== 'original';
  const origOccupe = actionOrig === 'original';
  // Arrêt demandé : le serveur finit d'abord la page en cours, ce qui peut
  // prendre quelques secondes. On le dit, et on bloque un second clic.
  const [arret, setArret] = useState<StopMode | null>(null);
  useEffect(() => { if (!isTranslating) setArret(null); }, [isTranslating]);
  const demanderArret = (mode: StopMode) => {
    if (!onStop || arret) return;
    setArret(mode);
    lancer('arret', async () => { await onStop(mode); return true; })
      .then((ok) => { if (!ok) setArret(null); })
      .catch(() => setArret(null));
  };

  // Annuler est définitif : un premier clic ne fait que demander confirmation.
  // Pause n'en a pas besoin, elle se reprend.
  const [confirmerArret, setConfirmerArret] = useState(false);
  const idConfirmation = useId();
  const ancreArret = useRef<HTMLSpanElement>(null);
  const boutonAnnuler = useRef<HTMLButtonElement>(null);
  const boutonContinuer = useRef<HTMLButtonElement>(null);
  useEffect(() => { if (!isTranslating || arret) setConfirmerArret(false); }, [isTranslating, arret]);
  useEffect(() => {
    if (!confirmerArret) return;
    boutonContinuer.current?.focus();
    const clic = (e: MouseEvent) => {
      if (!ancreArret.current?.contains(e.target as Node)) setConfirmerArret(false);
    };
    // Échap = Continuer ; capté ici pour ne pas sortir de l'aperçu en même temps.
    const echap = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      e.stopPropagation();
      setConfirmerArret(false);
      boutonAnnuler.current?.focus();
    };
    document.addEventListener('mousedown', clic);
    document.addEventListener('keydown', echap, true);
    return () => {
      document.removeEventListener('mousedown', clic);
      document.removeEventListener('keydown', echap, true);
    };
  }, [confirmerArret]);

  const pct = numPages > 0 ? Math.round((doneCount / numPages) * 100) : 0;
  const isComplete = !isTranslating && doneCount > 0 && doneCount >= numPages;
  const canDownload = !isTranslating;

  return (
    <div className="docbar">
      <button
        onClick={onBack}
        className="tb-btn ghost"
        aria-label={t('viewer.back', 'Retour')}
        title={t('viewer.back', 'Retour')}
        style={{ display: 'flex', alignItems: 'center', gap: '6px' }}
      >
        <ArrowLeft size={15} strokeWidth={2.2} />
        <span className="docbar-libelle">{t('viewer.back', 'Retour')}</span>
      </button>

      {/* Zoom */}
      <div style={{
        display: 'flex', alignItems: 'center', gap: '2px',
        borderLeft: '1px solid var(--color-border-secondary)',
        paddingLeft: '10px', marginLeft: '4px',
      }}>
        <button
          onClick={() => onZoomChange(Math.max(0.5, +(zoom - 0.25).toFixed(2)))}
          className="tb-btn ghost"
          disabled={zoom <= 0.5}
          aria-label={t('viewer.zoom_out', 'Dézoomer')}
          title={t('viewer.zoom_out', 'Dézoomer')}
          style={{ display: 'flex', alignItems: 'center', padding: '6px' }}
        >
          <ZoomOut size={15} strokeWidth={2.2} />
        </button>
        <span style={{
          fontSize: '12px', fontWeight: 600, minWidth: '42px',
          textAlign: 'center', color: 'var(--color-text-secondary)',
          fontVariantNumeric: 'tabular-nums',
        }}>
          {Math.round(zoom * 100)}%
        </span>
        <button
          onClick={() => onZoomChange(Math.min(3, +(zoom + 0.25).toFixed(2)))}
          className="tb-btn ghost"
          disabled={zoom >= 3}
          aria-label={t('viewer.zoom_in', 'Zoomer')}
          title={t('viewer.zoom_in', 'Zoomer')}
          style={{ display: 'flex', alignItems: 'center', padding: '6px' }}
        >
          <ZoomIn size={15} strokeWidth={2.2} />
        </button>
        {/* Ajustement : un clic active le mode (le zoom suit la fenêtre), un
            second clic le quitte et rend la main au zoom manuel. */}
        {onAjustementChange && (['page', 'largeur'] as const).map((mode) => {
          const libelle = mode === 'page' ? t('viewer.fit_page', 'Pleine page') : t('viewer.fit_width', 'Largeur');
          return (
            <button
              key={mode}
              onClick={() => onAjustementChange(ajustement === mode ? null : mode)}
              className="tb-btn ghost"
              aria-pressed={ajustement === mode}
              aria-label={libelle}
              title={libelle}
              style={{ display: 'flex', alignItems: 'center', padding: '6px' }}
            >
              {mode === 'page'
                ? <RectangleVertical size={15} strokeWidth={2.2} />
                : <MoveHorizontal size={15} strokeWidth={2.2} />}
            </button>
          );
        })}
        {/* Rideau : la traduction par-dessus l'original, découpée par une poignée. */}
        {onRideauChange && (
          <button
            onClick={() => onRideauChange(!rideau)}
            className="tb-btn ghost"
            aria-pressed={rideau}
            disabled={!rideau && !rideauDispo}
            aria-label={t('viewer.compare', 'Comparer')}
            title={!rideau && !rideauDispo
              ? t('viewer.compare_wait', 'Disponible quand la traduction de la page est prête')
              : t('viewer.compare', 'Comparer')}
            style={{
              display: 'flex', alignItems: 'center', gap: '6px', padding: '0 8px', marginLeft: '2px',
              opacity: !rideau && !rideauDispo ? 0.45 : 1,
              cursor: !rideau && !rideauDispo ? 'not-allowed' : 'pointer',
            }}
          >
            <SquareSplitHorizontal size={15} strokeWidth={2.2} />
            <span className="docbar-libelle">{t('viewer.compare', 'Comparer')}</span>
          </button>
        )}
      </div>

      {/* Fil du document : nom d'origine et langue d'arrivée */}
      {(sourceFilename || translatedFilename) ? (
        <div className="docbar-fil" style={{
          display: 'flex', alignItems: 'center', gap: '7px',
          borderLeft: '1px solid var(--color-border-secondary)', paddingLeft: '12px', marginLeft: '6px',
          flex: 1, overflow: 'hidden', minWidth: 0,
        }}>
          {/* Nom d'origine seul : le nom traduit n'apprend rien et se faisait couper. */}
          <span style={{
            fontSize: '12px', fontWeight: 600, color: 'var(--color-text-primary)',
            overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', minWidth: 0, maxWidth: '280px',
          }} title={translatedFilename ? `${sourceFilename || ''} → ${translatedFilename}` : sourceFilename}>
            {sourceFilename || translatedFilename}
          </span>
          {targetLang && (
            <span style={{
              fontSize: '10px', fontWeight: 700, letterSpacing: '0.03em',
              background: 'var(--blue-light, #eff6ff)', color: 'var(--blue)',
              padding: '2px 7px', borderRadius: '999px', flexShrink: 0,
            }}>
              {baseCode(targetLang).toUpperCase()}
            </span>
          )}
        </div>
      ) : (
        <div className="spacer" />
      )}

      {/* Progression du streaming (pages traduites / total). Visible pendant
          TOUTE la traduction : avant le premier aperçu (`numPages` encore à 0),
          il dit l'étape plutôt que de disparaître. */}
      {(isTranslating || (isComplete && numPages > 0)) && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: '9px',
          borderLeft: '1px solid var(--color-border-secondary)',
          paddingLeft: '12px', marginLeft: '2px', flexShrink: 0,
        }}>
          {isTranslating ? (
            <Loader2 size={14} strokeWidth={2.5} className="ui-spin"
              style={{ color: 'var(--blue)' }} />
          ) : (
            <CheckCircle2 size={14} strokeWidth={2.2} style={{ color: '#16a34a' }} />
          )}
          <div style={{ display: 'flex', flexDirection: 'column', gap: '3px', minWidth: '96px' }}>
            <span style={{
              fontSize: '11px', fontWeight: 600,
              color: isTranslating ? 'var(--blue)' : '#16a34a',
              fontVariantNumeric: 'tabular-nums',
            }}>
              {arret
                ? t('viewer.stopping', 'Arrêt après la page en cours…')
                : isTranslating && demarrage
                ? t('viewer.starting', 'Démarrage…')
                : isTranslating && numPages === 0
                ? t('preview.loading', "Préparation de l'aperçu…")
                : isTranslating
                ? t('viewer.pages_done', '{{done}}/{{total}} pages', { done: doneCount, total: numPages })
                : t('viewer.translation_done', 'Traduction terminée')}
            </span>
            <ProgressBar
              value={isComplete ? 100 : pct}
              tone={isTranslating ? 'blue' : 'green'}
              height={3}
            />
          </div>
          {isTranslating && onStop && !demarrage && (
            <>
              <button
                onClick={() => demanderArret('pause')}
                disabled={!!arret}
                className="tb-btn ghost"
                aria-label={t('viewer.pause', 'Mettre en pause')}
                title={t('viewer.pause', 'Mettre en pause')}
                style={{ display: 'flex', alignItems: 'center', padding: '6px' }}
              >
                <Pause size={15} strokeWidth={2.2} />
              </button>
              <span ref={ancreArret} className="stop-ancre"
                onBlur={(e) => {
                  // Le focus part ailleurs (Tab) : la question se retire d'elle-même.
                  if (confirmerArret && !e.currentTarget.contains(e.relatedTarget as Node | null)) {
                    setConfirmerArret(false);
                  }
                }}>
                <button
                  ref={boutonAnnuler}
                  onClick={() => setConfirmerArret((v) => !v)}
                  disabled={!!arret}
                  className="tb-btn ghost"
                  aria-label={t('viewer.cancel', 'Annuler la traduction')}
                  aria-haspopup="dialog"
                  aria-expanded={confirmerArret}
                  title={t('viewer.cancel', 'Annuler la traduction')}
                  style={{ display: 'flex', alignItems: 'center', padding: '6px' }}
                >
                  <X size={15} strokeWidth={2.2} />
                </button>
                {confirmerArret && (
                  <div role="alertdialog" aria-labelledby={idConfirmation} className="stop-confirm">
                    <p id={idConfirmation}>{t('library.stop_confirm_question')}</p>
                    <div className="stop-confirm-actions">
                      <button type="button" className="tb-btn danger"
                        onClick={() => { setConfirmerArret(false); demanderArret('cancel'); }}>
                        {t('library.stop_confirm')}
                      </button>
                      <button type="button" ref={boutonContinuer} className="tb-btn"
                        onClick={() => { setConfirmerArret(false); boutonAnnuler.current?.focus(); }}>
                        {t('library.stop_continue')}
                      </button>
                    </div>
                  </div>
                )}
              </span>
            </>
          )}
        </div>
      )}

      {/* Pagination */}
      <PageNav className="pg-ctrl docbar-pages" currentPage={currentPage}
        numPages={numPages} onPageChange={onPageChange} />

      {/* Mode agrandi (focus) — exploite tout l'écran, barre du haut allégée */}
      {onToggleFocus && (
        <button
          onClick={onToggleFocus}
          className="tb-btn ghost docbar-agrandir"
          aria-label={focus ? t('viewer.exit_enlarge', 'Réduire') : t('viewer.enlarge', 'Agrandir')}
          title={focus ? t('viewer.exit_enlarge', 'Réduire') : t('viewer.enlarge', 'Agrandir')}
          style={{ display: 'flex', alignItems: 'center', padding: '6px' }}
        >
          {focus ? <Minimize2 size={15} strokeWidth={2.2} /> : <Maximize2 size={15} strokeWidth={2.2} />}
        </button>
      )}

      {/* Signaler un problème sur CE document — référencé automatiquement par
          son nom (le nom traduit s'il existe, sinon le nom source). */}
      <button
        onClick={() => openSupport({
          category: 'problem',
          document: { name: translatedFilename || sourceFilename },
        })}
        className="tb-btn ghost"
        aria-label={t('support.report', 'Signaler un problème')}
        title={t('support.report', 'Signaler un problème')}
        style={{ display: 'flex', alignItems: 'center', padding: '6px' }}
      >
        <Flag size={15} strokeWidth={2.2} />
      </button>

      {onCopy && (
        <button
          onClick={onCopy}
          disabled={copyBusy}
          className="tb-btn ghost"
          aria-label={t('admin_docs.create_copy', 'Créer ma copie')}
          title={t('admin_docs.create_copy', 'Créer ma copie')}
        >
          {copyBusy ? <Loader2 size={15} strokeWidth={2.2} className="ui-spin" /> : <CopyPlus size={15} strokeWidth={2.2} />}
          <span className="docbar-libelle">{t('admin_docs.create_copy', 'Créer ma copie')}</span>
        </button>
      )}

      {onRetranslate && (
        <button
          onClick={onRetranslate}
          className="tb-btn ghost"
          aria-label={t('library.retranslate')}
          title={t('library.retranslate')}
          style={{ display: 'flex', alignItems: 'center', gap: '6px', padding: '6px' }}
        >
          <Languages size={15} strokeWidth={2.2} aria-hidden="true" />
          <span className="docbar-texte" aria-hidden="true">{t('library.retranslate')}</span>
        </button>
      )}

      {/* Original — toujours disponible : c'est le fichier de l'utilisateur,
          ni l'essai ni une traduction en cours ne le retiennent. */}
      {onDownloadOriginal && (
        <button
          onClick={onDownloadOriginal}
          className="tb-btn ghost"
          disabled={origBloque}
          aria-busy={origOccupe || undefined}
          aria-label={t('viewer.download_original', 'Télécharger l’original')}
          title={origOccupe ? t('common.preparing') : t('viewer.download_original', 'Télécharger l’original')}
          style={{ display: 'flex', alignItems: 'center', gap: '6px', padding: '6px' }}
        >
          {origOccupe
            ? <Loader2 size={15} strokeWidth={2.2} className="ui-spin" aria-hidden="true" />
            : <FileDown size={15} strokeWidth={2.2} />}
          {origOccupe && <span className="docbar-libelle" aria-hidden="true">{t('common.preparing')}</span>}
          <span className="sr-only" aria-live="polite">{origOccupe ? t('common.preparing_status') : ''}</span>
        </button>
      )}

      {/* Téléchargement — indisponible tant que la traduction n'est pas finie.
          Même action pour tous les forfaits : le téléchargement partagé
          demande au serveur ce qui est payé et explique le reste. */}
      <button
        onClick={onDownload}
        className="tb-btn ghost"
        disabled={!canDownload || tradBloquee}
        aria-busy={tradOccupee || undefined}
        aria-label={t('viewer.download', 'Télécharger la traduction')}
        title={
          tradOccupee
            ? t('common.preparing')
            : canDownload
              ? t('viewer.download', 'Télécharger la traduction')
              : t('viewer.download_wait', 'Disponible à la fin de la traduction')
        }
        style={{
          display: 'flex', alignItems: 'center', gap: '6px',
          opacity: canDownload ? 1 : 0.45,
          cursor: canDownload ? 'pointer' : 'not-allowed',
        }}
      >
        {tradOccupee
          ? <Loader2 size={15} strokeWidth={2.2} className="ui-spin" aria-hidden="true" />
          : <Download size={15} strokeWidth={2.2} />}
        <span className="docbar-texte" aria-hidden="true">
          {tradOccupee ? t('common.preparing') : t('viewer.download', 'Télécharger la traduction')}
        </span>
        <span className="sr-only" aria-live="polite">{tradOccupee ? t('common.preparing_status') : ''}</span>
      </button>
    </div>
  );
}

/** Pagination ‹ n / N › de la barre du haut. Sur téléphone, masquée : la bande
 *  de miniatures sous le document en tient lieu (voir index.css). */
function PageNav({ className, currentPage, numPages, onPageChange }: {
  className: string;
  currentPage: number;
  numPages: number;
  onPageChange: (page: number) => void;
}) {
  const { t } = useTranslation();
  // Saisie directe : un clic sur « n / N » ouvre un champ numérique.
  // Entrée valide (hors bornes ou illisible : ignoré), Échap ou perte de focus annule.
  const [saisie, setSaisie] = useState<string | null>(null);
  const champ = useRef<HTMLInputElement>(null);
  const edition = saisie !== null;
  useEffect(() => {
    if (edition) champ.current?.select();
  }, [edition]);
  const valider = () => {
    const n = Number(saisie);
    if (saisie && Number.isInteger(n) && numPages > 0) {
      const page = Math.min(Math.max(n, 1), numPages);
      onPageChange(page);
      // Une page hors du document mène à la plus proche, et on le dit.
      if (page !== n) showToast('info', t('viewer.page_clamped', { count: numPages, page }));
    }
    setSaisie(null);
  };
  return (
    <div className={className}>
      <button
        className="pg-arrow"
        onClick={() => onPageChange(Math.max(1, currentPage - 1))}
        disabled={currentPage <= 1}
        aria-label={t('viewer.prev_page', 'Page précédente')}
        title={t('viewer.prev_page', 'Page précédente')}
      >
        <ChevronLeft size={14} strokeWidth={2.4} />
      </button>
      {saisie === null ? (
        <button
          type="button"
          className="pg-num pg-num-champ"
          style={{ fontVariantNumeric: 'tabular-nums', height: '26px' }}
          onClick={() => setSaisie(String(currentPage))}
          aria-label={`${t('viewer.go_to_page', 'Aller à la page')} (${currentPage} / ${numPages})`}
          title={t('viewer.go_to_page', 'Aller à la page')}
        >
          {currentPage} / {numPages}
        </button>
      ) : (
        <input
          ref={champ}
          type="number"
          inputMode="numeric"
          min={1}
          max={numPages}
          value={saisie}
          className="pg-num pg-num-champ"
          // Même encombrement que « n / N » : largeur calée sur ses chiffres.
          style={{
            fontVariantNumeric: 'tabular-nums', height: '26px', boxSizing: 'border-box',
            width: `${String(currentPage).length + String(numPages).length + 3}ch`,
            minWidth: '36px',
          }}
          aria-label={t('viewer.go_to_page', 'Aller à la page')}
          onChange={(e) => setSaisie(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') { e.preventDefault(); valider(); }
            else if (e.key === 'Escape') { e.preventDefault(); setSaisie(null); }
          }}
          onBlur={() => setSaisie(null)}
        />
      )}
      <button
        className="pg-arrow"
        onClick={() => onPageChange(Math.min(numPages, currentPage + 1))}
        disabled={currentPage >= numPages}
        aria-label={t('viewer.next_page', 'Page suivante')}
        title={t('viewer.next_page', 'Page suivante')}
      >
        <ChevronRight size={14} strokeWidth={2.4} />
      </button>
    </div>
  );
}
