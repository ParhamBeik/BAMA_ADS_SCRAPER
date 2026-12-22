/**
 * Six screens, one shell. Persian throughout, RTL from <html> — the direction
 * used to be set per page, so a screen that forgot it laid itself out backwards.
 *
 * Deployed instances require a session (see config/settings.py); `useAuth`
 * decides between the signed-out routes and the app shell, and the shell itself
 * never has to think about it again below this point.
 *
 * The chrome is one floating header (see components/AppHeader) rather than a
 * sidebar plus a title bar. The page title went with them: every screen already
 * says what it is, and the nav already says where you are.
 */
import { lazy, Suspense, useEffect, type ReactNode } from "react";
import { Link, Navigate, Route, Routes, useLocation, useNavigationType, useParams } from "react-router-dom";
import { useAuth } from "./auth";
import { AppHeader, AuthHeader, MobileNav } from "./components/AppHeader";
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
const Methodology = lazy(() =>
  import("./pages/Methodology").then((m) => ({ default: m.Methodology })),
);

export function App() {
  const { user, loading } = useAuth();

  // Measured, not assumed: rendering a tree optimistically from a stored
  // session hint and re-rendering when the real answer arrived cost 330ms of
  // extra blocking time and moved first paint *later*. The HTML shell already
  // paints (see index.html), so there is nothing to gain by rendering React
  // twice, and the blank moment this leaves is bounded by one API call.
  if (loading) return null;
  return user ? <AppShell /> : <AuthRoutes />;
}

/**
 * Where the reader was heading when they were asked to sign in.
 *
 * Module-scoped rather than router state: signing in swaps the whole route tree
 * — `AuthRoutes` unmounts and `AppShell` mounts at whatever URL the login form
 * was on — so nothing held in React survives the transition. It does not need
 * `sessionStorage` either, because `login` sets the user in place without a
 * page load, and this module is the same instance on both sides of the swap.
 *
 * Without it every shared link was discarded at the door: a link to one
 * listing, to a filtered board and to an analysis scope all three landed on the
 * front page with no way to tell they had been redirected.
 */
let intended: string | null = null;

function rememberIntent(pathname: string, search: string) {
  // Bare "/" is where a signed-in reader lands anyway, but "/?days=7" carries
  // a choice worth resuming. /login and /signup would bounce the reader
  // straight back out of the app.
  if ((pathname === "/" && !search) || pathname.startsWith("/login")
      || pathname.startsWith("/signup")) return;
  intended = pathname + search;
}

/**
 * Redirect to the remembered link, or to the front page.
 *
 * A route element and not an effect: `AppShell` mounts while the URL is still
 * `/login`, whose own route already renders a `<Navigate to="/">`. Two effects
 * both firing on that mount race — child effects run before parent ones, so the
 * front-page redirect won about half the time. Resolving it *inside* the route
 * that was going to redirect anyway removes the race instead of ordering it.
 *
 * `intended` is read during render and cleared in an effect, so React's
 * double-invoked render in development sees the same value twice rather than
 * consuming it on the first pass.
 */
function ResumeOrHome() {
  const target = intended;
  useEffect(() => { intended = null; }, []);
  return <Navigate to={target ?? "/"} replace />;
}

/**
 * Signed-out routes. Two real URLs rather than one screen with a toggle, so the
 * back button works and a signup link is shareable. Anything else redirects to
 * sign-in and does not 404 — a bookmark saved while logged in should land
 * somewhere sensible, and now it lands on the page it named.
 */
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
        {/* Public, and deliberately the only gated-looking route that is.
            It publishes how every number on the site is produced, including
            the models the promotion gate refused and why — a claim like that
            is worth nothing if a reader has to make an account to check it.
            It carries no user data and no listing data, only model metrics:
            the endpoint drops the coverage block precisely so that stays true.

            It gets the same header as the other two, because a signed-out
            reader arrives here from a shared link — there is no public page to
            come from any more — and otherwise has no way on to the product
            except the browser's back button. */}
        {/* The only signed-out route with page content rather than a centred
            form, so it is the only one that needs the shell's gutters: without
            them its unwrapped paragraphs sit flush against the viewport edge
            and the first card runs under the floating header. Same measurements
            as AppShell's <main>, so the page does not shift when a reader signs
            in; the extra top padding is what the header would have occupied if
            it were in flow. */}
        <Route
          path="/methodology"
          element={
            <>
              <AuthHeader to="/login" label="ورود" extraTo="/signup" extraLabel="ساخت حساب" />
              <main className="mx-auto max-w-[1280px] px-4 pt-20 pb-24 sm:px-6 lg:pb-16">
                <Lazy><Methodology /></Lazy>
              </main>
            </>
          }
        />
        <Route path="*" element={<RememberThenLogin />} />
      </Routes>
    </div>
  );
}

function RememberThenLogin() {
  const location = useLocation();
  rememberIntent(location.pathname, location.search);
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
            className="mx-auto max-w-[1280px] px-4 pt-2 pb-24 sm:px-6 lg:pb-16">
        <Routes>
          {/* Four tabs: home, price lookup, cars, mine. */}
          <Route path="/" element={<Lazy><Home /></Lazy>} />
          <Route path="/price" element={<Lazy><ModelExplorer /></Lazy>} />
          <Route path="/cars" element={<Lazy><Cars /></Lazy>} />
          <Route path="/mine" element={<Lazy><Mine /></Lazy>} />
          {/* Analyse and Budget answered price questions, so they are Price now. */}
          <Route path="/analyse" element={<Moved to="/price" />} />
          <Route path="/budget" element={<Moved to="/price" add={{ mode: "budget" }} />} />
          <Route path="/methodology" element={<Lazy><Methodology /></Lazy>} />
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
              user?.is_staff ? (
                <Lazy><Control /></Lazy>
              ) : (
                <Navigate to="/" replace />
              )
            }
          />
          {/* The two screens that used to live at these paths. A bookmark or a
              shared link from before the merge should land on the page that
              answers the same question, not on a redirect to the front page. */}
          <Route path="/market" element={<Moved to="/" />} />
          <Route path="/research" element={<Moved to="/price" />} />
          <Route path="/research/:modelId" element={<LegacyResearchRedirect />} />
          {/* Signed in, so the auth routes are meaningless here — but landing
              on one is exactly what happens after signing in, and it is where
              the link the reader actually asked for gets resumed. */}
          <Route path="/login" element={<ResumeOrHome />} />
          <Route path="/signup" element={<ResumeOrHome />} />
          {/* A mailed link has to work in a browser that is still signed in. */}
          <Route path="/reset-password" element={<Lazy><ResetPassword /></Lazy>} />
          <Route path="*" element={<NotFoundOrResume />} />
        </Routes>
      </main>
      <MobileNav />
    </div>
  );
}

/** A link remembered through sign-in resumes; any other unknown path says so. */
function NotFoundOrResume() {
  if (intended) return <ResumeOrHome />;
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
  const { pathname } = useLocation();
  const navigationType = useNavigationType();
  // Back/forward (POP) keeps the browser's restored offset, so returning from a
  // listing lands where the reader left the list.
  useEffect(() => {
    if (navigationType !== "POP") window.scrollTo(0, 0);
  }, [pathname, navigationType]);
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
