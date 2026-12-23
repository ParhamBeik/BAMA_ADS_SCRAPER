/**
 * Six screens, one shell. Persian throughout, RTL from <html> — the direction
 * used to be set per page, so a screen that forgot it laid itself out backwards.
 *
 * Anyone may browse: one shell serves visitors and members alike. Only `/mine`
 * and `/control` ask for an account, and the sign-in forms keep their own
 * chrome (`AuthRoutes`). Every API view declares the same split on the server.
 *
 * The chrome is one floating header (see components/AppHeader) rather than a
 * sidebar plus a title bar. The page title went with them: every screen already
 * says what it is, and the nav already says where you are.
 */
import { lazy, Suspense, useEffect, type ReactNode } from "react";
import { Link, Navigate, Route, Routes, useLocation, useNavigationType, useParams } from "react-router-dom";
import { useAuth } from "./auth";
import { AppHeader, AuthHeader, MobileNav } from "./components/AppHeader";
import { clearIntent, currentIntent, rememberIntent } from "./intent";
// Only Login stays eager. Home looked like the other obvious candidate and was
// the opposite: it imports the deal card, which imports the whole card tree, so
// an anonymous visitor on the login form was downloading the authenticated
// home page's dependencies to render an email field.
//
// Every one of the lazy routes below is wrapped in `<Lazy>`, and that is not
// decoration. Six of them were not, and the failure was silent and total: React
// has no fallback to show, so `#root` renders empty, and an empty root on this
// app is a black screen — `--bg` is `#14120f` in dark mode. Reproduced by
// failing one chunk request, which is a Tuesday on the connections these
// readers are on. Suspense covers the wait; the boundary in main.tsx covers the
// rejection, because a `lazy()` that never resolves throws rather than suspends.
import { Login } from "./pages/Login";

const Home = lazy(() => import("./pages/Home").then((m) => ({ default: m.Home })));

const Cars = lazy(() => import("./pages/Cars").then((m) => ({ default: m.Cars })));
const ModelExplorer = lazy(() =>
  import("./pages/ModelExplorer").then((m) => ({ default: m.ModelExplorer })),
);
const Signup = lazy(() => import("./pages/Signup").then((m) => ({ default: m.Signup })));
const ResetPassword = lazy(() =>
  import("./pages/ResetPassword").then((m) => ({ default: m.ResetPassword })),
);
const Mine = lazy(() => import("./pages/Mine").then((m) => ({ default: m.Mine })));
const ListingDetail = lazy(() =>
  import("./pages/ListingDetail").then((m) => ({ default: m.ListingDetail })),
);

const Control = lazy(() =>
  import("./pages/Control").then((m) => ({ default: m.Control })),
);
const Terms = lazy(() => import("./pages/Legal").then((m) => ({ default: m.Terms })));
const Privacy = lazy(() => import("./pages/Legal").then((m) => ({ default: m.Privacy })));
const Methodology = lazy(() =>
  import("./pages/Methodology").then((m) => ({ default: m.Methodology })),
);

/** The sign-in forms, which draw their own chrome instead of the shell's. */
const AUTH_PATHS = /^\/(login|signup|reset-password)\/?$/;

export function App() {
  const { user, loading } = useAuth();
  const { pathname } = useLocation();

  // Measured, not assumed: rendering a tree optimistically from a stored
  // session hint and re-rendering when the real answer arrived cost 330ms of
  // extra blocking time and moved first paint *later*. The HTML shell already
  // paints (see index.html), so there is nothing to gain by rendering React
  // twice, and the blank moment this leaves is bounded by one API call.
  if (loading) return null;
  return !user && AUTH_PATHS.test(pathname) ? <AuthRoutes /> : <AppShell />;
}

/**
 * Back to the page that asked for an account, or to the front page.
 *
 * A route element and not an effect: `AppShell` mounts while the URL is still
 * `/login`, whose own route renders this redirect. Two effects both firing on
 * that mount race — child effects run before parent ones, so the front-page
 * redirect won about half the time. Resolving it *inside* the route removes the
 * race instead of ordering it.
 *
 * The intent is read during render and cleared in an effect, so React's
 * double-invoked render in development sees the same value twice rather than
 * consuming it on the first pass.
 */
function ResumeOrHome() {
  const target = currentIntent();
  useEffect(clearIntent, []);
  return <Navigate to={target?.url ?? "/"} state={{ y: target?.y ?? 0 }} replace />;
}

/** Real URLs rather than one screen with a toggle, so the back button works and
 *  a signup link is shareable. */
function AuthRoutes() {
  return (
    // `relative`, because the signed-out controls are pinned to its top corner
    // rather than sitting in a header band above the form.
    <div className="relative">
      <Routes>
        <Route
          path="/login"
          element={<><AuthHeader to="/signup" label="ساخت حساب" /><Login /></>}
        />
        <Route
          path="/signup"
          element={<><AuthHeader to="/login" label="ورود" /><Lazy><Signup /></Lazy></>}
        />
        <Route
          path="/reset-password"
          element={<><AuthHeader to="/login" label="ورود" /><Lazy><ResetPassword /></Lazy></>}
        />
      </Routes>
    </div>
  );
}

/** A page that belongs to one person: ask who, then come back to it. */
function Private({ children }: { children: ReactNode }) {
  const { user } = useAuth();
  const { pathname, search } = useLocation();
  if (user) return children;
  rememberIntent(pathname + search, "خودروهای ذخیره‌شده و هشدارها در حساب شما نگه داشته می‌شوند.");
  return <Navigate to="/login" replace />;
}

/** The four tabs' code, fetched once the first screen has painted. Without it
 *  a tab's first visit waited on three chunk round trips in a row (~3 s on a
 *  phone link) before it even asked for data. Idle time cannot race the CSS
 *  the way `modulepreload` hints did (see vite.config). */
function usePrefetchTabs() {
  useEffect(() => {
    const later = window.requestIdleCallback ?? ((f: () => void) => window.setTimeout(f, 2000));
    later(() => {
      for (const load of [() => import("./pages/Home"), () => import("./pages/ModelExplorer"),
                          () => import("./pages/Cars"), () => import("./pages/Mine")]) {
        load().catch(() => {});
      }
    });
  }, []);
}

function AppShell() {
  const { user } = useAuth();
  usePrefetchTabs();

  return (
    <div className="min-h-dvh">
      {/* Keyboard users tabbed the whole floating header on every page before
          reaching any content. */}
      <a href="#main" className="skip-link">پرش به محتوای اصلی</a>
      <AppHeader />
      <ScrollToTop />
      <main id="main" tabIndex={-1}
            className="site-main mx-auto max-w-[1280px] px-4 pt-2 pb-8 sm:px-6">
        <Routes>
          {/* Four tabs: home, price lookup, cars, mine. */}
          <Route path="/" element={<Lazy><Home /></Lazy>} />
          <Route path="/price" element={<Lazy><ModelExplorer /></Lazy>} />
          <Route path="/cars" element={<Lazy><Cars /></Lazy>} />
          <Route path="/mine" element={<Private><Lazy><Mine /></Lazy></Private>} />
          {/* Analyse and Budget answered price questions, so they are Price now. */}
          <Route path="/analyse" element={<Moved to="/price" />} />
          <Route path="/budget" element={<Moved to="/price" add={{ mode: "budget" }} />} />
          <Route path="/methodology" element={<Lazy><Methodology /></Lazy>} />
          <Route path="/terms" element={<Lazy><Terms /></Lazy>} />
          <Route path="/privacy" element={<Lazy><Privacy /></Lazy>} />
          {/* Where the pages were before the four tabs, filters kept. */}
          <Route path="/models" element={<Moved to="/price" />} />
          <Route path="/pulse" element={<Moved to="/" />} />
          <Route path="/explore" element={<Moved to="/cars" />} />
          <Route path="/deals" element={<Moved to="/cars" add={{ deals: "1" }} />} />
          <Route path="/saved" element={<Moved to="/mine" />} />
          <Route path="/alerts" element={<Moved to="/mine" add={{ tab: "alerts" }} />} />
          <Route path="/account" element={<Moved to="/mine" add={{ tab: "account" }} />} />
          <Route path="/listing/:code" element={<Lazy><ListingDetail /></Lazy>} />
          <Route
            path="/control"
            element={
              <Private>
                {user?.is_staff ? <Lazy><Control /></Lazy> : <Navigate to="/" replace />}
              </Private>
            }
          />
          {/* The two screens that used to live at these paths. A bookmark or a
              shared link from before the merge should land on the page that
              answers the same question, not on a redirect to the front page. */}
          <Route path="/market" element={<Moved to="/" />} />
          <Route path="/research" element={<Moved to="/price" />} />
          <Route path="/research/:modelId" element={<LegacyResearchRedirect />} />
          {/* Only a member reaches these here (see `App`), so they are meaningless — but landing
              on one is exactly what happens after signing in, and it is where
              the link the reader actually asked for gets resumed. */}
          <Route path="/login" element={<ResumeOrHome />} />
          <Route path="/signup" element={<ResumeOrHome />} />
          {/* A mailed link has to work in a browser that is still signed in. */}
          <Route path="/reset-password" element={<Lazy><ResetPassword /></Lazy>} />
          <Route path="*" element={<NotFound />} />
        </Routes>
      </main>
      <footer className="site-foot">
        <Link to="/terms">شرایط استفاده</Link>
        <Link to="/privacy">حریم خصوصی</Link>
      </footer>
      <MobileNav />
    </div>
  );
}

function NotFound() {
  return (
    <div className="state">
      <strong>این صفحه پیدا نشد.</strong>
      <Link to="/" className="empty-action">رفتن به صفحه‌ی اصلی</Link>
    </div>
  );
}

/**
 * A new page starts at its top.
 *
 * Client-side routing keeps the window's scroll offset, so moving from the
 * bottom of one screen to another opened the second one mid-list. Keyed on the
 * path alone: a filter or page change rewrites only the query string and should
 * leave the reader where they are.
 */
function ScrollToTop() {
  const { pathname, state } = useLocation();
  const navigationType = useNavigationType();
  // Set by `ResumeOrHome`: signing in returns to the car the reader tapped.
  const y = (state as { y?: number } | null)?.y ?? 0;
  // Back/forward (POP) keeps the browser's restored offset, so returning from a
  // listing lands where the reader left the list.
  useEffect(() => {
    if (navigationType !== "POP") window.scrollTo(0, y);
  }, [pathname, navigationType, y]);
  return null;
}

/** An old address, sent to its tab with its query string intact. */
function Moved({ to, add }: { to: string; add?: Record<string, string> }) {
  const params = new URLSearchParams(useLocation().search);
  for (const [key, value] of Object.entries(add ?? {})) params.set(key, value);
  const query = params.toString();
  return <Navigate to={query ? `${to}?${query}` : to} replace />;
}

/** `/research/42` was the old per-model analysis URL; it is now a scope query. */
function LegacyResearchRedirect() {
  const { modelId } = useParams();
  return <Navigate to={modelId ? `/price?model=${modelId}` : "/price"} replace />;
}

function Lazy({ children }: { children: ReactNode }) {
  return <Suspense fallback={<p dir="rtl">در حال بارگذاری…</p>}>{children}</Suspense>;
}
