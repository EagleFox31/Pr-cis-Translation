import { useState, useEffect, useRef } from 'react';
import { authHeader } from '../services/api';
import { depotDe, postAvecFichier, reessayerSiSature } from '../services/depot';
import i18n from '../i18n';
import { messageServeur } from '../lib/erreurServeur';
import { ApercuPages, SourcePages, type FicheOriginal } from '../lib/apercuPages';
import { lireSuivi } from '../lib/lireSuivi';

// Pas de valeur de repli : une clé écrite ici part dans le dépôt, et le repli
// rendait l'oubli de `VITE_API_KEY` invisible — tout marchait avec la clé
// publique. Sans .env, le backend répond 401 : le défaut se voit tout de suite.
const API_KEY = import.meta.env.VITE_API_KEY || '';
const API_BASE = import.meta.env.VITE_API_BASE || '';

async function convertToPdf(data: Blob, ext: string, signal: AbortSignal): Promise<Blob> {
  // Déjà un PDF → rien à convertir.
  if (ext === 'pdf') return data;

  // Le backend déduit le format depuis l'extension du nom de fichier. Un
  // original déjà déposé n'est pas renvoyé : son identifiant suffit.
  // `authHeader()` obligatoire : le backend exige désormais une session pour
  // convertir (la clé d'API est publique, elle ne protège rien à elle seule).
  // `signal` : un fichier remplacé abandonne sa conversion et ses relances,
  // qui sinon occupaient le budget de lecture du serveur pour un aperçu jeté.
  const res = await reessayerSiSature(() => postAvecFichier(`${API_BASE}/api/preview/pdf`, data, `preview.${ext}`, () => {}, {
    headers: { 'X-API-Key': API_KEY, ...authHeader() },
    signal,
  }), signal);
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(messageServeur(err, 'Conversion PDF pour l\u2019aperçu échouée'));
  }
  return res.blob();
}

const enTetes = (): Record<string, string> => ({ 'X-API-Key': API_KEY, ...authHeader() });

/** Présentation déjà déposée : son original se lit page par page, par son
 *  identifiant de dépôt. Le serveur dit lui-même si elle est assez longue. */
function sourceDuDepot(source: Blob, ext: string): { urlFiche: string; urlPage: (n: number) => string } | null {
  const id = ext === 'pptx' ? depotDe(source) : undefined;
  if (!id) return null;
  const q = `?upload_id=${encodeURIComponent(id)}`;
  return { urlFiche: `/api/preview/pages${q}`, urlPage: (n) => `/api/preview/pages/${n}${q}` };
}

interface PdfPreviewState {
  sourcePdf: Blob | null;
  translatedPdf: Blob | null;
  loading: boolean;
  error: string | null;
}

/**
 * Convertit (si besoin) l'original et la traduction en PDF pour un aperçu exact
 * via pdf.js. Les PDF passent sans conversion.
 *
 * DEUX effets séparés : la source et la traduction sont indépendants.
 *
 *  • La SOURCE ne change pas quand on tourne les pages d'un aperçu
 *    bibliothèque — elle est convertie UNE FOIS et cachée via un ref.
 *    `loading` ne bloque les deux panneaux que pendant cette première
 *    conversion ; ensuite, le panneau source reste visible en permanence.
 *
 *  • La TRADUCTION change à chaque page. Quand elle est en cours de
 *    conversion, `translatedPdf` est null et PdfViewer affiche son
 *    placeholder avec spinner — le panneau source ne bouge pas.
 *
 * @param translatedExt Extension du blob traduit. Si absente, utilise `ext`.
 *   Utile pour le streaming PPTX : le blob traduit (partial) est déjà un PDF
 *   converti par le backend, seul l'original a besoin de conversion.
 */
export function usePdfPreview(
  source: Blob | null | undefined,
  translated: Blob | null | undefined,
  ext: string,
  translatedExt?: string,
): PdfPreviewState {
  const tgtExt = translatedExt ?? ext;

  // ── Source ──────────────────────────────────────────────────────────────
  const [sourcePdf, setSourcePdf] = useState<Blob | null>(null);
  const [sourceLoading, setSourceLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Cache : on ne reconvertit que si le blob SOURCE a changé (identité).
  // Un ref plutôt qu'un state : changer le cache ne doit pas relancer
  // l'effet — c'est l'effet qui le remplit, pas l'inverse.
  const sourceCacheRef = useRef<{ blob: Blob; pdf: Blob } | null>(null);

  useEffect(() => {
    let active = true;

    if (!source) {
      setSourcePdf(null);
      setSourceLoading(false);
      sourceCacheRef.current = null;
      return;
    }

    // Longue présentation : l'original arrive page par page, la première
    // en quelques secondes au lieu d'attendre la conversion entière.
    const parPages = source instanceof SourcePages ? source : sourceDuDepot(source, ext);
    if (parPages) {
      sourceCacheRef.current = null;
      setSourceLoading(true);
      setError(null);
      let apercu: ApercuPages | null = null;
      let minuterie: ReturnType<typeof setTimeout> | undefined;
      let echecs = 0;
      // Document remplacé ou écran quitté : la conversion et ses relances
      // s'arrêtent (même règle que le chemin non découpé ci-dessous).
      const ctrl = new AbortController();
      const montrer = (pdf: Blob) => { setSourcePdf(pdf); setSourceLoading(false); };
      const signaler = (err: unknown) => {
        if (!active) return;
        setSourcePdf(null);
        setSourceLoading(false);
        setError(err instanceof Error ? err.message : 'Erreur de conversion source');
      };
      // Le PDF entier : document non découpé, conversion en échec ou fiche
      // illisible avant la première page.
      const entier = () => {
        const repli = source instanceof SourcePages ? source.repli() : convertToPdf(source, ext, ctrl.signal);
        return repli.then((pdf) => {
          if (!active) return;
          if (!pdf) throw new Error('Original introuvable');
          montrer(pdf);
        });
      };
      const sonder = async (): Promise<void> => {
        // 429 : le délai `Retry-After` est respecté avant de relire la fiche ;
        // sinon le repli `entier()` lançait la conversion complète au moment
        // où le serveur demandait de ralentir.
        const res = await lireSuivi(API_BASE + parPages.urlFiche, enTetes, ctrl.signal, { cache: 'no-store' });
        if (!res.ok) throw new Error(`Fiche : ${res.status}`);
        const fiche: FicheOriginal = await res.json();
        if (!active) return;
        echecs = 0;
        if (fiche.entier || fiche.echec) return entier();
        apercu = apercu ? apercu.avec(fiche) : new ApercuPages(
          'original', fiche, (n) => API_BASE + parPages.urlPage(n), enTetes,
        );
        montrer(apercu);
        if (fiche.pretes.length < fiche.total) minuterie = setTimeout(relancer, 2000);
      };
      // Fiche illisible : avant la première page, le PDF entier ; ensuite,
      // nouvel essai (les pages déjà affichées restent). Les essais s'espacent
      // (2, 4, 8… 30 s) sans s'arrêter : abandonner laissait les pages
      // restantes blanches, sans message, tant que l'écran restait ouvert.
      const relancer = () => {
        sonder().catch((err) => {
          if (!active || ctrl.signal.aborted) return;
          if (!apercu) { entier().catch(signaler); return; }
          minuterie = setTimeout(relancer, Math.min(30_000, 2000 * 2 ** Math.min(echecs++, 4)));
        });
      };
      relancer();
      return () => {
        active = false;
        ctrl.abort();
        clearTimeout(minuterie);
        (apercu as ApercuPages | null)?.detruire();
      };
    }

    // PDF natif : aucun appel réseau.
    if (ext === 'pdf') {
      setSourcePdf(source);
      setSourceLoading(false);
      return;
    }

    // Même blob qu'au dernier appel → résultat en cache.
    if (sourceCacheRef.current && sourceCacheRef.current.blob === source) {
      setSourcePdf(sourceCacheRef.current.pdf);
      setSourceLoading(false);
      return;
    }

    // Conversion nécessaire : bloque les deux panneaux (première ouverture).
    setSourceLoading(true);
    setError(null);

    const ctrl = new AbortController();
    convertToPdf(source, ext, ctrl.signal)
      .then((pdf) => {
        if (!active) return;
        sourceCacheRef.current = { blob: source, pdf };
        setSourcePdf(pdf);
        setSourceLoading(false);
      })
      .catch((err) => {
        if (!active) return;
        setSourcePdf(null);
        setSourceLoading(false);
        setError(err instanceof Error ? err.message : 'Erreur de conversion source');
      });

    return () => { active = false; ctrl.abort(); };
  }, [source, ext]);

  // ── Traduction ─────────────────────────────────────────────────────────
  const [translatedPdf, setTranslatedPdf] = useState<Blob | null>(null);

  useEffect(() => {
    let active = true;

    if (!translated) {
      setTranslatedPdf(null);
      return;
    }

    // PDF natif ou aperçu servi page par page : pas de conversion.
    if (tgtExt === 'pdf' || translated instanceof ApercuPages) {
      setTranslatedPdf(translated);
      return;
    }

    // Conversion : on ne bloque PAS les deux panneaux (`loading` reste à
    // false si la source est déjà prête). PdfViewer montre son placeholder
    // « page en cours de rendu » le temps que la conversion finisse.
    setTranslatedPdf(null);     // panneau traduit → placeholder spinner
    setError(null);

    const ctrl = new AbortController();
    convertToPdf(translated, tgtExt, ctrl.signal)
      .then((pdf) => {
        if (!active) return;
        setTranslatedPdf(pdf);
      })
      .catch((err) => {
        if (!active) return;
        setTranslatedPdf(null);
        setError(err instanceof Error ? err.message : 'Erreur de conversion traduction');
      });

    return () => { active = false; ctrl.abort(); };
  }, [translated, tgtExt]);

  // `loading` ne vaut true que quand la SOURCE n'est pas prête : c'est le
  // seul cas où les deux panneaux sont masqués (spinner plein écran).
  // Quand la source est prête et la traduction en cours, PdfViewer affiche
  // le panneau source + un placeholder dans le panneau traduit.
  return { sourcePdf, translatedPdf, loading: sourceLoading, error };
}
