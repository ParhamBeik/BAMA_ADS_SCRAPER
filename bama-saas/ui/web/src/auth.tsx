/**
 * Session auth for the SPA.
 *
 * There is no token to store: the browser holds an HttpOnly sessionid cookie
 * that script cannot read, and this context just tracks whether
 * GET /api/auth/me/ currently says "logged in". That same call also bootstraps
 * the CSRF cookie (see MeView in apps/accounts/views.py), so it has to run once
 * before any POST/PATCH/DELETE can succeed — App renders nothing else until it
 * resolves.
 */
import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api, ApiError } from "./api";

export interface AuthUser {
  /** Empty for an account that was made with a phone code. */
  email: string;
  /** Masked by the server («0912•••4567»), empty when there is none. */
  phone?: string;
  is_staff: boolean;
}

interface AuthResponse extends Partial<AuthUser> {
  authenticated?: boolean;
  user?: AuthUser | null;
  features?: { ml?: boolean; password_reset?: boolean; phone_sign_in?: boolean };
}

interface AuthState {
  user: AuthUser | null;
  loading: boolean;
  /** Server switch `ML_ENABLED`; every learned-model surface hides when false. */
  mlEnabled: boolean;
  /** False until the server's mail settings are filled in. */
  resetEnabled: boolean;
  /** False until phone codes are switched on and can be sent. */
  phoneEnabled: boolean;
  /** Throws the server's own `ApiError`; see `phoneErrorText`. */
  phoneLogin: (phone: string, code: string) => Promise<void>;
  /** After an account change the server answered with the new account. */
  setUser: (user: AuthUser) => void;
  login: (email: string, password: string) => Promise<void>;
  register: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthState | null>(null);



export function AuthProvider({ children }: { children: ReactNode }) {
  const client = useQueryClient();
  const [user, setUser] = useState<AuthUser | null>(null);
  const [loading, setLoading] = useState(true);
  const [mlEnabled, setMlEnabled] = useState(false);
  const [resetEnabled, setResetEnabled] = useState(false);
  const [phoneEnabled, setPhoneEnabled] = useState(false);

  useEffect(() => {
    let cancelled = false;
    api
      .get<AuthResponse>("/api/auth/me/")
      .then((u) => {
        if (cancelled) return;
        setMlEnabled(u.features?.ml === true);
        setResetEnabled(u.features?.password_reset === true);
        setPhoneEnabled(u.features?.phone_sign_in === true);
        // Anonymous users receive the valid 200 envelope
        // `{authenticated: false, user: null}`. Keep accepting the legacy
        // top-level user shape so a rolling deploy cannot log out a live user.
        setUser(u.authenticated === false ? null : (u.user ?? (u as AuthUser)));
      })
      .catch(() => {
        if (cancelled) return;
        setUser(null);
      })
      .finally(() => !cancelled && setLoading(false));
    return () => {
      cancelled = true;
    };
  }, []);

  const login = useCallback(async (email: string, password: string) => {
    try {
      const u = await api.post<AuthUser>("/api/auth/login/", { email, password });
      setUser(u);
      // Same pages, fuller answers for a member. The old ones stay on screen
      // until the new ones land, so the reader's place in a list holds.
      void client.invalidateQueries();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        throw new Error("ایمیل یا گذرواژه نادرست است.");
      }
      if (err instanceof ApiError && err.status === 429) {
        throw new Error("تلاش بیش از حد. یک دقیقه صبر کنید و دوباره تلاش کنید.");
      }
      throw new Error("ورود ناموفق بود.");
    }
  }, [client]);

  const phoneLogin = useCallback(async (phone: string, code: string) => {
    setUser(await api.post<AuthUser>("/api/auth/phone/sign-in/", { phone, sms_code: code }));
    void client.invalidateQueries();
  }, [client]);

  const register = useCallback(async (email: string, password: string) => {
    try {
      const u = await api.post<AuthUser>("/api/auth/register/", { email, password });
      setUser(u);
      // Same pages, fuller answers for a member. The old ones stay on screen
      // until the new ones land, so the reader's place in a list holds.
      void client.invalidateQueries();
    } catch (err) {
      if (err instanceof ApiError && err.status === 400) {
        const body = err.body as { email?: string[]; password?: string[] } | undefined;
        throw new Error(body?.email?.[0] ?? body?.password?.[0] ?? "لطفاً اطلاعات واردشده را بررسی کنید.");
      }
      if (err instanceof ApiError && err.status === 429) {
        throw new Error("تلاش بیش از حد برای ثبت‌نام. یک دقیقه صبر کنید و دوباره تلاش کنید.");
      }
      throw new Error("ساخت حساب ناموفق بود.");
    }
  }, [client]);

  const logout = useCallback(async () => {
    await api.post("/api/auth/logout/").catch(() => {});
    setUser(null);
    // The shell stays up for a visitor, so one person's saved cars must not
    // wait in memory for the next one on this device.
    client.clear();
  }, [client]);

  const value = useMemo(
    () => ({ user, loading, mlEnabled, resetEnabled, phoneEnabled, phoneLogin, setUser,
             login, register, logout }),
    [user, loading, mlEnabled, resetEnabled, phoneEnabled, phoneLogin, login, register, logout],
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useMlEnabled(): boolean {
  return useAuth().mlEnabled;
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider.");
  return ctx;
}
