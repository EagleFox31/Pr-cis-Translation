import { lazy, Suspense, useState, useEffect, useCallback, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';
import { ArrowUp } from 'lucide-react';
import AppBar from '../components/navbar/AppBar';
import { prendreSource, type DemandeBibliotheque, type DemandeApercuAdmin } from '../components/library/BibliothequeHote';
import { createAdminCopy, downloadAdminDocument, fetchAdminPdf } from '../hooks/useAdminDocuments';
import { reportClientError } from '../lib/errorReporting';
import HeroSection from '../components/hero/HeroSection';
import LanguageMarquee from '../components/hero/LanguageMarquee';
import FeaturesGrid from '../components/features/FeaturesGrid';
import AudienceSection from '../components/audience/AudienceSection';
import StorySection from '../components/story/StorySection';
import type { QueueEta } from '../components/story/QueueBanner';
import type { Ajustement } from '../components/preview/ViewerToolbar';
import PricingSection from '../components/pricing/PricingSection';
import AboutSection from '../components/about/AboutSection';
import { showToast } from '../components/ui/Toast';
import PaymentModal from '../components/payment/LazyPaymentModal';
import { useTelechargementLibres } from '../components/library/TelechargementLibres';
import FenetreRetraduire from '../components/library/FenetreRetraduire';
import { lancerAction } from '../hooks/useActionDocument';
import { telechargerFichier } from '../lib/telechargerFichier';
import { telechargerOriginal } from '../lib/telechargerOriginal';
import { detailLisible } from '../lib/messageErreur';
import DocumentLibrary from '../components/library/DocumentLibrary';
import { useAuth } from '../contexts/AuthContext';
import { useDocumentLibrary, STATUTS_REPRENABLES, type DocMeta } from '../hooks/useDocumentLibrary';
import DocumentImagesPanel from '../components/preview/DocumentImagesPanel';
import ScanPagesNotice from '../components/preview/ScanPagesNotice';
import { usePagesIllisibles } from '../hooks/usePagesIllisibles';
import {
  useStreamingTranslation, stopTranslation, type PageStatus, type StopMode,
} from '../hooks/useStreamingTranslation';
import { isTrialFor } from '../lib/plans';
import { subscribeSection } from '../lib/sectionBus';
import { splashTermine, surFinSplash } from '../lib/splash';
import { openNouveautes } from '../components/nouveautes/nouveautesBus';
import { useNouveautes } from '../hooks/useNouveautes';
import { creerGesteMolette } from '../lib/molette';
import type { TranslateConfig } from '../components/upload/TranslationSection';
import { deposerDocument, documentSourceDe, ErreurDepotDocument } from '../services/depot';
import { texteAvis } from '../lib/avis';
import { SourcePages } from '../lib/apercuPages';
import { useOngletVisible } from '../hooks/useSondage';
import { ATTENTE_MAX_MS, prochainDelai } from '../services/sondage';

/** Relecture d'un aperçu rouvert pendant sa traduction (base, ± hasard). */
const SUIVI_MS = 3000;


export default function Home() {
  const { t, i18n } = useTranslation();
  const [isAnnual, setIsAnnual] = useState(false);

  // Le <head> prérendu est en français (contrat vérifié par la CI SEO). Une
  // fois l'application chargée, titre, description et `lang` suivent la
  // langue de l'interface, pour que l'onglet et le lecteur d'écran d'un
  // visiteur anglophone ne restent pas en français.
  useEffect(() => {
    document.documentElement.lang = i18n.language.slice(0, 2);
    document.title = t('seo.home_title');
    document.querySelector('meta[name="description"]')?.setAttribute('content', t('seo.home_description'));
  }, [i18n.language, t]);
  const [activeSection, setActiveSection] = useState('hero');
  const [showPreview, setShowPreview] = useState(false);
  // Lu à la fin d'une traduction : l'aperçu ouvert annonce déjà l'état.
  const apercuOuvert = useRef(false);
  apercuOuvert.current = showPreview;
  const [currentPage, setCurrentPage] = useState(1);
  const [numPages, setNumPages] = useState(1);
  const [zoom, setZoom] = useState(1.0);
  // Ajustement du zoom à l'écran (« pleine page » par défaut à l'ouverture ;
  // `null` = zoom manuel) et rideau de comparaison original / traduction.
  const [ajustement, setAjustement] = useState<Ajustement>('page');
  const [rideau, setRideau] = useState(false);
  // Un zoom choisi à la main quitte l'ajustement automatique.
  const changerZoom = useCallback((z: number) => {
    setAjustement(null);
    setZoom(z);
  }, []);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  // Le fichier SOURCE affiché est-il déjà un PDF ? Vrai pour un aperçu ouvert
  // depuis la bibliothèque (le serveur le convertit). Faux pour une traduction
  // en direct, où la source est le fichier local que l'utilisateur vient de
  // déposer, dans son format d'origine.
  const [sourceIsPdf, setSourceIsPdf] = useState(false);
  // Document de la bibliothèque dont l'original sert de source à la traduction
  // en cours (relance, nouvelle traduction) : le File envoyé est un repère vide.
  const [docSourceId, setDocSourceId] = useState<string | null>(null);
  const [translatedBlob, setTranslatedBlob] = useState<Blob | null>(null);
  // Le blob traduit affiché est-il DÉJÀ un PDF ?
  //
  // Il l'est chaque fois qu'il vient du serveur pour être REGARDÉ (/preview,
  // /partial : le backend y convertit lui-même). Il est au format d'origine
  // seulement quand c'est le RÉSULTAT téléchargeable de la traduction.
  //
  // Sans cette distinction, l'aperçu bibliothèque d'un PPTX renvoyait le PDF
  // reçu au serveur sous le nom `preview.pptx` : LibreOffice l'importait dans
  // Draw et le ré-exportait, à chaque changement de page. Un aller-retour de
  // plusieurs secondes pour ne rien changer — et un rendu abîmé au passage.
  const [translatedIsPdf, setTranslatedIsPdf] = useState(false);
  const [translatedFilename, setTranslatedFilename] = useState<string>('');
  const [showLibrary, setShowLibrary] = useState(false);
  const [targetLang, setTargetLang] = useState('en');
  // Nombre de pages à régler pour débloquer la traduction courante (402 crédits
  // insuffisants). `null` = pas de paiement en cours. La dernière config est
  // mémorisée pour REJOUER la traduction telle quelle une fois les pages payées.
  const [payPages, setPayPages] = useState<number | null>(null);
  const lastConfigRef = useRef<TranslateConfig | null>(null);
  // Aperçu ouvert depuis la bibliothèque : le panneau s'affiche tout de suite,
  // ce drapeau dit au viewer de montrer « rendu en cours » au lieu du sablon
  // « page en attente », qui ferait croire à une traduction inachevée.
  const [previewLoading, setPreviewLoading] = useState(false);
  // Mode AGRANDI (focus) : l'aperçu prend tout le cadre sous une navbar allégée.
  const [previewFocus, setPreviewFocus] = useState(false);
  // DEUX compteurs, et non un seul partagé. L'ouverture d'un aperçu et le
  // chargement d'une page sont deux courses distinctes : avec un compteur
  // unique, l'effet de page incrémentait le jeton juste après l'ouverture et
  // périmait le chargement du document SOURCE — le panneau gauche restait vide
  // et la comparaison côte à côte disparaissait.
  const openToken = useRef(0);    // une ouverture d'aperçu
  // Ouverture en attente de sa traduction affichée (mesure de lenteur).
  const ouvertureApercu = useRef<{ t: number; docId: string; format: string; admin: boolean } | null>(null);
  const pageToken = useRef(0);    // une demande de page
  // Pages déjà reçues (clé `docId:page`) et document dont on possède le rendu
  // COMPLET : c'est ce qui rend la navigation instantanée au retour sur une
  // page, et muette côté réseau quand le serveur a livré tout le document.
  const pageBlobCache = useRef(new Map<string, Blob>());
  const fullDocFor = useRef<string | null>(null);
  const apercuEnVol = useRef<string | null>(null);
  // Document rouvert pendant sa traduction : chaque tick redemande l'aperçu.
  // Les relances ne repassent pas l'écran en « chargement » (clignotement).
  const [previewPoll, setPreviewPoll] = useState(0);
  // Aperçu rouvert depuis la bibliothèque : la traduction (souvent en cache)
  // arrive avant l'original (converti en PDF côté serveur). On la retient tant
  // que l'original n'est pas là, pour ne jamais peindre la droite seule.
  const [sourceEnAttente, setSourceEnAttente] = useState(false);
  // Aperçu de bibliothèque : fichiers absents du serveur (404), pour dire quoi
  // faire au lieu d'un « en attente » qui n'aboutira jamais.
  const [traductionManquante, setTraductionManquante] = useState(false);
  const [sourceManquante, setSourceManquante] = useState(false);
  const enSuivi = useRef(false);
  // Échecs d'affilée PENDANT le suivi : un raté réseau ne doit pas figer
  // l'aperçu, mais un document disparu ne doit pas être redemandé sans fin.
  const echecsSuivi = useRef(0);
  // Refus « revenez plus tard » (429/503) d'affilée pendant le suivi : ils ne
  // coupent pas le suivi, ils l'espacent (lot 5, M7).
  const saturesSuivi = useRef(0);
  const [apercuSature, setApercuSature] = useState(false);
  // Fin du `Retry-After` en cours (0 = aucun) : le retour sur l'onglet le respecte.
  const pasAvantApercu = useRef(0);
  // Onglet caché : la relance due attend le retour sur l'onglet.
  const ongletVisible = useOngletVisible();
  const relanceAuRetour = useRef(false);
  /** Oublie le rythme du suivi : autre document, aperçu fermé, arrêt. */
  const oublierRythmeSuivi = useCallback(() => {
    saturesSuivi.current = 0;
    pasAvantApercu.current = 0;
    relanceAuRetour.current = false;
    setApercuSature(false);
  }, []);
  useEffect(() => {
    // Retour sur l'onglet pendant un suivi : relire tout de suite (le nouvel
    // armement remplace la relance en attente), sauf `Retry-After` en cours.
    if (!ongletVisible || !(relanceAuRetour.current || enSuivi.current || saturesSuivi.current > 0)) return;
    relanceAuRetour.current = false;
    const id = window.setTimeout(() => setPreviewPoll((n) => n + 1),
      Math.max(0, pasAvantApercu.current - Date.now()));
    return () => window.clearTimeout(id);
  }, [ongletVisible]);
  // Document de la BIBLIOTHÈQUE en cours d'aperçu (null = traduction en direct,
  // qui reçoit ses pages par le flux et n'a rien à redemander).
  const [libraryDocId, setLibraryDocId] = useState<string | null>(null);
  const [libraryCanReadClear, setLibraryCanReadClear] = useState(false);
  // Document de la bibliothèque EN COURS de traduction : l'état des pages vient
  // du serveur (`/preview`), car la réouverture n'a pas le flux de la
  // traduction. Sans lui, toutes les pages passaient pour traduites.
  const [suiviBiblio, setSuiviBiblio] = useState<{
    pretes: Record<number, true>; etats: Record<number, PageStatus>;
    /** En file d'attente : même bandeau que la traduction en direct. */
    file: { ahead: number; eta: QueueEta } | null;
  } | null>(null);
  // Admin regardant le document d'un AUTRE compte : tout passe par les routes
  // admin (lecture seule), rien n'est retraduit ni débité, et Retour ramène à
  // la console. `null` = aperçu ordinaire.
  const [adminDoc, setAdminDoc] = useState<DemandeApercuAdmin['apercuAdmin'] | null>(null);
  const [copieEnCours, setCopieEnCours] = useState(false);

  // ---- Traduction PROGRESSIVE (page par page) ----
  const { user, loading: authLoading, refreshUser } = useAuth();
  const stream = useStreamingTranslation(user?.plan === 'free');

  // ---- Document library ----
  const { documents, charge: bibliothequeChargee, erreur: bibliothequeErreur, ralenti: bibliothequeRalentie, refresh, saveDocument, getBlob, getPreviewBlob, getOriginalBlob, deleteDocument, deleteDocuments, clearAll, getDocumentImages, setImageOriginal, getIllegiblePages, setIllegiblePages } = useDocumentLibrary();

  // Les droits du document viennent du serveur ; une mise à jour de la
  // bibliothèque après paiement doit aussi débloquer l'aperçu déjà ouvert.
  const libraryRight = documents.find((doc) => doc.id === libraryDocId)?.paid ?? libraryCanReadClear;
  // Image remplacée ou page de scan rechoisie : le rendu change, les pages
  // en cache sont périmées. Juste après une traduction en direct, l'aperçu
  // montre encore le flux, qui ne changera plus : il passe au rendu serveur
  // du document enregistré.
  const versRendu = useRef({ biblio: libraryDocId, flux: stream.documentId, clair: stream.canReadClear });
  versRendu.current = { biblio: libraryDocId, flux: stream.documentId, clair: stream.canReadClear };
  const rafraichirRendu = useCallback(() => {
    pageBlobCache.current.clear();
    fullDocFor.current = null;
    const { biblio, flux, clair } = versRendu.current;
    if (!biblio && flux) {
      setLibraryCanReadClear(clair);
      setLibraryDocId(flux);
    }
    setPreviewPoll((n) => n + 1);
  }, []);
  const isTrialMode = isTrialFor(user)
    && !(libraryDocId ? libraryRight : stream.canReadClear);

  // Pages illisibles d'un scan : document de la bibliothèque, ou celui que la
  // traduction en direct vient d'enregistrer (la décision se prend sur la page).
  // Document d'un autre compte (admin) : ses réglages ne se touchent pas d'ici.
  const docIdPages = showPreview && !adminDoc ? (libraryDocId ?? stream.documentId) : null;
  const pagesIllisibles = usePagesIllisibles({
    docId: docIdPages,
    load: getIllegiblePages,
    choose: setIllegiblePages,
    onChanged: rafraichirRendu,
    // Suivi seulement pour un scan : un document à texte n'a jamais de page
    // illisible.
    traduction: suiviBiblio || stream.ocrPages > 0 ? {
      enCours: stream.isTranslating || !!suiviBiblio,
      pagesFaites: Object.values(suiviBiblio?.etats ?? stream.pageStatuses)
        .filter((s) => s === 'done').length,
    } : null,
  });

  // ---- Scroll spy ----
  useEffect(() => {
    const sections = document.querySelectorAll('section[id]');
    const observerOptions = { root: null, rootMargin: '-10% 0px -60% 0px', threshold: 0 };

    const observer = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          setActiveSection(entry.target.id);
        }
      });
    }, observerOptions);

    sections.forEach((section) => observer.observe(section));
    return () => observer.disconnect();
  }, []);

  // ---- Preview mode class ----
  // `preview-active` = l'aperçu est ouvert (ajuste la hauteur de la section pour
  // qu'elle tienne sur un écran). `preview-focus` = mode agrandi (navbar
  // allégée, surcouche plein cadre, snap coupé). Le focus n'a de sens que si
  // l'aperçu est ouvert.
  useEffect(() => {
    const htmlEl = document.documentElement;
    htmlEl.classList.toggle('preview-active', showPreview);
    htmlEl.classList.toggle('preview-focus', showPreview && previewFocus);
    return () => {
      htmlEl.classList.remove('preview-active');
      htmlEl.classList.remove('preview-focus');
    };
  }, [showPreview, previewFocus]);

  // L'aperçu est une surcouche fixe (index.css) : l'ouvrir ne demande plus de
  // défiler jusqu'à lui. En le fermant, on revient sur le formulaire de
  // traduction, quel que soit l'endroit d'où l'aperçu a été ouvert.
  const apercuEtaitOuvert = useRef(false);
  const retourVers = useRef<string>('story');
  useEffect(() => {
    if (apercuEtaitOuvert.current && !showPreview) {
      document.getElementById(retourVers.current)?.scrollIntoView({ behavior: 'instant' });
      // Le scroll spy ne voit pas ce saut (aucune transition d'intersection
      // sous la surcouche) : la barre restait sur « Fonctionnement ».
      setActiveSection(retourVers.current);
      retourVers.current = 'story';
    }
    apercuEtaitOuvert.current = showPreview;
  }, [showPreview]);

  const toggleFocus = useCallback(() => setPreviewFocus((v) => !v), []);

  // ---- Démarrage de la traduction : l'aperçu s'ouvre IMMÉDIATEMENT, les pages
  //      traduites y apparaissent au fil de l'eau (streaming page par page). ----
  const handleStartTranslate = useCallback(
    (config: TranslateConfig) => {
      // Le catalogue ne propose que des codes de base ('en', 'fr'…) : plus de
      // variante régionale à réduire avant l'envoi.
      const { file, targetLang, pages, debug, precise, onAccepted, coverOnly, beta, resumeOf, images, nbPages } = config;
      // Mémorisé pour rejouer après un achat de pages (402) : en ENTIER, un
      // achat sert à couvrir tout le document, jamais à rejouer une version partielle.
      lastConfigRef.current = { ...config, coverOnly: false };
      const token = ++openToken.current;
      const docSource = documentSourceDe(file);
      setDocSourceId(docSource ?? null);
      if (docSource) {
        // Dépôt fait depuis la bibliothèque : le File n'est qu'un repère vide
        // (le serveur détient l'original). Le panneau gauche affiche la
        // conversion PDF de l'original, comme à l'ouverture du document.
        setSelectedFile(null);
        setSourceIsPdf(true);
        setSourceEnAttente(true);
        // L'extension choisit la lecture page par page d'une présentation ;
        // `SourcePages` est gardé tel quel (l'envelopper dans un File
        // donnerait un fichier vide).
        const ext = file.name.split('.').pop()?.toLowerCase();
        getOriginalBlob(docSource, true, ext).then((src) => {
          if (openToken.current !== token || !src) return;
          if (src instanceof SourcePages) {
            setSelectedFile(new SourcePages(file.name, src.chemin, src.requete, src.repli));
          } else {
            setSelectedFile(new File([src], file.name, { type: 'application/pdf' }));
          }
        }).catch(() => { /* panneau gauche vide : le viewer le gère */ })
          .finally(() => { if (openToken.current === token) setSourceEnAttente(false); });
      } else {
        setSelectedFile(file);
        setSourceIsPdf(false);      // fichier local, format d'origine
        setSourceEnAttente(false);
      }
      setTargetLang(targetLang);
      // Une traduction EN DIRECT reçoit ses pages par le flux : elle n'a rien
      // à redemander au serveur. Sans cette remise à zéro, l'effet d'aperçu
      // continuerait de réclamer les pages du document précédent et les
      // poserait par-dessus celles qui arrivent.
      setLibraryDocId(null);
      setAdminDoc(null);
      setSuiviBiblio(null);
      setPreviewLoading(false);
      setTranslatedBlob(null);
      setTranslatedFilename('');
      setCurrentPage(1);
      setAjustement('page');
      setRideau(false);
      setShowPreview(true);

      stream
        .start(file, targetLang, pages, debug, precise, onAccepted, coverOnly, beta, resumeOf, images, nbPages)
        .then((result) => {
          // Aperçu : hors PDF, le flux garde l'aperçu PDF complet du serveur
          // (`partialBlob`) ; y substituer le fichier final forçait une
          // reconversion entière. Le téléchargement lit `stream.result`.
          const finalPdf = result.filename.toLowerCase().endsWith('.pdf');
          setTranslatedBlob(finalPdf || !result.apercu ? result.blob : null);
          setTranslatedIsPdf(false);   // le RÉSULTAT est au format d'origine
          setTranslatedFilename(result.filename);
          const ext = result.filename.split('.').pop()?.toLowerCase() ?? 'pdf';
          // Visiteur : la bibliothèque locale garde le fichier lui-même ; un
          // aperçu par pages (0 octet, essai) n'est pas un fichier à garder.
          if (user || result.blob.size > 0) {
            saveDocument(result.blob, result.filename, {
              originalName: file.name,
              targetLang,
              ext,
            });
          }
          // Le serveur a déjà appliqué le budget choisi (Bêta, forfait ou
          // pages achetées) : le nom du forfait ne décrit pas cette livraison.
          // Aperçu ouvert : la barre d'outils dit déjà « Traduction terminée ».
          if (!apercuOuvert.current) showToast('success', t('story.success_done'), result.filename);
        })
        .catch(() => {
          // L'erreur est déjà dans stream.error (et stream.limitReached pour
          // les 402) — on laisse StorySection l'afficher en bannière inline.
          // Arrêt (pause, annulation) : la bibliothèque doit montrer le statut.
          refresh();
        });
    },
    [stream, saveDocument, refresh, getOriginalBlob, t, user],
  );

  // ---- Library preview ----
  const handleLibraryPreview = useCallback(
    (req: {
      docId: string;
      filename: string;
      ext: string;
      paid: boolean;
      enCours: boolean;
      source: Promise<Blob | undefined>;
    }) => {
      // Chaque ouverture reçoit un jeton. Sans lui, ouvrir A puis B pendant que
      // A charge encore laisse la réponse de A — arrivée en dernier — écraser
      // le document B affiché à l'écran.
      const token = ++openToken.current;
      const fresh = () => openToken.current === token;

      stream.reset();
      setTranslatedBlob(null);
      setSelectedFile(null);
      setTranslatedFilename(req.filename);
      ouvertureApercu.current = {
        t: Date.now(), docId: req.docId, admin: false,
        format: req.filename.split('.').pop()?.toLowerCase() || req.ext,
      };
      // Caches d'aperçu REMIS À ZÉRO : ils appartiennent à l'ouverture
      // précédente. Les garder servirait les pages d'une traduction
      // potentiellement retraduite depuis.
      pageBlobCache.current.clear();
      fullDocFor.current = null;
      enSuivi.current = false;
      echecsSuivi.current = 0;
      oublierRythmeSuivi();
      setLibraryDocId(req.docId);
      setAdminDoc(null);
      setTraductionManquante(false);
      setSourceManquante(false);
      setLibraryCanReadClear(req.paid);
      // En cours : rien n'est tenu pour traduit avant la réponse du serveur.
      setSuiviBiblio(req.enCours ? { pretes: {}, etats: {}, file: null } : null);
      setCurrentPage(1);
      setAjustement('page');
      setRideau(false);
      setPreviewLoading(true);
      setShowLibrary(false);
      setShowPreview(true);   // ← l'aperçu est visible AVANT le premier octet

      // La source arrive DÉJÀ CONVERTIE en PDF (`?as=pdf`) : le panneau gauche
      // s'affiche sans un seul appel de plus. Elle était servie au format natif,
      // et le viewer la retournait au serveur pour conversion — un aller-retour
      // de plusieurs mégaoctets qui, en échouant, laissait le panneau blanc.
      setSourceIsPdf(true);
      setSourceEnAttente(true);
      req.source.then((src) => {
        if (fresh() && src instanceof SourcePages) {
          // Longue présentation : lue page par page par le lecteur.
          setSelectedFile(new SourcePages(req.filename, src.chemin, src.requete, src.repli));
        } else if (fresh() && src) {
          setSelectedFile(new File([src], req.filename, { type: 'application/pdf' }));
        } else if (fresh()) {
          setSourceManquante(true);
        }
      }).catch(() => { /* panneau gauche vide : le viewer le gère */ })
        .finally(() => { if (fresh()) setSourceEnAttente(false); });

      // La traduction est chargée par l'effet ci-dessous, page par page.
    },
    [stream],
  );

  // ---- Retry : relance la traduction d'un document en erreur ----------------
  // Un seul chemin pour « Relancer » et « Traduire à nouveau » : l'original est
  // déposé côté serveur (même dépôt qu'un fichier choisi à l'écran), il ne
  // descend plus dans le navigateur pour être renvoyé.
  const lancerDepuisDocument = useCallback(
    async (doc: DocMeta, reprise: boolean, targetLang?: string): Promise<boolean> => {
      let file: File;
      try {
        file = await deposerDocument(doc.id, doc.originalName);
      } catch (err) {
        // Serveur qui demande d'attendre (429, 503) même après les essais :
        // l'original est toujours là, il ne faut pas demander de le renvoyer.
        if (err instanceof ErreurDepotDocument && err.sature) {
          showToast('error', t('story.retry_unavailable_title'),
            t(err.statut === 503 ? 'server_errors.service_busy' : 'server_errors.rate_limited'));
          return false;
        }
        // Original absent du serveur (404, 410) ou dépôt impossible : le
        // fichier doit être renvoyé.
        showToast('error', t('story.retry_unavailable_title'), t('story.retry_unavailable_hint'));
        return false;
      }
      // Mêmes réglages qu'au départ : ce sont eux qui retrouvent les pages
      // déjà traduites (sinon tout repart de zéro, et à un autre prix).
      const reglages = {
        file,
        pages: doc.reglages?.pages ?? '',
        debug: false,
        precise: doc.reglages?.precise ?? false,
        beta: doc.reglages ? doc.reglages.beta : undefined,
      };
      if (reprise) {
        // L'ancien document n'est supprimé qu'une fois le nouveau ACCEPTÉ : le
        // supprimer d'abord purgeait le dossier du job, et avec lui les pages
        // déjà traduites que la relance aurait reprises. Refusée (quota, 402),
        // la relance laisse l'ancien en place.
        handleStartTranslate({
          ...reglages,
          targetLang: doc.targetLang,
          images: doc.reglages?.qsuffix?.includes('_img') ?? false,
          // Le serveur ne compte la remise que pour un document interrompu.
          resumeOf: STATUTS_REPRENABLES.includes(doc.status) ? doc.id : undefined,
          onAccepted: () => { deleteDocument(doc.id, { immediat: true }).catch(() => { /* déjà parti */ }); },
        });
      } else {
        setShowLibrary(false);
        // Rien n'est supprimé. Les images sont proposées après le texte, comme
        // pour un nouveau dépôt.
        handleStartTranslate({ ...reglages, targetLang: targetLang ?? doc.targetLang, images: false });
      }
      return true;
    },
    [deleteDocument, handleStartTranslate, t],
  );

  // Reprendre / Réessayer : le document est réservé le temps du dépôt de
  // l'original ; un second clic est ignoré, la carte affiche « Reprise… ».
  const handleRetry = useCallback(
    async (doc: DocMeta) => {
      await lancerAction(doc.id, 'reprise', () => lancerDepuisDocument(doc, true));
    },
    [lancerDepuisDocument],
  );

  // ---- Traduire à nouveau : un document terminé, depuis son original -------
  // Rien n'est supprimé : c'est un nouveau dépôt, au prix d'un nouveau dépôt,
  // sans avoir à redonner le fichier. Mêmes réglages, langue au choix.
  const [aRetraduire, setARetraduire] = useState<DocMeta | null>(null);
  const handleRetranslate = useCallback(
    async (doc: DocMeta, targetLang: string) => {
      // La fenêtre reste ouverte (bouton en chargement) jusqu'au départ de la
      // relance ; un échec la laisse ouverte, le bouton redevient disponible.
      const partie = await lancerAction(doc.id, 'retraduction', () => lancerDepuisDocument(doc, false, targetLang));
      if (partie) setARetraduire((courant) => (courant?.id === doc.id ? null : courant));
    },
    [lancerDepuisDocument],
  );

  // ---- Demande venue du tiroir d'une autre page (admin, intégrations) -------
  // L'aperçu et la relance vivent ici : le tiroir des autres pages y renvoie
  // avec la demande dans l'état de navigation, exécutée une fois le document
  // connu, puis effacée (un retour arrière ne la rejoue pas).
  const location = useLocation();
  const navigate = useNavigate();
  const demande = (location.state as DemandeBibliotheque | null)?.bibliotheque;
  // Demande déjà exécutée. L'état de navigation n'est effacé qu'au rendu
  // suivant : entre-temps l'effet repasse (ouvrir l'aperçu change ses
  // dépendances, et le mode strict le rejoue), et chaque passage relançait le
  // chargement complet du document — 3 à 5 fois le même gros fichier.
  const demandeTraitee = useRef<object | null>(null);
  useEffect(() => {
    if (!demande || demandeTraitee.current === demande) return;
    const doc = documents.find((d) => d.id === demande.docId);
    if (!doc && !bibliothequeChargee) return;   // liste pas encore arrivée
    demandeTraitee.current = demande;
    navigate(location.pathname, { replace: true, state: null });
    if (!doc) {
      // Supprimé entre-temps : on le dit, et la demande ne reste pas armée.
      prendreSource(demande.docId);
      showToast('error', t('story.request_missing_title'), t('story.request_missing_hint'));
      return;
    }
    if (demande.action === 'relance') {
      handleRetry(doc);
    } else {
      handleLibraryPreview({
        docId: doc.id, paid: doc.paid, filename: doc.filename, ext: doc.ext,
        enCours: doc.status === 'translating',
        source: prendreSource(doc.id) ?? getOriginalBlob(doc.id, true, doc.ext),
      });
    }
  }, [demande, documents, bibliothequeChargee, navigate, location.pathname, handleRetry, handleLibraryPreview, getOriginalBlob, t]);

  // Demande de la console admin : le document d'un autre compte, ouvert dans
  // CET aperçu par les routes admin (l'état est effacé : pas de rejeu).
  const demandeAdmin = (location.state as DemandeApercuAdmin | null)?.apercuAdmin;
  useEffect(() => {
    if (!demandeAdmin || demandeTraitee.current === demandeAdmin) return;
    demandeTraitee.current = demandeAdmin;
    navigate(location.pathname, { replace: true, state: null });
    handleLibraryPreview({
      docId: demandeAdmin.docId, filename: demandeAdmin.nom, ext: 'pdf',
      paid: true, enCours: false,
      source: fetchAdminPdf(demandeAdmin.docId, 'source').catch(() => undefined),
    });
    setAdminDoc(demandeAdmin);
    if (ouvertureApercu.current) ouvertureApercu.current.admin = true;
  }, [demandeAdmin, navigate, location.pathname, handleLibraryPreview]);

  const handleAdminCopy = useCallback(async () => {
    if (!adminDoc || copieEnCours) return;
    setCopieEnCours(true);
    try {
      const res = await createAdminCopy(adminDoc.docId);
      refresh();
      // La copie s'ouvre comme tout document de la bibliothèque : la demande
      // attend que la liste rafraîchie la contienne.
      const ouvrir = () => {
        const state: DemandeBibliotheque = { bibliotheque: { action: 'apercu', docId: res.id } };
        navigate(location.pathname, { state });
      };
      showToast('success', res.cree
        ? t('admin_docs.copy_created', 'Copie créée : elle est dans votre bibliothèque.')
        : t('admin_docs.copy_exists', 'Vous avez déjà une copie de ce document.'),
        undefined, { label: t('admin_docs.copy_open', 'Ouvrir ma copie'), onClick: ouvrir });
    } catch (err) {
      showToast('error', t('admin_docs.copy_error', 'La copie n’a pas pu être créée.'),
        detailLisible(err));
    } finally {
      setCopieEnCours(false);
    }
  }, [adminDoc, copieEnCours, refresh, navigate, location.pathname, t]);

  // L'identifiant seul : l'objet change à chaque ouverture et relançait le
  // rendu complet de la traduction pour le même document.
  const adminDocId = adminDoc?.docId;

  // ---- Aperçu bibliothèque : réseau seulement quand on ne SAIT pas ---------
  //
  // Trois niveaux, du plus rapide au plus lent, et on s'arrête au premier :
  //   1. le serveur a déjà envoyé le rendu COMPLET (`X-Render: full`) →
  //      navigation 100 % locale, plus une seule requête ;
  //   2. la page a déjà été visitée → blob repris du cache mémoire, instantané
  //      (revenir sur une page relançait ~10 s de reconstruction serveur) ;
  //   3. sinon seulement, on demande la page au serveur.
  useEffect(() => {
    if (!libraryDocId || !showPreview) {
      // Plus d'aperçu de bibliothèque : le suivi en cours n'a plus d'objet.
      enSuivi.current = false; echecsSuivi.current = 0;
      oublierRythmeSuivi();
      setSuiviBiblio(null);
      return;
    }
    if (fullDocFor.current === libraryDocId) return;          // niveau 1

    if (adminDocId === libraryDocId) {
      // Document d'un autre compte : la route admin rend la traduction
      // ENTIÈRE en une fois, la navigation est ensuite locale.
      // Une seule demande en vol par document : l'effet rejoué (StrictMode,
      // re-rendu) ne relance pas un second rendu complet côté serveur.
      if (apercuEnVol.current === libraryDocId) return;
      apercuEnVol.current = libraryDocId;
      const token = ++pageToken.current;
      setPreviewLoading(true);
      fetchAdminPdf(libraryDocId, 'apercu')
        .finally(() => { if (apercuEnVol.current === libraryDocId) apercuEnVol.current = null; })
        .then((blob) => {
          if (pageToken.current !== token) return;
          fullDocFor.current = libraryDocId;
          setTranslatedBlob(blob);
          setTranslatedIsPdf(true);
        })
        .catch(() => { if (pageToken.current === token) setTraductionManquante(true); })
        .finally(() => { if (pageToken.current === token) setPreviewLoading(false); });
      return;
    }
    const key = `${libraryDocId}:${currentPage}`;
    const hit = pageBlobCache.current.get(key);
    if (hit) {                                                    // niveau 2
      setTranslatedBlob(hit); setTranslatedIsPdf(true);
      setPreviewLoading(false); return;
    }

    const token = ++pageToken.current;
    let relance: ReturnType<typeof setTimeout> | undefined;
    // Relance du suivi : rythme de `services/sondage.ts`, rien tant que
    // l'onglet est caché (la relance part au retour).
    const relancer = (delai: number) => {
      relance = setTimeout(() => {
        if (document.visibilityState === 'hidden') { relanceAuRetour.current = true; return; }
        setPreviewPoll((n) => n + 1);
      }, delai);
    };
    // Pas de chargeur remis à chaque relance après un refus : il clignoterait.
    if (!enSuivi.current && saturesSuivi.current === 0) setPreviewLoading(true);
    const echec = () => {
      if (pageToken.current !== token) return;
      if (enSuivi.current && echecsSuivi.current < 3) {
        echecsSuivi.current += 1;
        relancer(prochainDelai(SUIVI_MS, echecsSuivi.current));
      } else {
        enSuivi.current = false;
        echecsSuivi.current = 0;
        setSuiviBiblio(null);         // plus de suivi : plus de compteur qui tourne
      }
    };
    getPreviewBlob(libraryDocId, currentPage)
      .then((res) => {
        // Jeton : tourner vite les pages lance plusieurs requêtes, et rien ne
        // garantit qu'elles reviennent dans l'ordre. Sans lui, une page lente
        // demandée avant écrase la page rapide demandée après.
        if (pageToken.current !== token) return;
        if (!res) { echec(); return; }
        if (res.sature !== undefined) {
          // Le serveur demande d'attendre : on garde l'état affiché (ou le
          // chargement, à la première lecture) et on espace, sans compter un
          // échec qui couperait le suivi.
          saturesSuivi.current += 1;
          setApercuSature(true);
          pasAvantApercu.current = res.sature ? Date.now() + Math.min(ATTENTE_MAX_MS, res.sature * 1000) : 0;
          relancer(prochainDelai(SUIVI_MS, saturesSuivi.current, res.sature));
          return;
        }
        saturesSuivi.current = 0;
        pasAvantApercu.current = 0;
        setApercuSature(false);
        if (res.missing) {
          enSuivi.current = false;
          setSuiviBiblio(null);
          setTraductionManquante(true);
          return;
        }
        echecsSuivi.current = 0;
        enSuivi.current = res.inProgress;
        const a = res.attente;
        setSuiviBiblio((prec) => {
          if (!res.inProgress) return null;
          // Heure de réception gardée tant que l'estimation ne change pas :
          // le bandeau décompte depuis elle (sinon il resterait figé).
          const meme = a && prec?.file && prec.file.ahead === a.ahead
            && prec.file.eta.attenteS === a.attenteS;
          const file = !a ? null : meme ? prec!.file
            : { ahead: a.ahead, eta: { attenteS: a.attenteS, seuilS: a.seuilS, recuA: Date.now() } };
          return { pretes: res.pretes, etats: res.etats, file };
        });
        if (res.inProgress) {
          // Document rouvert PENDANT sa traduction : on montre ce qui est
          // traduit (rien en cache, ça change) et on redemande jusqu'au rendu
          // final — sans quoi l'aperçu restait figé sur le premier état.
          if (res.blob) { setTranslatedBlob(res.blob); setTranslatedIsPdf(true); }
          relancer(prochainDelai(SUIVI_MS, 0));
          return;
        }
        if (!res.blob) return;
        if (res.full) {
          // Tout le document est là : les blobs par page n'ont plus d'objet.
          fullDocFor.current = libraryDocId;
          pageBlobCache.current.clear();
        } else {
          pageBlobCache.current.set(key, res.blob);
          // Borne mémoire : ~3 Mo par blob, on garde les 20 dernières pages
          // visitées (FIFO — Map préserve l'ordre d'insertion).
          while (pageBlobCache.current.size > 20) {
            const oldest = pageBlobCache.current.keys().next().value as string;
            pageBlobCache.current.delete(oldest);
          }
        }
        // `/preview` renvoie TOUJOURS un PDF, quel que soit le format d'origine.
        setTranslatedBlob(res.blob);
        setTranslatedIsPdf(true);
      })
      .catch(() => { echec(); /* le lecteur garde son écran d'attente */ })
      .finally(() => { if (pageToken.current === token) setPreviewLoading(false); });
    return () => { if (relance) clearTimeout(relance); };
  }, [libraryDocId, adminDocId, currentPage, showPreview, getPreviewBlob, previewPoll]);

  // Aperçu lent : le Journal le sait (un admin a attendu ~40 s sans trace).
  useEffect(() => {
    const o = ouvertureApercu.current;
    if (!translatedBlob || !o || o.docId !== libraryDocId) return;
    ouvertureApercu.current = null;
    const ms = Date.now() - o.t;
    if (ms > 15000) {
      reportClientError(`Aperçu lent : ${Math.round(ms / 1000)} s`, {
        level: 'warning', component: 'apercu',
        context: { docId: o.docId, format: o.format, admin: o.admin, ms },
      });
    }
  }, [translatedBlob, libraryDocId]);

  // ---- Download (le résultat complet, une fois la traduction terminée) ----
  const rafraichirSolde = useCallback(() => { refresh(); refreshUser(); }, [refresh, refreshUser]);
  // Le serveur débite à l'acceptation (document créé) et rembourse à la fin :
  // le solde et « Mes documents » suivent sans recharger la page.
  useEffect(() => {
    if (stream.documentId) rafraichirSolde();
  }, [stream.documentId, rafraichirSolde]);
  const traduisaitAvant = useRef(false);
  useEffect(() => {
    if (traduisaitAvant.current && !stream.isTranslating) rafraichirSolde();
    traduisaitAvant.current = stream.isTranslating;
  }, [stream.isTranslating, rafraichirSolde]);
  // Pages encore libres après un règlement : l'aperçu en cours se met à jour
  // sans attendre une nouvelle traduction.
  const [libresReglees, setLibresReglees] = useState<Record<string, number>>({});
  // Voile tel qu'il était au règlement, gardé tant que l'aperçu montre l'ancien
  // rendu (filigrané) : le lever tout de suite découvrait le filigrane le
  // temps que le nouveau rendu arrive.
  const voileCourant = useRef<{ blob: Blob | null; doc: boolean; pages?: number[] }>({ blob: null, doc: false });
  const [voileGarde, setVoileGarde] = useState<typeof voileCourant.current | null>(null);
  const noterReglement = useCallback((id: string, libres: number) => {
    setLibresReglees((m) => ({ ...m, [id]: libres }));
    setVoileGarde(voileCourant.current.blob ? { ...voileCourant.current } : null);
    // Pages réglées : l'aperçu filigrané en cache est périmé ; plus aucune
    // page libre, la lecture en clair est acquise.
    const { biblio, flux } = versRendu.current;
    if (id !== (biblio ?? flux)) return;
    if (libres === 0) {
      versRendu.current.clair = true;
      if (biblio) setLibraryCanReadClear(true);
    }
    rafraichirRendu();
  }, [rafraichirRendu]);
  // Les tarifs se montrent en fermant l'aperçu (`handleUnlock`, défini plus
  // bas) : passage par une référence, stable pour le hook.
  const versTarifsRef = useRef<() => void>(() => {});
  const versTarifs = useCallback(() => versTarifsRef.current(), []);
  const {
    telechargerTraduction, acheterLibres, fenetre: fenetreLibres,
  } = useTelechargementLibres({
    onChange: rafraichirSolde,
    onRegle: noterReglement,
    versTarifs: isTrialFor(user) ? versTarifs : undefined,
  });
  const docCourant = libraryDocId ?? stream.documentId;
  // Un document repris depuis « Mes documents » est aussi celui du flux : la
  // fin du flux est plus fraîche que la liste, qui ne se recharge qu'ensuite.
  const docBiblio = libraryDocId ? documents.find((doc) => doc.id === libraryDocId) : undefined;
  // Document affiché, terminé et ouvrable : « Traduire à nouveau » dans l'aperçu.
  const docAffiche = docCourant && !adminDoc ? documents.find((doc) => doc.id === docCourant) : undefined;
  const docRetraduisible = docAffiche && !['translating', 'resumed', 'error', ...STATUTS_REPRENABLES].includes(docAffiche.status)
    && !docAffiche.archive
    && !stream.isTranslating ? docAffiche : undefined;
  const fluxDuDoc = !libraryDocId || libraryDocId === stream.documentId;
  const pagesLibresAffichees = docCourant && docCourant in libresReglees
    ? libresReglees[docCourant]
    : fluxDuDoc && stream.pagesLibres
      ? stream.pagesLibres
      : docBiblio?.pagesLibres ?? (fluxDuDoc ? stream.pagesLibres : 0);
  // Numéros des pages libres affichées : les DERNIÈRES de la liste du
  // serveur (un règlement partiel paie les premières), aucune après achat.
  const numerosLibres = fluxDuDoc && stream.pagesLibresNumeros.length
    ? stream.pagesLibresNumeros
    : docBiblio?.pagesLibresNumeros ?? (fluxDuDoc ? stream.pagesLibresNumeros : []);
  const pagesNonPayees = pagesLibresAffichees ? numerosLibres.slice(-pagesLibresAffichees) : [];
  const pagesVoilees = isTrialFor(user) && pagesLibresAffichees ? pagesNonPayees : undefined;

  const handleDownload = useCallback(async () => {
    if (adminDoc) {
      await lancerAction(adminDoc.docId, 'telechargement', async () => {
        const { ok } = await downloadAdminDocument(adminDoc.docId, 'translated', translatedFilename || adminDoc.nom).catch(() => ({ ok: false }));
        if (!ok) showToast('error', t('admin_docs.download_error', 'Téléchargement impossible'));
      });
      return;
    }
    // Le document est en bibliothèque : on redemande le rendu au serveur. Le
    // blob reçu en fin de traduction ignore les choix faits ensuite sur les
    // pages illisibles (garder, laisser vide, traduire quand même).
    const id = libraryDocId ?? stream.documentId;
    // Connecté : pages libres réglées d'office, sinon la fenêtre propose
    // d'acheter le reste ou un fichier limité aux pages payées.
    // Le hook signale lui-même un échec : pas de repli sur le blob local, qui
    // contiendrait les pages non payées.
    if (id && user && translatedFilename) {
      await telechargerTraduction(id, translatedFilename);
      return;
    }
    // Visiteur sans compte en essai : le serveur ne peut rien lui remettre ;
    // le blob local contiendrait les pages voilées.
    if (isTrialMode) { versTarifs(); return; }
    const remettre = async () => {
      const frais = id ? await getBlob(id).catch(() => undefined) : undefined;
      // Aperçu par pages (0 octet) : ce n'est pas un fichier téléchargeable.
      const blob = [frais, stream.result?.blob, translatedBlob].find((b) => b && b.size > 0);
      // Résultat refusé (402) : seul l'aperçu existe, le fichier s'achète.
      if (!blob && stream.result) { versTarifs(); return; }
      if (blob && translatedFilename) telechargerFichier(blob, translatedFilename);
    };
    if (id) await lancerAction(id, 'telechargement', remettre); else await remettre();
  }, [adminDoc, libraryDocId, stream.documentId, stream.result, translatedBlob, translatedFilename, getBlob, t, user, telechargerTraduction, isTrialMode, versTarifs]);

  // ---- Pause / Annuler ----
  // Traduction lancée ici : le flux connaît le job. Document rouvert depuis la
  // bibliothèque pendant sa traduction : c'est la liste qui le nomme.
  const libraryJobId = libraryDocId
    ? documents.find((d) => d.id === libraryDocId)?.jobId ?? null : null;
  const stopJob = useCallback(async (jobId: string, mode: StopMode) => {
    try {
      await stopTranslation(jobId, mode);
    } catch (err) {
      showToast('error', t('story.stop_failed'), detailLisible(err));
      throw err;
    }
    refresh();
  }, [refresh, t]);
  const handleStop = useCallback(async (mode: StopMode) => {
    if (stream.isTranslating) {
      // Le flux annonce `stopped` : c'est lui qui fige l'aperçu.
      await stream.stop(mode).catch((err) => {
        showToast('error', t('story.stop_failed'), detailLisible(err));
        throw err;
      });
    } else if (libraryJobId) {
      await stopJob(libraryJobId, mode);
      // Aperçu rouvert depuis la bibliothèque : pas de flux pour annoncer
      // l'arrêt. On fige tout de suite, puis on recharge l'état final.
      enSuivi.current = false;
      setSuiviBiblio(null);
      setPreviewPoll((n) => n + 1);
    }
  }, [stream, libraryJobId, stopJob, t]);
  const handleLibraryStop = useCallback(async (doc: DocMeta, mode: StopMode) => {
    if (doc.jobId) await stopJob(doc.jobId, mode);
  }, [stopJob]);

  // ---- Back from preview ----
  // Quitter l'aperçu ne FAIT QUE fermer le suivi en direct : `stream.cancel()`
  // coupe le flux local (EventSource), il n'arrête rien côté serveur — pour cela
  // il y a `stream.stop` (Pause / Annuler). La traduction continue donc ; on le
  // dit, avec un raccourci pour rouvrir l'aperçu.
  const documentsRef = useRef(documents);
  documentsRef.current = documents;
  const rouvrirRef = useRef<(id: string) => void>(() => {});
  rouvrirRef.current = (id) => {
    const doc = documentsRef.current.find((d) => d.id === id);
    if (!doc) { setShowLibrary(true); return; }
    handleLibraryPreview({
      docId: doc.id, paid: doc.paid, filename: doc.filename, ext: doc.ext,
      enCours: doc.status === 'translating',
      source: getOriginalBlob(doc.id, true, doc.ext),
    });
  };
  const handleBack = useCallback(() => {
    // Relevé AVANT la fermeture : après, l'état de suivi est remis à zéro.
    const docEnCours = user && !adminDoc && (stream.isTranslating || suiviBiblio)
      ? (libraryDocId ?? stream.documentId) : null;
    stream.cancel();
    setShowPreview(false);
    setPreviewFocus(false);         // on quitte aussi le mode agrandi
    setLibraryDocId(null);          // plus d'aperçu ouvert : plus rien à charger
    setPreviewLoading(false);
    if (adminDoc) {
      // Ouvert depuis la console admin : c'est là qu'on revient.
      // Sauf après une déconnexion : la console admin n'est plus accessible.
      setAdminDoc(null);
      if (user) navigate(adminDoc.retour);
    }
    if (docEnCours) {
      showToast('info', t('viewer.keeps_running'), undefined, {
        label: t('viewer.open'),
        onClick: () => rouvrirRef.current(docEnCours),
      }, { duration: 8000 });
    }
  }, [stream, adminDoc, navigate, user, suiviBiblio, libraryDocId, t]);

  // Déconnexion (ou session expirée) : l'aperçu et le document courant
  // appartiennent au compte qui vient de partir, on les ferme.
  const etaitConnecte = useRef(!!user);
  useEffect(() => {
    if (etaitConnecte.current && !user) {
      handleBack();
      setSelectedFile(null);
      setTranslatedBlob(null);
      setTranslatedFilename('');
    }
    etaitConnecte.current = !!user;
  }, [user, handleBack]);

  // « Débloquer » depuis l'essai : les tarifs sont sous la surcouche d'aperçu,
  // il faut la fermer pour les montrer.
  const handleUnlock = useCallback(() => {
    retourVers.current = 'pricing';
    handleBack();
  }, [handleBack]);
  useEffect(() => { versTarifsRef.current = handleUnlock; }, [handleUnlock]);

  // ---- Nav click handler ----
  // La barre reste visible au-dessus de l'aperçu, mais l'aperçu est une
  // surcouche FIXE : défiler vers une section la faisait bouger dessous, sans
  // rien changer à l'écran — on « restait bloqué » jusqu'au bouton Retour.
  // On ferme donc l'aperçu (comme Retour) et l'effet de fermeture défile vers
  // la cible. La traduction continue côté serveur, le document reste dans la
  // bibliothèque.
  const handleNavClick = useCallback((sectionId: string) => {
    setPreviewFocus(false);
    if (showPreview) {
      retourVers.current = sectionId;
      handleBack();
      return;
    }
    document.getElementById(sectionId)?.scrollIntoView({ behavior: 'smooth' });
  }, [showPreview, handleBack]);

  // Section demandée depuis une autre page (menu commun) : on y défile à
  // l'arrivée, puis l'état est effacé (un retour arrière ne la rejoue pas).
  const sectionVisee = (location.state as { section?: string } | null)?.section;
  useEffect(() => {
    if (!sectionVisee) return;
    navigate(location.pathname, { replace: true, state: null });
    requestAnimationFrame(() => handleNavClick(sectionVisee));
  }, [sectionVisee, navigate, location.pathname, handleNavClick]);

  // Même règle pour TOUT ce qui mène à une section, pas seulement la barre :
  // boutons « voir les forfaits » (`goToSection`) et liens `#section` de la
  // page. Un lien dont le composant gère déjà le clic (preventDefault) est
  // laissé tel quel.
  useEffect(() => {
    const onLink = (e: MouseEvent) => {
      if (!showPreview || e.defaultPrevented || e.button !== 0) return;
      const a = (e.target as Element | null)?.closest?.('a[href^="#"]');
      const id = a?.getAttribute('href')?.slice(1);
      if (!id || !document.getElementById(id)) return;
      e.preventDefault();
      handleNavClick(id);
    };
    const off = subscribeSection(handleNavClick);
    document.addEventListener('click', onLink);
    return () => { off(); document.removeEventListener('click', onLink); };
  }, [showPreview, handleNavClick]);

  // ---- Nouveautés : ouverture automatique, une fois par session ----
  // Après l'écran de démarrage, sans traduction en cours ni autre fenêtre ouverte.
  const { chargerAVoir, marquerVu } = useNouveautes();
  const occupe = stream.isTranslating || !!suiviBiblio;
  // Panneau des images : document rouvert depuis la bibliothèque, ou
  // traduction qui vient de se terminer sans erreur dans cette page.
  const docImages = libraryDocId
    ?? (!stream.isTranslating && !stream.error ? stream.documentId : null);
  const occupeRef = useRef(occupe);
  occupeRef.current = occupe;
  const userId = user?.id ?? null;
  const dejaVues = user?.nouveautes_vues_le ?? null;
  const langue = i18n.language?.startsWith('en') ? 'en' : 'fr';
  useEffect(() => {
    if (authLoading) return;
    // Une tentative par session ET par identité : ouvrir l'app sans compte ne
    // doit pas empêcher la visite de s'ouvrir à la connexion qui suit.
    const CLE_SESSION = `precis.nouveautes_session:${userId ?? 'invite'}`;
    let annule = false;
    let minuteur: number | undefined;
    let offSplash: (() => void) | undefined;

    const dejaFait = () => {
      try { return !!sessionStorage.getItem(CLE_SESSION); } catch { return true; }
    };
    const marquer = () => {
      try { sessionStorage.setItem(CLE_SESSION, '1'); } catch { /* sans stockage : une seule tentative par chargement */ }
    };
    const autreFenetre = () => !!document.querySelector('[role="dialog"][aria-modal="true"]');
    const surPageExtension = () => window.location.pathname.startsWith('/extension');
    if (dejaFait() || surPageExtension()) return;

    const tenter = async () => {
      if (annule || dejaFait()) return;
      // Occupé ou autre fenêtre ouverte : on réessaie un peu plus tard.
      if (occupeRef.current || autreFenetre()) {
        minuteur = window.setTimeout(tenter, 1500);
        return;
      }
      if (!userId) {
        let vue = false;
        try { vue = !!localStorage.getItem('precis.visite_vue'); } catch { vue = true; }
        if (!vue) { marquer(); openNouveautes('accueil'); }
        else marquer();
        return;
      }
      // Le navigateur et le compte se transmettent la visite dans les deux
      // sens : déjà vue sur l'un, elle n'est jamais rejouée sur l'autre.
      if (!dejaVues) {
        marquer();
        let vueSurNavigateur = false;
        try {
          vueSurNavigateur = !!localStorage.getItem('precis.visite_vue')
            || !!sessionStorage.getItem('precis.visite_vue_session');
        } catch { /* rien */ }
        if (vueSurNavigateur) void marquerVu();
        else openNouveautes('accueil');
        return;
      }
      try { localStorage.setItem('precis.visite_vue', '1'); } catch { /* stockage indisponible */ }
      const donnees = await chargerAVoir(langue);
      if (annule || dejaFait()) return;
      if (!donnees || !donnees.elements?.length) { marquer(); return; }
      if (occupeRef.current || autreFenetre()) {
        minuteur = window.setTimeout(tenter, 1500);
        return;
      }
      marquer();
      openNouveautes('depuis', donnees);
    };

    const demarrer = () => { minuteur = window.setTimeout(tenter, 600); };
    if (splashTermine()) demarrer();
    else offSplash = surFinSplash(demarrer);

    return () => {
      annule = true;
      if (minuteur !== undefined) window.clearTimeout(minuteur);
      offSplash?.();
    };
  }, [authLoading, userId, dejaVues, langue, chargerAVoir, marquerVu]);

  // ---- Original : le fichier tel qu'il a été déposé ----
  // Document de la bibliothèque : le serveur le renvoie au format NATIF (le
  // panneau gauche n'en a qu'une conversion PDF). Traduction en direct : c'est
  // le fichier local, déjà en main.
  const handleDownloadOriginal = useCallback(async () => {
    if (adminDoc) {
      await lancerAction(adminDoc.docId, 'original', async () => {
        const { ok } = await downloadAdminDocument(adminDoc.docId, 'original', adminDoc.nom).catch(() => ({ ok: false }));
        if (!ok) showToast('error', t('admin_docs.download_error', 'Téléchargement impossible'));
      });
      return;
    }
    // Traduction lancée depuis la bibliothèque : le panneau gauche n'a que la
    // conversion PDF, l'original est celui du serveur.
    const idServeur = libraryDocId ?? docSourceId;
    await telechargerOriginal(idServeur, async () => {
      const nomLocal = selectedFile?.name ?? 'document';
      if (idServeur) {
        const blob = await getOriginalBlob(idServeur);
        const nom = documents.find((d) => d.id === idServeur)?.originalName ?? nomLocal;
        return blob ? { blob, nom } : undefined;
      }
      return selectedFile ? { blob: selectedFile, nom: nomLocal } : undefined;
    });
  }, [adminDoc, libraryDocId, docSourceId, selectedFile, documents, getOriginalBlob, t]);

  // Aperçu du panneau « traduit » : blob final si dispo, sinon PDF partiel
  // (pages déjà prêtes), mis à jour au fil de l'eau pendant le streaming.
  const previewTranslatedBlob = sourceEnAttente ? null : translatedBlob ?? stream.partialBlob;
  // Le partiel du flux est TOUJOURS un PDF (le backend le convertit avant de
  // le servir), y compris pour un PPTX.
  const previewTranslatedIsPdf = translatedBlob ? translatedIsPdf : true;
  voileCourant.current = { blob: previewTranslatedBlob, doc: isTrialMode, pages: pagesVoilees };
  const garde = voileGarde && voileGarde.blob === previewTranslatedBlob ? voileGarde : null;
  const effectiveNumPages = stream.totalPages ?? numPages;

  // ---- Raccourcis clavier + souris de l'aperçu (simples) ----
  // Actifs seulement quand l'aperçu est ouvert. Ignorés si l'on tape dans un
  // champ. Réutilisent les setters existants (page, zoom, focus, retour).
  useEffect(() => {
    if (!showPreview) return;
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.isContentEditable)) return;
      // Une fenêtre ouverte par-dessus l'aperçu garde ses touches (Échap la ferme, elle seule).
      if (document.querySelector('[role="dialog"][aria-modal="true"]')) return;
      switch (e.key) {
        case 'ArrowLeft':  setCurrentPage((p) => Math.max(1, p - 1)); break;
        case 'ArrowRight': setCurrentPage((p) => Math.min(effectiveNumPages, p + 1)); break;
        case 'Home':       setCurrentPage(1); break;
        case 'End':        setCurrentPage(effectiveNumPages); break;
        case '+': case '=': setAjustement(null); setZoom((z) => Math.min(3, +(z + 0.25).toFixed(2))); break;
        case '-':          setAjustement(null); setZoom((z) => Math.max(0.5, +(z - 0.25).toFixed(2))); break;
        case '0':          setAjustement('page'); break;
        case 'f': case 'F': setPreviewFocus((v) => !v); break;
        case 'Escape':
          if (previewFocus) setPreviewFocus(false);
          else handleBack();
          break;
        default: return;
      }
    };
    // Ctrl + molette = zoom (comme un lecteur PDF). `passive:false` pour pouvoir
    // annuler le zoom natif de la page.
    // Molette seule : un geste = une action (cf. `lib/molette.ts`). Un geste
    // qui défile s'arrête au bord de la page ; seul un NOUVEAU geste, lancé
    // depuis le bord, change de page — une seule fois.
    const scrollEl = document.getElementById('scroll');
    const geste = creerGesteMolette();
    const onWheel = (e: WheelEvent) => {
      if (!e.ctrlKey) {
        if (!scrollEl || e.deltaY === 0) return;
        const sens = e.deltaY > 0 ? 1 : -1;
        const action = geste(e.deltaY, e.timeStamp, (s) => (s > 0
          ? scrollEl.scrollTop + scrollEl.clientHeight >= scrollEl.scrollHeight - 2
          : scrollEl.scrollTop <= 2));
        if (action === 'defiler') return;
        e.preventDefault();
        if (action === 'bloquer') return;
        setCurrentPage((p) => {
          const n = Math.min(effectiveNumPages, Math.max(1, p + sens));
          // Nouvelle page vue depuis son début (en avançant) ou sa fin (en reculant).
          if (n !== p) requestAnimationFrame(() => {
            scrollEl.scrollTop = sens > 0 ? 0 : scrollEl.scrollHeight;
          });
          return n;
        });
        return;
      }
      e.preventDefault();
      setAjustement(null);
      setZoom((z) => Math.min(3, Math.max(0.5,
        +(z + (e.deltaY < 0 ? 0.15 : -0.15)).toFixed(2))));
    };
    window.addEventListener('keydown', onKey);
    scrollEl?.addEventListener('wheel', onWheel, { passive: false });
    return () => {
      window.removeEventListener('keydown', onKey);
      scrollEl?.removeEventListener('wheel', onWheel);
    };
  }, [showPreview, effectiveNumPages, previewFocus, handleBack]);

  return (
    <div className="min-h-screen bg-white text-gray-900 font-body">

      {/* Paiement à la page : achat des crédits nécessaires à la traduction
          courante (402). Une fois payé, on REJOUE la traduction telle quelle. */}
      {fenetreLibres}
      {aRetraduire && (
        <FenetreRetraduire
          doc={aRetraduire}
          onConfirm={(langue) => handleRetranslate(aRetraduire, langue)}
          onClose={() => setARetraduire(null)}
        />
      )}
      <PaymentModal
        open={payPages !== null}
        onClose={() => setPayPages(null)}
        pages={payPages ?? 1}
        label={t('payment.buy_pages_label', 'Débloquez la traduction de ce document')}
        onPaid={() => {
          // Pages achetées : on rejoue le document ENTIER, jamais le partiel.
          const cfg = lastConfigRef.current;
          if (cfg) handleStartTranslate({ ...cfg, coverOnly: false });
        }}
      />

      <AppBar
        section={{ active: activeSection, onClick: handleNavClick }}
        onAccount={() => setShowLibrary(true)}
      />

      {/* Retour au formulaire du haut depuis n'importe quelle section (la barre
          n'a pas de lien « Accueil » : le logo seul y ramène). */}
      <button
        type="button"
        className={`retour-haut${activeSection !== 'hero' && activeSection !== 'story' && !showPreview ? ' retour-haut--visible' : ''}`}
        onClick={() => handleNavClick('hero')}
        aria-label={t('nav.backToTop')} title={t('nav.backToTop')}
        tabIndex={activeSection !== 'hero' && !showPreview ? 0 : -1}
      >
        <ArrowUp size={22} strokeWidth={2.2} aria-hidden="true" />
      </button>

      <LanguageMarquee />

      <DocumentLibrary
        isOpen={showLibrary}
        onClose={() => setShowLibrary(false)}
        documents={documents}
        loading={!bibliothequeChargee}
        erreur={bibliothequeErreur}
        ralenti={bibliothequeRalentie}
        onRefresh={refresh}
        onPreview={handleLibraryPreview}
        onDelete={deleteDocument}
        onDeleteMany={deleteDocuments}
        onClearAll={clearAll}
        getOriginalBlob={getOriginalBlob}
        onPaid={() => { refresh(); refreshUser(); }}
        onRetry={handleRetry}
        onRetranslate={setARetraduire}
        onStop={handleLibraryStop}
      />

      <main>
        <HeroSection />

        <FeaturesGrid />

        <AudienceSection />

        <StorySection
          showPreview={showPreview}
          translatedBlob={previewTranslatedBlob}
          translatedIsPdf={previewTranslatedIsPdf}
          translatedFilename={translatedFilename}
          selectedFile={selectedFile}
          sourceIsPdf={sourceIsPdf}
          currentPage={currentPage}
          numPages={effectiveNumPages}
          zoom={zoom}
          isTrialMode={garde ? garde.doc : isTrialMode}
          pagesVoilees={garde ? garde.pages : pagesVoilees}
          targetLang={targetLang}
          isTranslating={stream.isTranslating || !!suiviBiblio}
          pageStatuses={suiviBiblio?.etats ?? stream.pageStatuses}
          queuePosition={fluxDuDoc ? stream.queuePosition : suiviBiblio?.file?.ahead ?? null}
          queueEta={fluxDuDoc ? stream.queueEta : suiviBiblio?.file?.eta ?? null}
          readyPages={suiviBiblio?.pretes ?? stream.readyPages}
          previewRendering={previewLoading}
          fileMissing={!libraryDocId || !traductionManquante ? null
            : sourceManquante ? 'all' : 'translation'}
          translationError={stream.error}
          translationNotice={fluxDuDoc && (stream.notice || stream.isTranslating) ? stream.notice
            : docBiblio && STATUTS_REPRENABLES.includes(docBiblio.status) ? t(`story.stopped_${docBiblio.status}`)
            : apercuSature && libraryDocId ? t('library.service_busy')
            : texteAvis(docBiblio?.avis, t)}
          limitReached={stream.limitReached}
          creditsNeeded={stream.creditsNeeded}
          onBuyPages={(p) => setPayPages(p)}
          pagesCovered={stream.imagesNeeded ? null : stream.pagesCovered}
          imagesNeeded={stream.imagesNeeded}
          pagesLibres={pagesLibresAffichees}
          pagesNonPayees={pagesNonPayees}
          onBuyLibres={docCourant && translatedFilename
            ? () => acheterLibres(docCourant, translatedFilename) : undefined}
          onTranslateWithoutImages={() => {
            const cfg = lastConfigRef.current;
            if (cfg) handleStartTranslate({ ...cfg, images: false, coverOnly: false });
          }}
          creditsReason={stream.creditsReason}
          onTranslateCovered={() => {
            const cfg = lastConfigRef.current;
            if (cfg) handleStartTranslate({ ...cfg, coverOnly: true });
          }}
          focus={previewFocus}
          onStartTranslate={handleStartTranslate}
          onBack={handleBack}
          onUnlock={handleUnlock}
          onToggleFocus={toggleFocus}
          onStop={stream.isTranslating || (suiviBiblio && libraryJobId) ? handleStop : undefined}
          demarrage={stream.isTranslating && !stream.documentId && !suiviBiblio}
          onCopy={adminDoc?.copiable ? handleAdminCopy : undefined}
          copyBusy={copieEnCours}
          onZoomChange={changerZoom}
          ajustement={ajustement}
          onAjustementChange={setAjustement}
          onZoomAjuste={setZoom}
          rideau={rideau}
          onRideauChange={setRideau}
          onPageChange={setCurrentPage}
          onDownload={handleDownload}
          onDownloadOriginal={selectedFile || docSourceId || adminDoc ? handleDownloadOriginal : undefined}
          actionDocId={adminDoc?.docId ?? docCourant ?? null}
          actionOriginalId={adminDoc?.docId ?? libraryDocId ?? docSourceId ?? null}
          onRetranslate={docRetraduisible ? () => setARetraduire(docRetraduisible) : undefined}
          onPagesLoaded={setNumPages}
          onLibraryOpen={() => setShowLibrary(true)}
          scanPages={pagesIllisibles}
          imagesPanel={(
            <>
              <ScanPagesNotice
                key={`pages-${docIdPages ?? ''}`}
                pages={pagesIllisibles.pages}
                enCours={pagesIllisibles.enCours}
                provisoire={pagesIllisibles.provisoire}
                onPageChange={setCurrentPage}
              />
              {docImages && !suiviBiblio && !adminDoc ? (
                <DocumentImagesPanel
                  key={`images-${docImages}`}
                  docId={docImages}
                  load={getDocumentImages}
                  setOriginal={setImageOriginal}
                  onChanged={rafraichirRendu}
                />
              ) : null}
            </>
          )}
        />

        <PricingSection isAnnual={isAnnual} onAnnualChange={setIsAnnual} />

        <AboutSection />
      </main>
    </div>
  );
}
