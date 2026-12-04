import { chargerPdfjs } from './pdfjs';
import { lireSuivi } from './lireSuivi';

/** Arrêt des lectures en cours d'un aperçu, partagé par ses versions
 *  successives (même cache) : `detruire()` fait céder les attentes
 *  `Retry-After`, sinon un deck quitté redemandait ses pages bien plus tard. */
const arrets = new WeakMap<object, AbortController>();
function arretDe(cache: object): AbortController {
  let arret = arrets.get(cache);
  if (!arret) { arret = new AbortController(); arrets.set(cache, arret); }
  return arret;
}

/** Fiche d'un aperçu découpé en pages (`GET …/partial/{job}/pages`). */
export interface FichePages {
  total: number;
  largeur: number;
  hauteur: number;
  pretes: number[];
  filigranees: number[];
  /** Version de chaque page prête : change quand le serveur la refait. */
  versions: Record<string, number>;
  /** Format de chaque page, `[largeur, hauteur]` (points), quand elles diffèrent (PDF). */
  tailles?: [number, number][];
}

/** Une page ouverte : le document pdf.js qui la porte et son numéro dedans.
 *  `partage` : le document est l'aperçu de secours, fermé avec l'aperçu
 *  seulement. */
interface PageOuverte { doc: any; page: number; partage?: boolean }

/** Pages déjà ouvertes, partagées par les fiches successives d'un même job.
 *  Clé : page, version et rendu (clair ou filigrané) ; `SECOURS` : l'aperçu
 *  entier du document, chargé une seule fois. Ordre d'insertion = ordre de
 *  dernière lecture : la première clé est la moins récemment lue. */
type Cache = Map<string, Promise<PageOuverte>>;
const SECOURS = 'secours';

/** Pages gardées ouvertes au plus (hors secours). Au-delà, la moins récemment
 *  lue est fermée ; relue, elle revient du cache HTTP (304). Le lecteur ne
 *  peint que la page affichée et prépare ses voisines : 24 laisse de la marge. */
export const MAX_PAGES_OUVERTES = 24;

/** Ordre de demande de chaque entrée : une version arrivée en retard ne ferme
 *  jamais une version demandée après elle. */
const ordre = new WeakMap<Promise<PageOuverte>, number>();
let demandes = 0;

function fermer(ouverte: Promise<PageOuverte>): void {
  ouverte.then(({ doc, partage }) => (partage ? undefined : doc.destroy()))
    .catch(() => { /* déjà fermé ou jamais ouvert */ });
}

/** Octets de l'aperçu entier du document enregistré (`null` : aucun). Sert,
 *  une fois la traduction finie, pour les pages que le serveur n'a pas rendues
 *  une à une et quand il a oublié le job et ses pages (30 min après la fin).
 *  Jamais pendant la traduction : l'aperçu entier n'y serait que partiel. */
export type Secours = (() => Promise<ArrayBuffer>) | null;

/**
 * Aperçu d'une présentation, servi page par page.
 *
 * Imite ce que le lecteur lit d'un document pdf.js (`numPages`, `getPage`) et
 * ne télécharge une page qu'à sa première demande, une seule fois par version.
 * Hérite de `Blob` pour traverser les composants qui transportent l'aperçu
 * sans changer leurs props : le voile d'essai et les pages périmées se
 * repèrent toujours à son identité. Ses octets ne sont jamais lus.
 */
export class ApercuPages extends Blob {
  readonly numPages: number;
  private readonly pretes: Set<number>;
  private readonly filigranees: Set<number>;

  constructor(
    readonly jobId: string,
    readonly fiche: FichePages,
    private readonly url: (n: number) => string,
    private readonly enTetes: () => Record<string, string>,
    private readonly secours: Secours = null,
    private readonly cache: Cache = new Map(),
    /** Traduction finie : le secours peut compléter les pages manquantes. */
    private readonly fini = false,
  ) {
    super([], { type: 'application/pdf' });
    this.numPages = fiche.total;
    this.pretes = new Set(fiche.pretes);
    this.filigranees = new Set(fiche.filigranees);
  }

  /** Même job, fiche plus récente. Rend `this` si rien n'a changé : l'aperçu
   *  garde alors son identité et le lecteur ne repeint rien. */
  avec(fiche: FichePages): ApercuPages {
    if (memeFiche(this.fiche, fiche)) return this;
    return new ApercuPages(this.jobId, fiche, this.url, this.enTetes, this.secours, this.cache, this.fini);
  }

  /** Même aperçu, traduction finie : les pages absentes de la fiche viennent
   *  de l'aperçu entier du document, s'il existe. */
  terminee(): ApercuPages {
    return new ApercuPages(this.jobId, this.fiche, this.url, this.enTetes, this.secours, this.cache, true);
  }

  /** Toutes les pages s'afficheront, même celles absentes de la fiche. */
  get complet(): boolean {
    return this.fini && this.secours !== null;
  }

  /** La page `n` a un contenu à montrer (sinon `getPage` rend une page vide). */
  estPrete(n: number): boolean {
    return this.pretes.has(n) || this.complet;
  }

  private cle(n: number): string {
    const rendu = this.filigranees.has(n) ? 'wm' : 'net';
    return `${n}:${this.fiche.versions[String(n)] ?? 0}:${rendu}`;
  }

  /** Ouvre (une fois) l'entrée `cle` du cache. Un échec n'y reste pas : la
   *  demande suivante réessaie. Une page ouverte remplace aussitôt ses
   *  versions précédentes (autre version ou autre rendu), qui sont fermées. */
  private memoriser(cle: string, charger: () => Promise<PageOuverte>): Promise<PageOuverte> {
    const deja = this.cache.get(cle);
    if (deja) {
      // Lue à l'instant : passe en fin d'ordre.
      this.cache.delete(cle);
      this.cache.set(cle, deja);
      return deja;
    }
    const p = charger();
    ordre.set(p, ++demandes);
    this.cache.set(cle, p);
    p.then(() => {
      if (cle !== SECOURS && this.cache.get(cle) === p) this.fermerAnciennes(cle, p);
    }, () => { if (this.cache.get(cle) === p) this.cache.delete(cle); });
    this.borner();
    return p;
  }

  /** Ferme les versions de la page de `cle` demandées avant `p`. */
  private fermerAnciennes(cle: string, p: Promise<PageOuverte>): void {
    const page = cle.slice(0, cle.indexOf(':') + 1);
    const rang = ordre.get(p) ?? 0;
    for (const [autre, ouverte] of [...this.cache]) {
      if (autre !== cle && autre.startsWith(page) && (ordre.get(ouverte) ?? 0) < rang) {
        this.cache.delete(autre);
        fermer(ouverte);
      }
    }
  }

  /** Ferme les pages les moins récemment lues au-delà de `MAX_PAGES_OUVERTES`. */
  private borner(): void {
    const pages = [...this.cache.keys()].filter((c) => c !== SECOURS);
    for (const cle of pages.slice(0, Math.max(0, pages.length - MAX_PAGES_OUVERTES))) {
      const ouverte = this.cache.get(cle)!;
      this.cache.delete(cle);
      fermer(ouverte);
    }
  }

  /** Page `n` dans l'aperçu entier du document (repli). */
  private depuisSecours(n: number, secours: () => Promise<ArrayBuffer>): Promise<PageOuverte> {
    return this.memoriser(SECOURS, async () => {
      const [buf, pdfjsLib] = await Promise.all([secours(), chargerPdfjs()]);
      return { doc: await pdfjsLib.getDocument({ data: buf }).promise, page: 1 };
    }).then(({ doc }) => ({ doc, page: n, partage: true }));
  }

  private ouvrir(n: number): Promise<PageOuverte> {
    const secours = this.fini ? this.secours : null;
    // Job déjà oublié par le serveur : inutile de redemander ses pages.
    if (secours && this.cache.has(SECOURS)) return this.depuisSecours(n, secours);
    return this.memoriser(this.cle(n), async () => {
      // Revalidée à chaque ouverture : 304 si la page n'a pas changé.
      // 429 : on attend le délai annoncé au lieu d'afficher une page en erreur.
      const res = await lireSuivi(this.url(n), this.enTetes, arretDe(this.cache).signal, { cache: 'no-cache' });
      if (res.status === 404 && secours) return this.depuisSecours(n, secours);
      if (!res.ok) throw new Error(`Page ${n} : ${res.status}`);
      const [buf, pdfjsLib] = await Promise.all([res.arrayBuffer(), chargerPdfjs()]);
      return { doc: await pdfjsLib.getDocument({ data: buf }).promise, page: 1 };
    });
  }

  /** Page `n` (1-based). Pas encore prête : une page vide au bon format, pour
   *  que les cadres gardent leur taille. */
  async getPage(n: number): Promise<any> {
    let ouverte: Promise<PageOuverte>;
    if (this.pretes.has(n)) ouverte = this.ouvrir(n);
    else if (this.fini && this.secours) ouverte = this.depuisSecours(n, this.secours);
    else {
      const [largeur, hauteur] = this.fiche.tailles?.[n - 1] ?? [this.fiche.largeur, this.fiche.hauteur];
      return pageVide(largeur, hauteur);
    }
    const { doc, page } = await ouverte;
    return doc.getPage(page);
  }

  /** Télécharge d'avance une page prête (voisine de la page affichée). */
  precharger(n: number): void {
    if (this.pretes.has(n)) this.ouvrir(n).catch(() => { /* réessayée à l'affichage */ });
  }

  /** Ferme tous les documents ouverts pour ce job (l'aperçu de secours,
   *  partagé par plusieurs pages, une seule fois). */
  detruire(): void {
    const fermes = new Set<any>();
    for (const ouverte of this.cache.values()) {
      ouverte.then(({ doc }) => {
        if (fermes.has(doc)) return;
        fermes.add(doc);
        return doc.destroy();
      }).catch(() => { /* déjà fermé ou jamais ouvert */ });
    }
    this.cache.clear();
    arrets.get(this.cache)?.abort();
    arrets.delete(this.cache);
  }
}

/** Fiche de l'original servi page par page. `entier` : le serveur ne découpe
 *  pas ce document (petit ou pas une présentation) ; `echec` : sa conversion
 *  a échoué. Dans les deux cas, le lecteur prend le PDF entier. */
export type FicheOriginal = FichePages & { entier?: boolean; echec?: boolean };

/**
 * Original d'un document enregistré, à lire page par page. Fichier vide : il
 * ne porte que les adresses de sa fiche et de ses pages, et de quoi obtenir
 * le PDF entier quand le serveur ne découpe pas ce document.
 */
export class SourcePages extends File {
  constructor(
    nom: string,
    /** Route de la fiche ; une page est `${chemin}/${n}`. */
    readonly chemin: string,
    /** Paramètres ajoutés aux deux routes (`?upload_id=…`), ou rien. */
    readonly requete: string,
    readonly repli: () => Promise<Blob | undefined>,
  ) {
    super([], nom, { type: 'application/pdf' });
  }

  get urlFiche(): string { return this.chemin + this.requete; }
  urlPage(n: number): string { return `${this.chemin}/${n}${this.requete}`; }
}

function memeFiche(a: FichePages, b: FichePages): boolean {
  const memes = (x: number[], y: number[]) => x.length === y.length && x.every((v, i) => v === y[i]);
  const memesTailles = (x?: [number, number][], y?: [number, number][]) =>
    x === y || (!!x && !!y && x.length === y.length
      && x.every((t, i) => t[0] === y[i][0] && t[1] === y[i][1]));
  return a.total === b.total && a.largeur === b.largeur && a.hauteur === b.hauteur
    && memesTailles(a.tailles, b.tailles) && memes(a.pretes, b.pretes) && memes(a.filigranees, b.filigranees)
    && a.pretes.every((n) => a.versions[String(n)] === b.versions[String(n)]);
}

function pageVide(largeur: number, hauteur: number) {
  return {
    getViewport: ({ scale }: { scale: number }) => ({ width: largeur * scale, height: hauteur * scale }),
    render: () => ({ promise: Promise.resolve(), cancel: () => { /* rien à annuler */ } }),
  };
}
