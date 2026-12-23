/**
 * Shared presentation pieces.
 *
 * Two of these carry product decisions rather than styling:
 *
 * `Provenance` renders the envelope every research answer ships with. It is not
 * optional chrome — these numbers come from a crawl that can be incomplete, and a
 * survival curve computed across a coverage hole reads crawler downtime as cars
 * leaving the market. If the data is stale the user sees that next to the number.
 *
 * `Async` makes "we do not have enough clean data for this" a first-class result
 * rather than an error or, worse, an empty chart that looks like zero.
 */
import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Database, ExternalLink, Heart, Info } from "lucide-react";
import { Link } from "react-router-dom";
import { ApiError, api, type Envelope, type Paginated } from "./api";
import { useAuth } from "./auth";
import { useAskAccount } from "./intent";
import { fa, faDateTime, latinDigits, num, parseAmount, pct, since, toman, tomanRange } from "./format";

/**
 * What a cohort flag means, in the language the rest of the page is in.
 *
 * Shared because Explorer and ListingDetail both render the same flags, and the
 * detail page used to print the raw `price_outlier_low` string.
 */
export const FLAG_LABEL: Record<string, string> = {
  price_outlier_low: "خیلی پایین‌تر از مشابه‌ها — دلیلش را بررسی کنید",
  price_outlier_high: "خیلی بالاتر از مشابه‌ها",
  // Kept out of every price range; the listing itself stays visible.
  suspect_installment_price: "احتمالاً پیش‌پرداخت اقساطی است، نه قیمت کامل",
  suspect_misfiled: "شاید در تیپ یا سال اشتباهی ثبت شده باشد",
  // Hidden from the listings; seen only on a directly opened ad.
  price_implausible: "این قیمت احتمالاً درست نیست: پیش‌پرداخت یا صفرِ کم و زیاد",
};

/**
 * The link out to the real ad on bama.ir.
 *
 * `Ad.url` holds a site-relative path, so anything rendering it straight into
 * an href resolved against our own origin and dead-ended inside the SPA — the
 * Telegram alerts had a working link and the website never did. The backend now
 * serves `bama_url` absolute; this is the one place that renders it, so the
 * "opens elsewhere" affordance cannot go missing on one screen.
 */
export function BamaLink({
  href,
  className = "btn",
  children = "مشاهده در باما",
}: {
  href?: string;
  className?: string;
  children?: ReactNode;
}) {
  if (!href) return null;
  return (
    <a
      className={className}
      href={href}
      target="_blank"
      rel="noreferrer"
      // Stops the click from also selecting the card it sits on.
      onClick={(e) => e.stopPropagation()}
    >
      <ExternalLink size={13} aria-hidden /> {children}
    </a>
  );
}

/**
 * A listing photo, or a graceful gap where one should be.
 *
 * Bama's CDN 500s on a small fraction of its own images, and a card-first layout
 * turns that into a grid of broken-image icons. `onError` drops the element so
 * the thumb's own background shows instead. Shared by both card grids because
 * they hit the same CDN.
 */
export function Thumb({ src, children }: { src?: string; children?: ReactNode }) {
  const [failed, setFailed] = useState(false);
  return (
    <div className="thumb">
      {src && !failed ? (
        <img src={src} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />
      ) : (
        <div className="thumb-fallback">بدون تصویر</div>
      )}
      {children}
    </div>
  );
}


/**
 * A number field that a Persian keyboard can actually fill.
 *
 * `<input type="number">` accepts ASCII digits only: a Persian digit never
 * reaches `value`, which stays empty while the user watches themselves type. On
 * the budget screen the placeholder was «مثلاً ۱۰۰۰۰۰۰۰۰۰» — the field was
 * demonstrating the one input it would silently refuse. Every numeric field in
 * this app is filled by a Persian-speaking audience, so all of them use this.
 *
 * `text` plus `inputMode="numeric"` keeps the phone keypad and gives up the
 * spinner and native `min`/`max`, neither of which was load-bearing: the ranges
 * are stated in the copy beside each field and enforced by the API.
 */
export function NumberInput({
  onChange, onBlur, ...rest
}: Omit<React.ComponentProps<"input">, "type" | "min" | "max">) {
  // Rewrite the element's own value before React reads it, so a controlled
  // parent and an uncontrolled `defaultValue`/`onBlur` field both see ASCII.
  const toLatin = (el: HTMLInputElement) => {
    const next = latinDigits(el.value);
    if (next !== el.value) el.value = next;
  };
  // «800 میلیون» becomes 800000000 when the field is left; a controlled parent
  // hears it through `onChange` too, or its state would keep the words.
  const toNumber = (el: HTMLInputElement) => {
    if (!/[^\d.]/.test(el.value)) return false;
    const n = parseAmount(el.value);
    el.value = n == null ? "" : String(n);
    return true;
  };
  return (
    <input
      {...rest}
      type="text"
      inputMode="numeric"
      onChange={(e) => { toLatin(e.currentTarget); onChange?.(e); }}
      onBlur={(e) => {
        toLatin(e.currentTarget);
        if (toNumber(e.currentTarget)) onChange?.(e as unknown as React.ChangeEvent<HTMLInputElement>);
        onBlur?.(e);
      }}
    />
  );
}

/** Scraped text, isolated from its neighbours. Any Persian letter makes it RTL:
 *  `dir="auto"` reads only the first strong letter, so «207 TU5 دنده ای» came out
 *  left-to-right and in a different word order from «206 دنده ای» beside it.
 *  Inside an RTL name a Latin model code stays one left-to-right unit, so
 *  «207 TU5P» is not printed as «TU5P 207». */
export function Fa({ children }: { children: ReactNode }) {
  const parts = [children].flat();
  const text = parts.filter((c) => typeof c === "string" || typeof c === "number").join(" ");
  const rtl = /[\u0600-\u06FF]/.test(text);
  return (
    <span className="fa" dir={rtl ? "rtl" : "auto"}>
      {rtl ? parts.map((c, i) => (typeof c === "string" ? <Fragment key={i}>{isolateLatin(c)}</Fragment> : c)) : children}
    </span>
  );
}

/** Latin-and-digit runs that contain a Latin letter («207 TU5P», «EF7», «V4»),
 *  each wrapped in an LTR <bdi>. Pure numbers are left to the bidi algorithm. */
export function isolateLatin(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(/[A-Za-z0-9][A-Za-z0-9.\-]*(?:\s+[A-Za-z0-9][A-Za-z0-9.\-]*)*/g)) {
    if (!/[A-Za-z]/.test(m[0])) continue;
    if (m.index > last) out.push(text.slice(last, m.index));
    out.push(<bdi key={m.index} dir="ltr">{m[0]}</bdi>);
    last = m.index + m[0].length;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}


export function Card({
  title,
  children,
  action,
}: {
  title?: string;
  children: ReactNode;
  action?: ReactNode;
}) {
  return (
    <section className="card">
      {(title || action) && (
        <header className="card-head">
          {title && <h3 className="card-title">{title}</h3>}
          {action}
        </header>
      )}
      {children}
    </section>
  );
}

/**
 * The one place an explanation may live.
 *
 * Screens show numbers, controls and short tags; every sentence that explains
 * how a number was made sits behind this tap, closed by default, so the page
 * reads at a glance and the reasoning is one tap away. Native <details>: it
 * opens with a tap or the keyboard and needs no state.
 */
export function HowWeKnow({ children, label = "چطور می‌دانیم؟" }: {
  children: ReactNode;
  label?: string;
}) {
  return (
    <details className="how-we-know">
      <summary><Info size={12} aria-hidden /> {label}</summary>
      <div className="how-we-know-body">{children}</div>
    </details>
  );
}

export function Stat({
  label,
  value,
  sub,
  tone,
}: {
  label: string;
  value: ReactNode;
  sub?: ReactNode;
  tone?: "up" | "down" | "warn";
}) {
  return (
    <Card title={label}>
      {/* A verdict in words, not a number: the mono face gave every space a
          digit's width and spread «رو به بالا» apart. */}
      <div className={`stat ${tone ?? ""}${typeof value === "string" && /[\u0600-\u06FF]/.test(value) ? " stat-words" : ""}`}>{value}</div>
      {sub && <div className="stat-sub">{sub}</div>}
    </Card>
  );
}

/**
 * @param compact Drop the coverage half and keep only when-and-how.
 *
 * Coverage describes the crawl, not the panel, so every panel on a page
 * repeats the identical sentence — the home page printed the same warning
 * strip five times. One panel per page carries the full version and the rest
 * are compact, which keeps each panel's own vintage visible without turning a
 * warning into wallpaper.
 */
export function Provenance({
  envelope, compact = false,
}: { envelope?: Partial<Envelope>; compact?: boolean }) {
  if (!envelope?.coverage) return null;
  const { coverage, as_of, methodology_version } = envelope;
  if (compact) {
    return (
      <div className="provenance">
        {as_of && <span>تا {faDateTime(as_of)}</span>}
        {methodology_version != null && <MethodologyLink version={methodology_version} />}
      </div>
    );
  }
  return (
    <div className="provenance">
      {/* The two facts that change how the numbers above should be read, before
          the facts about how they were computed. During the 2026-08-16 block the
          catalog was frozen for six hours and this strip still only reported a
          cheerful listing count. */}
      {coverage.source_blocked && (
        <span className="badge warn">
          <AlertTriangle size={11} /> باما پاسخ نمی‌دهد
        </span>
      )}
      {coverage.removal_detection_paused && (
        <span className="badge warn">
          <AlertTriangle size={11} /> تشخیص حذف متوقف
        </span>
      )}
      <Database size={13} />
      {coverage.complete_sweep ? (
        <span>
          {num(coverage.ads_covered)} آگهی، آخرین بررسی{" "}
          {since(coverage.age_hours)}
        </span>
      ) : (
        <span className="warn">
          پوشش ناقص
        </span>
      )}
      {coverage.stale && (
        <span className="badge warn">
          <AlertTriangle size={11} /> قدیمی
        </span>
      )}
      {as_of && <span>· تا {faDateTime(as_of)}</span>}
      {methodology_version != null && <MethodologyLink version={methodology_version} />}
      {/* The consequences behind the tags, reachable by tap and keyboard. */}
      {(coverage.source_blocked || coverage.removal_detection_paused
        || !coverage.complete_sweep) && (
        <HowWeKnow label="یعنی چه؟">
          {coverage.source_blocked && <p>این اعداد تا وصل شدن دوباره به باما به‌روز نمی‌شوند.</p>}
          {coverage.removal_detection_paused && (
            <p>ممکن است آگهی فروخته‌شده هنوز فعال نشان داده شود.</p>
          )}
          {!coverage.complete_sweep && (
            <p>هیچ بررسی کاملی ثبت نشده؛ این اعداد ممکن است تنها بخشی از بازار را پوشش دهند.</p>
          )}
        </HowWeKnow>
      )}
    </div>
  );
}

/**
 * The version badge, as a link to the page that explains what it is a version of.
 *
 * This string has been printed on every research answer on the site since the
 * envelope shipped, and until the model cards existed it pointed at nothing —
 * a version number with no document behind it, which is a claim of rigour
 * rather than evidence of it. Now it goes somewhere.
 */
function MethodologyLink({ version }: { version: number }) {
  return (
    <span>
      ·{" "}
      <Link to="/methodology" title={`روش محاسبه اعداد این صفحه (نسخه ${version})`}>
        روش محاسبه
      </Link>
    </span>
  );
}

/** The real span an index answer covers, which is not always the one asked for. */
interface IndexWindow {
  requested_days: number;
  days: number;
  clamped: boolean;
}

/** What an index series stands on, and whether that is enough to say so. */
export interface IndexSample {
  cohort_count: number;
  ad_count: number;
  thin: boolean;
  min_cohorts: number;
  low_coverage_days: number;
  max_gap_days: number;
}

/**
 * Everything about this series that changes how its number should be read.
 *
 * Not decoration and not a footnote: the front page's headline move was mostly
 * one step across a four-day crawler hole, and the same request for "one year"
 * and "90 days" returned the identical 44 points and the identical figure with
 * nothing on screen saying so. The Analyse page disclosed its short window and
 * this one did not — the same data at two levels of honesty.
 */
export function SeriesCaveats({
  window, sample,
}: { window: IndexWindow; sample?: IndexSample }) {
  const notes: string[] = [];
  const tags: string[] = [];
  if (window.clamped) {
    tags.push(`فقط ${fa(window.days)} روز سابقه`);
    notes.push(
      `سابقه شاخص ${fa(window.days)} روز است (نه ${fa(window.requested_days)} روز درخواستی).`,
    );
  }
  if (sample?.low_coverage_days) {
    tags.push(`${fa(sample.low_coverage_days)} روز کم‌پوشش`);
    notes.push(
      `${fa(sample.low_coverage_days)} روز کم‌پوشش از محاسبه کنار گذاشته شده است.`,
    );
  }
  if (sample && sample.max_gap_days > 1) {
    tags.push(`فاصله‌ی ${fa(sample.max_gap_days)} روزه`);
    notes.push(
      `بزرگ‌ترین فاصله میان دو نقطه ${fa(sample.max_gap_days)} روز است (حرکت چند روز در یک گام).`,
    );
  }
  if (sample?.thin) {
    tags.push("نمونه کم");
    notes.push(
      `بر پایه ${fa(sample.cohort_count)} دسته (کمتر از حد نصاب ${fa(sample.min_cohorts)} دسته).`,
    );
  }
  if (!notes.length) return null;
  return (
    <div>
      <div className="row" style={{ gap: 4 }}>
        {tags.map((t) => (
          <span key={t} className="badge warn"><AlertTriangle size={11} /> {t}</span>
        ))}
      </div>
      <HowWeKnow label="چرا؟">{notes.map((n) => <p key={n}>{n}</p>)}</HowWeKnow>
    </div>
  );
}

/**
 * Sample size as three dots.
 *
 * The confidence tier is the difference between "12% off, forty peers" and
 * "40% off, three peers", and it was rendered as an English word in a Persian
 * table. Filled dots are read without reading.
 */
export function ConfidenceDots({ tier }: { tier?: string | null }) {
  const filled = tier === "high" ? 3 : tier === "medium" ? 2 : tier === "low" ? 1 : 0;
  if (!filled) return <span className="dots">—</span>;
  const label = {
    high: "اعتبار زیاد — بر پایه 40 آگهی مشابه یا بیشتر",
    medium: "اعتبار متوسط — بر پایه 15 تا 39 آگهی مشابه",
    low: "اعتبار کم — بر پایه 8 تا 14 آگهی مشابه",
  }[tier as "high" | "medium" | "low"];
  return (
    <span className={`dots ${tier}`} title={label} aria-label={label}>
      {"●".repeat(filled)}
      {"○".repeat(3 - filled)}
    </span>
  );
}

/**
 * Loading, error, empty, unavailable and stale — all explicit.
 *
 * `unavailable` is the interesting one: the backend refuses to compute a number
 * from too little data and says why. Rendering that as an error would be wrong
 * (nothing failed) and rendering an empty chart would be worse (it reads as
 * zero).
 */
export function Async<T>({
  query,
  children,
  empty,
  shape = "block",
}: {
  query: { isLoading: boolean; error: unknown; data: T | undefined };
  children: (data: T) => ReactNode;
  empty?: string;
  /** Match the placeholder to what will land, so the page stops jumping. */
  shape?: "block" | "table" | "chart" | "cards";
}) {
  // Sized for what typically lands, not for the worst case. Six card
  // placeholders reserved ~1,260px on «اعلان‌ها», where a fresh account's feed
  // lands as one sentence — the page then snapped upward by more than a
  // screen-height. Three is closer to what a first screenful actually holds,
  // and under-reserving grows the page downward, which is the gentler error.
  const reserved = shape === "table" ? 260 : shape === "chart" ? 240 : 120;

  if (query.isLoading) {
    if (shape === "cards") {
      return (
        <div className="card-grid" aria-busy="true">
          {Array.from({ length: 4 }, (_, i) => (
            <div key={i} className="skeleton" style={{ height: 210 }} />
          ))}
        </div>
      );
    }
    return <div className="skeleton" style={{ height: reserved }} aria-busy="true" />;
  }
  if (query.error) {
    return <div className="state error">{humanError(query.error)}</div>;
  }
  const data = query.data as (T & { available?: boolean; reason?: string }) | undefined;
  if (!data) return <div className="state">{empty ?? "چیزی برای نمایش نیست."}</div>;

  if (data.available === false) {
    return (
      <div className="state">
        <AlertTriangle size={16} />{" "}
        <strong>{reasonTitle(data.reason)}</strong>
        <div style={{ marginTop: 4 }}>{humanReason(data.reason)}</div>
      </div>
    );
  }
  return <>{children(data)}</>;
}

/**
 * A failed request, in the language the rest of the screen is in.
 *
 * DRF's `detail` is English written for an API client — "No Ad matches the
 * given query.", "A live fetch is already running." — and it was being rendered
 * straight into the page, twice on the listing screen. Status code first,
 * because that is the part with a reliable meaning; the server's own sentence
 * is only shown when there is nothing better to say, and never on a 5xx, where
 * it is a stack-trace fragment.
 */
/** Take something away at once, and offer it back for a few seconds. */
export function useUndo() {
  const [undo, setUndo] = useState<{ label: string; restore: () => Promise<unknown> } | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  const offer = (label: string, restore: () => Promise<unknown>) => {
    clearTimeout(timer.current);
    setUndo({ label, restore });
    timer.current = setTimeout(() => setUndo(null), 7000);
  };
  useEffect(() => () => clearTimeout(timer.current), []);
  const bar = undo && (
    <div role="status" className="undo-bar">
      <span>{undo.label}</span>
      <button type="button" onClick={() => { const u = undo; setUndo(null); void u.restore(); }}>
        بازگردانی
      </button>
    </div>
  );
  return { offer, bar };
}

export function humanError(error: unknown): string {
  const status = error instanceof ApiError ? error.status : 0;
  // The search limit and the query time limit each say what to do next.
  if (error instanceof ApiError && (status === 429 || status === 503)
      && /^[؀-ۿ]/.test(error.detail)) return error.detail;
  if (status === 404) return "پیدا نشد — شاید حذف شده یا نشانی اشتباه است.";
  if (status === 400) return "درخواست نامعتبر بود.";
  if (status === 401 || status === 403) return "برای دیدن این بخش باید وارد شوید.";
  if (status === 409) return "این کار همین حالا در حال اجراست.";
  if (status === 429) return "درخواست‌ها بیش از حد مجاز بود — کمی بعد دوباره تلاش کنید.";
  if (status >= 500) return "خطایی در سرور رخ داد. کمی بعد دوباره تلاش کنید.";
  if (error instanceof ApiError && /^[؀-ۿ\s]/.test(error.detail)) {
    return error.detail;  // already Persian: the backend meant it for a reader
  }
  return "ارتباط با سرور برقرار نشد.";
}

/**
 * The headline over a refusal.
 *
 * Almost every `available: false` really is a data shortage, so that is the
 * default. The budget search is not: it ran fine and the answer was "no car
 * costs that", which "not enough data yet" turned into a bug report about the
 * crawler.
 */
function reasonTitle(reason?: string): string {
  if (reason === "nothing_in_range") return "چیزی در این محدوده نیست.";
  return "هنوز داده کافی برای این محاسبه وجود ندارد.";
}

function humanReason(reason?: string): string {
  switch (reason) {
    case "insufficient_episodes":
      return "آگهی‌های پایان‌یافته این دسته برای تخمین مدت فروش کم است.";
    case "insufficient_clean_history":
      // Not an error and not an empty cohort: removal dates recorded before the
      // crawl was reliable measured the sweep schedule rather than the market,
      // so they are excluded until enough trustworthy history accumulates.
      return "سابقه قابل اتکا هنوز کافی نیست — مدت ماندن در بازار تنها برای آگهی‌هایی شمرده می‌شود که پس از اصلاح خزنده دیده شده‌اند.";
    case "insufficient_peers":
      return "آگهی‌های مشابه برای قیمت‌گذاری این خودرو کم است.";
    case "insufficient_years":
      return "سال‌های ساخت دارای داده، برای رسم نمودار افت قیمت کافی نیست.";
    case "insufficient_listings":
      return "تعداد آگهی‌های این دسته کم است.";
    case "window_exceeds_clean_history":
      // The crawler's removal detection only became trustworthy on a known
      // date; a window reaching back past it would measure the sweep schedule
      // rather than the market.
      return "بازه انتخاب‌شده از سابقه قابل اتکای ما بلندتر است — بازه کوتاه‌تری را انتخاب کنید.";
    case "insufficient_index_history":
      // Not "no data": the series exists, it is just younger than the window
      // being asked about, and it fills in on its own each day.
      return "سابقه شاخص هنوز به اندازه بازه انتخاب‌شده نیست — بازه کوتاه‌تری را امتحان کنید.";
    case "unknown_or_unverified_ad":
      return "این آگهی ناشناخته است یا از بررسی صحت داده عبور نکرده است.";
    case "no_price_baseline":
      return "مبنای قیمتی قابل استفاده‌ای برای این دسته وجود ندارد.";
    // The learned layer refuses in three distinguishable ways, and the
    // difference matters to whoever is reading: one is a deployment state, one
    // is a decision the promotion gate made, and one is just "not yet".
    case "ml_unavailable":
      return "لایه‌ی یادگیرنده روی این نصب فعال نیست.";
    case "no_active_model":
      return "هنوز هیچ مدلی از دروازه‌ی ارزیابی عبور نکرده — تا وقتی مدلی از روش آماری فعلی بهتر نباشد، چیزی نمایش داده نمی‌شود.";
    case "no_models_trained":
      return "هنوز مدلی آموزش ندیده است.";
    case "not_scored":
      return "این آگهی هنوز با مدل‌های فعال امتیازدهی نشده است.";
    case "insufficient_rows":
      return "تعداد آگهی‌ها برای آموزش یک مدل قابل اتکا کافی نیست.";
    case "insufficient_scored_rows":
      return "تعداد آگهی‌های امتیازدهی‌شده برای سنجش این مدل کافی نیست.";
    case "no_training_boundary":
      // No fitted model has a recorded train/test cutoff yet, so "drift since
      // training" has no date to measure from.
      return "مرز زمانی آموزش این مدل ثبت نشده، پس رانش را نمی‌توان اندازه گرفت.";
    // The budget search finding nothing is not a data shortage — it is an
    // answer. Saying "not enough data" sent people off to check the crawler
    // when the truth was that no car costs what they typed.
    case "nothing_in_range":
      return "در این بودجه آگهی فعالی پیدا نشد — مبلغ بالاتری را امتحان کنید.";
    case "missing_model_or_price":
      return "این آگهی مدل یا قیمت مشخصی ندارد، پس قابل قیمت‌گذاری نیست.";
    case "incomplete_scope":
      return "دامنه این دنبال‌کردن ناقص است — دوباره از صفحه تحلیل انتخابش کنید.";
    case "market_scope":
      return "روند قیمت برای کل بازار در «نبض بازار» است، نه اینجا.";
    default:
      // Never the raw code. `reason` is a machine string in English and this
      // sentence is the last thing between it and a Persian reader — the budget
      // search printed a bare "nothing_in_range" onto the page for exactly this
      // reason.
      return "این دسته برای گزارش‌دهی کوچک است.";
  }
}

/** In place of the rows when the server stops a signed-out reader's paging. */
export function ListEnd({ detail, onReset }: { detail: string; onReset: () => void }) {
  return (
    <div className="state" role="status">
      <p>{detail}</p>
      <button type="button" onClick={onReset}>برگشت به صفحه‌ی اول</button>
    </div>
  );
}

/**
 * Prev/next plus a typed page number.
 *
 * The deal board and the explorer both run into the hundreds of pages, and
 * prev/next alone made "page 40" a forty-click walk. Shared here rather than
 * duplicated because both screens define "last page" the same way
 * (`ceil(total / pageSize)`) and drifted the moment that math was ever written
 * twice.
 */
export function Pager({
  page,
  lastPage,
  total,
  label = "آگهی",
  onChange,
}: {
  page: number;
  lastPage: number;
  total: number;
  label?: string;
  onChange: (page: number) => void;
}) {
  const [draft, setDraft] = useState(String(page));
  useEffect(() => setDraft(String(page)), [page]);

  const commit = () => {
    const parsed = Math.round(Number(draft));
    const next = Number.isFinite(parsed) ? Math.min(lastPage, Math.max(1, parsed)) : page;
    setDraft(String(next));
    if (next !== page) onChange(next);
  };

  return (
    <div className="pager">
      <button disabled={page <= 1} onClick={() => onChange(page - 1)}>
        قبلی
      </button>
      <span className="stat-sub pager-mid">
        صفحه
        <input
          className="pager-input"
          value={draft}
          inputMode="numeric"
          aria-label="شماره صفحه"
          onChange={(e) => setDraft(e.target.value)}
          onBlur={commit}
          onKeyDown={(e) => e.key === "Enter" && commit()}
        />
        از {num(lastPage)} · {num(total)} {label}
      </span>
      <button disabled={page >= lastPage} onClick={() => onChange(page + 1)}>
        بعدی
      </button>
    </div>
  );
}

export function Table({
  head,
  children,
}: {
  head: ReactNode[];
  children: ReactNode;
}) {
  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {head.map((h, i) => (
              <th key={i} className={i > 0 ? "num" : undefined} scope="col">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}

/** The wordless logo, in the header and on the login card. */
export function BrandMark({ size = 28 }: { size?: number }) {
  return (
    <svg
      className="brand-mark"
      width={size}
      height={size}
      viewBox="0 0 32 32"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      role="img"
      aria-label="رادار باما — هوش بازار خودرو"
    >
      {/* Aerodynamic car silhouette roofline & nose */}
      <path
        d="M4.5 21C5 18.8 6.6 17.6 8.8 17.2L12 11.8C13 10.2 14.8 9.2 16.8 9.2H20.6C22.4 9.2 24 10.1 24.9 11.6L27.2 15.6C29.2 16.1 30.5 17.4 30.8 19.6"
        stroke="currentColor"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      {/* Rising price & analytics momentum sparkline */}
      <path
        d="M3.5 22.5L10 18L14.5 21.5L21.5 13L26.5 17"
        stroke="currentColor"
        strokeWidth="2.4"
        strokeLinecap="round"
        strokeLinejoin="round"
        opacity="0.9"
      />
      {/* Pulse peak point */}
      <circle cx="21.5" cy="13" r="2" fill="currentColor" />
      {/* Sleek ground track */}
      <path
        d="M3 26H29"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        opacity="0.35"
      />
    </svg>
  );
}


interface Favorite {
  code: string;
}

const SAVE_REASON = "برای ذخیره‌ی این خودرو حساب لازم است. بعد از ورود به همین‌جا برمی‌گردید.";

/** Save / unsave one ad. Saving is the only write the product has left. */
export function ListingActions({ code, compact = false, name }: { code: string; compact?: boolean; name?: string }) {
  const client = useQueryClient();
  const { user, logout } = useAuth();
  const askAccount = useAskAccount();
  const favorites = useQuery({
    queryKey: ["favorites"],
    enabled: Boolean(user),
    queryFn: ({ signal }) => api.get<Paginated<Favorite>>("/api/favorites/", signal),
  });
  const saved = Boolean(favorites.data?.results.some((f) => f.code === code));

  const toggle = useMutation({
    mutationFn: async () => {
      if (saved) await api.del(`/api/favorites/${code}/`);
      else await api.post("/api/favorites/", { code });
    },
    onSuccess: () => client.invalidateQueries({ queryKey: ["favorites"] }),
    // An expired session made the tap do nothing. Session auth answers it with
    // 403 (not 401), and so does a CSRF failure for a live session, so ask the
    // server which it was before asking the reader to sign in again.
    onError: async (err) => {
      if (!(err instanceof ApiError) || (err.status !== 401 && err.status !== 403)) return;
      const me = await api.get<{ authenticated?: boolean }>("/api/auth/me/").catch(() => null);
      if (me?.authenticated !== false) return;
      await logout();
      askAccount(SAVE_REASON);
    },
  });

  const tap = () => (user ? toggle.mutate() : askAccount(SAVE_REASON));

  // Compact: an icon on the card photo, so a car can be saved straight from a
  // grid without opening it. Full: the labelled button on the listing page.
  if (compact) {
    return (
      <button
        type="button"
        className={`save-fab${saved ? " on" : ""}`}
        onClick={(e) => { e.stopPropagation(); e.preventDefault(); tap(); }}
        disabled={toggle.isPending}
        aria-pressed={saved}
        aria-label={`${saved ? "حذف از فهرست من" : "ذخیره در فهرست من"}${name ? ` — ${name}` : ""}`}
        title={saved ? "حذف از فهرست من" : "ذخیره در فهرست من"}
      >
        <Heart size={15} fill={saved ? "currentColor" : "none"} aria-hidden />
      </button>
    );
  }
  return (
    <button
      type="button"
      className={`save-btn${saved ? " on" : ""}`}
      onClick={(e) => { e.stopPropagation(); tap(); }}
      disabled={toggle.isPending}
      aria-pressed={saved}
    >
      <Heart size={14} fill={saved ? "currentColor" : "none"} aria-hidden />{" "}
      {saved ? "ذخیره شد" : "ذخیره"}
    </button>
  );
}

export interface Distribution {
  min: number;
  p10: number;
  p25: number;
  median: number;
  p75: number;
  p90: number;
  max: number;
  count: number;
  /** The most commonly asked price, after rounding to ~1% of the cohort's scale. */
  mode?: { value: number; count: number; step: number };
  /** Fewer than `pricing.MIN_PEERS` cars: a range, but no fair value. */
  thin?: boolean;
  /** P25-P75 as a share of the median; `wide` above `pricing.WIDE_RANGE_PCT`. */
  width_pct?: number | null;
  wide?: boolean;
  /** An empty stretch splitting the prices into two real groups. */
  clusters?: { gap_from: number; gap_to: number; below: number; above: number } | null;
  /** Share of these asks set more than `old_price_days` ago; null when unknown. */
  old_price_pct?: number | null;
  old_price_days?: number;
}

/** Where an ask sits against what its peers support. */
export type Verdict = "below" | "inline" | "above" | "unknown";

/** Which comparison produced a valuation. Peers never widen past `exact`. */
export type Basis = "exact" | "none";

const VERDICT_WORD: Record<Verdict, string> = {
  below: "پایین‌تر از حد معمول",
  inline: "در حد معمول",
  above: "بالاتر از حد معمول",
  unknown: "بدون ارزیابی",
};

/** Who the peers were, printed with every valuation. */
const BASIS_NOTE: Record<Basis, (n: number) => string> = {
  exact: (n) => `${fa(n)} آگهی هم‌گروه`,
  none: () => "",
};
/**
 * The headline a buyer can act on without reading anything else.
 *
 * Deliberately says "above/below what is typical" rather than
 * "overpriced/underpriced": the number is a comparison against peers, not a
 * judgement of the seller, and the cohort behind it can be eight cars.
 */
export function PriceVerdict({
  verdict,
  gapPct,
  basis,
  peerCount,
  confidence,
}: {
  verdict?: Verdict;
  gapPct?: number | null;
  basis?: Basis;
  peerCount?: number | null;
  confidence?: string;
}) {
  if (!verdict || verdict === "unknown") return null;
  const size = Math.abs(gapPct ?? 0);
  return (
    <div className={`verdict verdict-${verdict}`}>
      <strong>
        {verdict === "inline" || size < 1
          ? VERDICT_WORD[verdict]
          : `${pct(size, 0)} ${VERDICT_WORD[verdict]}`}
      </strong>
      {basis && basis !== "none" && peerCount != null && (
        <span className="muted">{BASIS_NOTE[basis](peerCount)}</span>
      )}
      {confidence === "low" && (
        <span className="badge warn">اطمینان: کم</span>
      )}
    </div>
  );
}

/**
 * What a reader must know before trusting a range, as short tags — how many
 * cars, too loose, old prices, two price groups — with the full sentences
 * behind one "how we know" tap. `children` adds the caller's own explanation
 * to that same tap, so a range never carries two disclosures.
 */
export function RangeNotes({ distribution, children }: {
  distribution?: Distribution;
  children?: ReactNode;
}) {
  const d = distribution?.count ? distribution : undefined;
  // Old asks stay in the range — they are real prices, not adjusted guesses —
  // but a market moving ~10% a month makes their share worth saying.
  const old = d?.old_price_pct != null && d.old_price_pct >= 25;
  const tags = d ? [
    d.thin && `تنها ${fa(d.count)} آگهی`,
    d.wide && "بازه‌ی پهن",
    old && `${fa(d.old_price_pct)}% قیمت قدیمی`,
    d.clusters && "دو دسته قیمت",
  ].filter(Boolean) as string[] : [];
  if (!tags.length && !children) return null;
  return (
    <div>
      {tags.length > 0 && (
        <div className="row" style={{ gap: 4 }}>
          {tags.map((t) => <span key={t} className="badge warn">{t}</span>)}
        </div>
      )}
      <HowWeKnow>
        {d && (
          <p>
            بازه، نیمه‌ی میانی قیمت‌های درخواستی نقدی است: یک‌چهارم آگهی‌ها ارزان‌تر و
            یک‌چهارم گران‌ترند.
          </p>
        )}
        {d?.thin && <p>فقط {fa(d.count)} آگهی هم‌گروه وجود دارد؛ با احتیاط بخوانید.</p>}
        {d?.wide && <p>نیمه‌ی میانی قیمت‌ها {pct(d.width_pct, 0)} از میانه را می‌پوشاند.</p>}
        {old && (
          <p>
            {fa(d!.old_price_pct)}% از این قیمت‌ها بیش از {fa(d!.old_price_days)} روز پیش ثبت
            شده‌اند و بازار از آن زمان جابه‌جا شده است.
          </p>
        )}
        {d?.clusters && (
          <p>
            قیمت‌ها دو دسته‌اند: {fa(d.clusters.below)} آگهی تا {toman(d.clusters.gap_from)} و{" "}
            {fa(d.clusters.above)} آگهی از {toman(d.clusters.gap_to)}.
          </p>
        )}
        {children}
      </HowWeKnow>
    </div>
  );
}

/** `pricing.price_range`: what cars like this ask, and how far to trust it. */
export interface PriceRange {
  low: number;
  high: number;
  count: number;
  confidence: "low" | "normal";
  reasons: ("near_year" | "few_peers" | "wide_spread" | "old_car")[];
}

const RANGE_REASON: Record<PriceRange["reasons"][number], (n: number) => string> = {
  near_year: (n) => `از همین سال آگهی مشابهی نیست؛ ${fa(n)} آگهی سال قبل و بعد سنجیده شد.`,
  few_peers: (n) => `تنها ${fa(n)} آگهی مشابه دیگر وجود دارد.`,
  wide_spread: () => "قیمت آگهی‌های مشابه از هم دور است.",
  old_car: () => "قیمت خودروهای قدیمی بیشتر به نگهداری هر خودرو بستگی دارد.",
};

/** A wide range with its warning beside it, only when the range is a weak one. */
export function LowConfidenceRange({ range, compact }: {
  range?: PriceRange | null; compact?: boolean;
}) {
  if (range?.confidence !== "low") return null;
  const why = range.reasons
    // The next-year sentence already says there was no like-for-like car.
    .filter((r) => r !== "few_peers" || !range.reasons.includes("near_year"))
    .map((r) => RANGE_REASON[r]?.(range.count)).filter(Boolean);
  return (
    <div className={compact ? "stat-sub" : undefined}>
      <div className="row" style={{ gap: 6 }} title={compact ? why.join(" ") : undefined}>
        <span>
          {compact ? "بازه " : "بازه‌ی تقریبی قیمت: "}
          <bdi>{tomanRange(range.low, range.high)}</bdi>{compact ? "" : " تومان"}
        </span>
        <span className="badge warn">اطمینان کم</span>
      </div>
      {!compact && <p className="stat-sub">{why.join(" ")}</p>}
    </div>
  );
}

/**
 * Where one asking price sits among its peers.
 *
 * The components table answers "how was this number built"; this answers "is
 * this car cheap", which is the question people actually arrive with. The drawn
 * band is p10-p90, not min-max: one 5.8-trillion-toman typo listing would
 * otherwise squash every real car into the leftmost pixel.
 */
export function PriceBar({
  distribution,
  asking,
}: {
  distribution?: Distribution;
  asking?: number | null;
}) {
  if (!distribution?.count || asking == null) return null;
  const { p10, p25, median, p75, p90 } = distribution;
  const span = p90 - p10 || 1;
  // Clamped, so a listing outside the drawn band still renders on the bar
  // (pinned to its edge) rather than escaping the container.
  const at = (v: number) => `${Math.min(100, Math.max(0, ((v - p10) / span) * 100))}%`;
  const cheaper = asking < median;

  return (
    <div className="price-bar">
      <div
        className="price-bar-track"
        role="img"
        aria-label={
          `قیمت این خودرو ${toman(asking)} تومان است، در برابر میانه ` +
          `${toman(median)} تومان در ${distribution.count} آگهی مشابه`
        }
      >
        <div
          className="price-bar-iqr"
          style={{ insetInlineStart: at(p25), width: `calc(${at(p75)} - ${at(p25)})` }}
        />
        <div className="price-bar-median" style={{ insetInlineStart: at(median) }} />
        <div
          className={`price-bar-you${cheaper ? " good" : ""}`}
          style={{ insetInlineStart: at(asking) }}
        />
      </div>
      <div className="price-bar-scale">
        <span>{toman(p10)}</span>
        <span>{toman(p90)}</span>
      </div>
      <div className="price-bar-legend">
        <span className={cheaper ? "up" : ""}>
          این آگهی <b>{toman(asking)}</b>
        </span>
        <span className="muted">
          میانه <b>{toman(median)}</b>
        </span>
        <span className="muted">
          نیمه میانی <b>{toman(p25)}</b> تا <b>{toman(p75)}</b>
        </span>
      </div>
    </div>
  );
}
