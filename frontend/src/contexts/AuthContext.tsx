import {
  createContext, useContext, useState, useEffect, useCallback,
  type ReactNode,
} from 'react';
import api, {
  setTokens, onTokensRefreshed, onForceLogout, jetonRefuse, attendre, ATTENTES_REPRISE_MS,
} from '../services/api';
import i18n from '../i18n';
import { messageServeur } from '../lib/erreurServeur';

export interface AuthUser {
  id: string;
  email: string;
  name: string | null;
  email_verified: boolean;
  avatar_url: string | null;
  plan: string;
  /** Fin de l'abonnement acheté (ISO) ; null = sans échéance. */
  plan_expires_at?: string | null;
  storage_used: number;
  storage_limit: number;
  /** Abonnement aux e-mails de nouveautés. */
  abonne_nouveautes?: boolean;
  /** Dernier passage sur les nouveautés (ISO) ; null = jamais. */
  nouveautes_vues_le?: string | null;
}

interface AuthState {
  user: AuthUser | null;
  loading: boolean;
  login: (email: string, turnstileToken?: string) => Promise<{ ok: boolean; error?: string }>;
  register: (email: string, name?: string, turnstileToken?: string) => Promise<{ ok: boolean; error?: string }>;
  verifyCode: (email: string, code: string) => Promise<{ ok: boolean; error?: string }>;
  resendVerification: (email: string) => Promise<void>;
  loginPassword: (email: string, password: string) => Promise<{ ok: boolean; error?: string }>;
  registerPassword: (email: string, password: string, name?: string, turnstileToken?: string) => Promise<{ ok: boolean; error?: string }>;
  forgotPassword: (email: string) => Promise<void>;
  resetPassword: (email: string, code: string, password: string) => Promise<{ ok: boolean; error?: string }>;
  googleAuth: (credential: string) => Promise<{ ok: boolean; error?: string }>;
  logout: () => Promise<void>;
  refreshUser: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);

const TOKENS_KEY = 'precis_tokens';

function loadTokens(): { access: string; refresh: string } | null {
  try {
    const raw = localStorage.getItem(TOKENS_KEY);
    if (!raw) return null;
    const { access_token, refresh_token } = JSON.parse(raw);
    if (access_token && refresh_token) return { access: access_token, refresh: refresh_token };
  } catch { /* ignoré */ }
  return null;
}

function saveTokens(access: string, refresh: string) {
  localStorage.setItem(TOKENS_KEY, JSON.stringify({ access_token: access, refresh_token: refresh }));
}

function clearTokens() {
  localStorage.removeItem(TOKENS_KEY);
  setTokens(null, null);
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);

  // Restaurer la session au montage
  useEffect(() => {
    onTokensRefreshed((access, refresh) => saveTokens(access, refresh));
    onForceLogout(() => { clearTokens(); setUser(null); });

    // Un autre onglet fait tourner le refresh token ou se déconnecte : sans
    // relire ses jetons, celui-ci serait refusé au prochain refresh.
    const onStorage = (e: StorageEvent) => {
      if (e.key !== TOKENS_KEY) return;
      const t = loadTokens();
      if (t) setTokens(t.access, t.refresh);
      else { setTokens(null, null); setUser(null); }
    };
    window.addEventListener('storage', onStorage);

    // Seul un jeton refusé déconnecte. Un 5xx ou une coupure réseau (serveur
    // qui redémarre) effaçait les jetons : on réessaie, et s'il ne revient pas,
    // les jetons restent pour qu'un rechargement reconnecte sans code.
    let annule = false;
    (async () => {
      const tokens = loadTokens();
      if (!tokens) { setLoading(false); return; }
      setTokens(tokens.access, tokens.refresh);
      for (let essai = 0; !annule; essai++) {
        const res = await api.get('/api/auth/me').catch(() => null);
        if (annule) return;
        if (res?.ok) { setUser(res.data as AuthUser); break; }
        if (res && jetonRefuse(res.status)) { clearTokens(); break; }
        if (essai >= ATTENTES_REPRISE_MS.length) break;
        await attendre(ATTENTES_REPRISE_MS[essai]);
      }
      if (!annule) setLoading(false);
    })();
    return () => { annule = true; window.removeEventListener('storage', onStorage); };
  }, []);

  const login = useCallback(async (email: string, turnstileToken?: string) => {
    const res = await api.post('/api/auth/login', { email, turnstile_token: turnstileToken });
    if (!res.ok) return { ok: false, error: messageServeur(res.data, i18n.t('auth.err_generic')) };
    return { ok: true }; // code envoyé, pas encore connecté
  }, []);

  const register = useCallback(async (email: string, name?: string, turnstileToken?: string) => {
    const res = await api.post('/api/auth/register', { email, name, turnstile_token: turnstileToken });
    if (!res.ok) return { ok: false, error: messageServeur(res.data, i18n.t('auth.err_generic')) };
    return { ok: true }; // code envoyé
  }, []);

  const verifyCode = useCallback(async (email: string, code: string) => {
    const res = await api.post('/api/auth/verify-email', { email, code });
    if (!res.ok) return { ok: false, error: messageServeur(res.data, i18n.t('auth.err_code_invalid')) };
    const d = res.data as any;
    saveTokens(d.access_token, d.refresh_token);
    setTokens(d.access_token, d.refresh_token);
    setUser(d.user);
    return { ok: true };
  }, []);

  const resendVerification = useCallback(async (email: string) => {
    await api.post('/api/auth/resend-verification', { email });
  }, []);

  /** Ouvre la session immédiatement — aucun aller-retour par la boîte mail. */
  const loginPassword = useCallback(async (email: string, password: string) => {
    const res = await api.post('/api/auth/login-password', { email, password });
    if (!res.ok) return { ok: false, error: messageServeur(res.data, i18n.t('auth.err_credentials')) };
    const d = res.data as any;
    saveTokens(d.access_token, d.refresh_token);
    setTokens(d.access_token, d.refresh_token);
    setUser(d.user);
    return { ok: true };
  }, []);

  /** Inscription avec mot de passe : l'email reste à vérifier par code. */
  const registerPassword = useCallback(async (email: string, password: string, name?: string, turnstileToken?: string) => {
    const res = await api.post('/api/auth/register-password', { email, password, name, turnstile_token: turnstileToken });
    if (!res.ok) return { ok: false, error: messageServeur(res.data, i18n.t('auth.err_generic')) };
    return { ok: true }; // code envoyé
  }, []);

  const forgotPassword = useCallback(async (email: string) => {
    await api.post('/api/auth/forgot-password', { email });
  }, []);

  /** Nouveau mot de passe contre un code reçu par email → session ouverte. */
  const resetPassword = useCallback(async (email: string, code: string, password: string) => {
    const res = await api.post('/api/auth/reset-password', { email, code, password });
    if (!res.ok) return { ok: false, error: messageServeur(res.data, i18n.t('auth.err_code_invalid')) };
    const d = res.data as any;
    saveTokens(d.access_token, d.refresh_token);
    setTokens(d.access_token, d.refresh_token);
    setUser(d.user);
    return { ok: true };
  }, []);

  const googleAuth = useCallback(async (credential: string) => {
    const res = await api.post('/api/auth/google', { credential });
    if (!res.ok) return { ok: false, error: messageServeur(res.data, i18n.t('auth.err_google')) };
    const d = res.data as any;
    saveTokens(d.access_token, d.refresh_token);
    setTokens(d.access_token, d.refresh_token);
    setUser(d.user);
    return { ok: true };
  }, []);

  const logout = useCallback(async () => {
    try { await api.post('/api/auth/logout'); } catch { /* ignoré */ }
    clearTokens();
    setUser(null);
  }, []);

  const refreshUser = useCallback(async () => {
    const res = await api.get('/api/auth/me');
    if (!res.ok) return;
    // Profil inchangé → même objet : sans cela chaque relecture (ouverture du
    // tiroir de compte, notamment) re-rendait toute l'application en plein
    // milieu de l'animation.
    const frais = res.data as AuthUser;
    setUser(prev => (prev && JSON.stringify(prev) === JSON.stringify(frais) ? prev : frais));
  }, []);

  return (
    <AuthContext.Provider value={{
      user, loading, login, register, verifyCode, resendVerification,
      loginPassword, registerPassword, forgotPassword, resetPassword,
      googleAuth, logout, refreshUser,
    }}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used within AuthProvider');
  return ctx;
}
