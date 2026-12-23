/**
 * Where a reader was when they were asked for an account, and why.
 *
 * Module-scoped, not router state: the sign-in and sign-up forms are their own
 * routes and a reader may move between the two. `login` sets the user in place
 * without a page load, so this is the same instance on both sides.
 */
import { useCallback } from "react";
import { useLocation, useNavigate } from "react-router-dom";

export interface Intent {
  url: string;
  /** Scroll offset, so a card saved from the middle of a list is found again. */
  y: number;
  reason?: string;
}

let intended: Intent | null = null;

export const currentIntent = () => intended;
export const clearIntent = () => { intended = null; };

export function rememberIntent(url: string, reason?: string, y = 0) {
  // These would send the reader straight back out of the app.
  if (/^\/(login|signup|reset-password)\b/.test(url)) return;
  intended = { url, y, reason };
}

/** Ask for an account now, and come back to this exact place afterwards. */
export function useAskAccount() {
  const { pathname, search } = useLocation();
  const navigate = useNavigate();
  return useCallback((reason?: string) => {
    rememberIntent(pathname + search, reason, window.scrollY);
    navigate("/login");
  }, [pathname, search, navigate]);
}
