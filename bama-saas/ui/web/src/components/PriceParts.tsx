/**
 * The price tape, plate and strip of docs/DESIGN.md.
 *
 * Shared by every public page. Cheaper is always on the right: positions are
 * `inset-inline-start` in a right-to-left page, so 0% is the cheap end.
 */
import { useSyncExternalStore, type CSSProperties } from "react";
import { faAmount, faCount, faDay, faMoney, faName, faPct, faRange } from "@/format";

export const PRICE_LABELS = {
  best: "خیلی خوب",
  good: "خوب",
  fair: "معمول بازار",
  high: "کمی گران",
  over: "گران",
  rare: "داده کم",
} as const;
export type PriceLabel = keyof typeof PRICE_LABELS;

/**
 * Which label a price has earned, from what the server said about it.
 *
 * Thin evidence wins over a good verdict, and a price that is probably not the
 * car's full price earns no word at all: «خیلی خوب» on a down payment is the
 * worst thing these pages could say. `above` is «کمی گران» until the API can
 * tell a little from a lot.
 */
export function priceLabel({ thin, doubtful, deal, verdict }: {
  thin?: boolean;
  doubtful?: boolean;
  deal?: boolean;
  verdict?: string | null;
}): PriceLabel | undefined {
  if (thin) return "rare";
  if (doubtful) return undefined;
  if (deal) return "best";
  return ({ below: "good", inline: "fair", above: "high" } as const)[verdict as "below"];
}

/** «۱۹٪ زیر قیمت معمول». */
export function gapWords(price: number, usual: number): string {
  const gap = Math.round((price / usual - 1) * 100);
  return gap === 0 ? "برابر قیمت معمول" : `${faPct(gap)} ${gap < 0 ? "زیر" : "بالای"} قیمت معمول`;
}

const start = (pct: number): CSSProperties => ({ insetInlineStart: `${pct.toFixed(2)}%` });
const place = (v: number, lo: number, hi: number) => ((v - lo) / (hi - lo)) * 100;

/** The verdict's word joined to the price. No verdict from the server, no word. */
export function PricePlate({ price, label }: { price: number; label?: PriceLabel }) {
  return (
    <span className={`price-plate${label ? ` is-${label}` : ""}`}>
      {label && <em>{PRICE_LABELS[label]}</em>}
      <span>{faMoney(price)}</span>
    </span>
  );
}

/** Every strip runs from 20% under the usual price to 20% over it, so the marks
 *  in one list can be compared by eye. */
export const STRIP_REACH = 20;

export function PriceStrip({ price, usual, band, label }: {
  price: number;
  usual: number;
  /** The middle half of similar ads. */
  band?: { p25: number; p75: number } | null;
  label?: PriceLabel;
}) {
  const at = (v: number) =>
    Math.max(0, Math.min(100, place((v / usual - 1) * 100, -STRIP_REACH, STRIP_REACH)));
  const words = gapWords(price, usual);
  return (
    <div className={`price-strip${label ? ` is-${label}` : ""}`} role="img" aria-label={words}>
      {band && <i style={{ ...start(at(band.p25)), width: `${at(band.p75) - at(band.p25)}%` }} />}
      <b style={start(Math.max(1, Math.min(99, at(price))))} />
      <span>{words}</span>
    </div>
  );
}

export interface TapeRange {
  low: number;
  high: number;
  p25: number;
  median: number;
  p75: number;
  confidence: "low" | "normal";
  reasons: string[];
}

const STEPS = [5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10_000, 20_000].map((m) => m * 1e6);
const DOT_BASE = 40;
const DOT_ROOM = 84;

/**
 * Where everything on the tape goes. Pure, so the arithmetic can be tested.
 *
 * `mine` is the car the page is about. The ruler stretches to reach it, but only
 * so far: a down payment typed as a price would squeeze every real ad into one
 * corner, so past that the needle stops at the edge and `off` says so.
 */
export function tapeLayout(prices: number[], range: TapeRange, narrow: boolean, mine?: number | null) {
  const rare = range.confidence === "low";
  // Identical asks have no spread to scale into; give them a little room.
  const span = Math.max(range.high - range.low, range.median * 0.04);
  const margin = span * (rare ? 0.12 : 0.3);
  const reach = (v: number) => Math.max(range.low - span, Math.min(range.high + span, v));
  const edge = span * 0.12;
  const lo = Math.min(range.low - margin, mine == null ? Infinity : reach(mine) - edge);
  const hi = Math.max(range.high + margin, mine == null ? -Infinity : reach(mine) + edge);
  const inside = prices.filter((v) => v >= lo && v <= hi);

  const bin = narrow ? 2.6 : 1.25;
  const columns = new Map<number, number>();
  for (const v of inside) {
    const x = Math.round(place(v, lo, hi) / bin) * bin;
    columns.set(x, (columns.get(x) ?? 0) + 1);
  }
  const gap = Math.min(11, DOT_ROOM / Math.max(1, ...columns.values()));
  const dots = [...columns].flatMap(([x, n]) =>
    Array.from({ length: n }, (_, i) => ({ x, bottom: DOT_BASE + i * gap })));

  const step = STEPS.find((s) => (hi - lo) / s <= (narrow ? 5.5 : 9)) ?? STEPS[STEPS.length - 1];
  const ticks = [];
  for (let k = Math.ceil(lo / (step / 5)); (k * step) / 5 < hi; k++) {
    const value = (k * step) / 5;
    ticks.push({ value, x: place(value, lo, hi), major: k % 5 === 0 });
  }
  const [from, to] = rare ? [range.low, range.high] : [range.p25, range.p75];
  return {
    rare, dots, ticks, from, to,
    dotSize: Math.min(9, Math.max(3, gap - 1)),
    shade: { x: place(from, lo, hi), width: ((to - from) / (hi - lo)) * 100 },
    outside: prices.length - inside.length,
    needle: mine == null ? null : {
      x: Math.max(0.5, Math.min(99.5, place(mine, lo, hi))),
      off: mine < lo || mine > hi,
    },
  };
}

const NARROW = "(max-width: 760px)";
function useNarrow() {
  return useSyncExternalStore(
    (changed) => {
      const query = window.matchMedia(NARROW);
      query.addEventListener("change", changed);
      return () => query.removeEventListener("change", changed);
    },
    () => window.matchMedia(NARROW).matches,
  );
}

/** A full-width ruler of real asking prices, with a needle at `mine` when the
 *  page is about one car. One per page. */
export function PriceTape({ prices, range, mine }: { prices: number[]; range: TapeRange; mine?: number | null }) {
  const t = tapeLayout(prices, range, useNarrow(), mine);
  // The scale names its unit once, so every number on it has to be in that unit.
  const billions = t.ticks.some((k) => k.value >= 1e9);
  const who = t.rare ? "بازه‌ی محتمل قیمت" : "نیمی از آگهی‌ها";
  const said = `${who}، از ${faRange(t.from, t.to)} تومان`;
  return (
    <figure className="price-tape">
      <div className={`tape-face${t.rare ? " is-rare" : ""}`} role="img"
           aria-label={mine == null ? said : `${said}. این آگهی ${faMoney(mine)} تومان`}>
        <div className="tape-shade" style={{ ...start(t.shade.x), width: `${t.shade.width}%` }} />
        {t.dots.map((d, i) => (
          <u key={i} style={{ ...start(d.x), bottom: d.bottom, width: t.dotSize, height: t.dotSize }} />
        ))}
        {t.ticks.map((tick) => (
          <s key={tick.value} className={tick.major ? "major" : undefined} style={start(tick.x)} />
        ))}
        <span className="tape-end cheap">ارزان‌تر</span>
        <span className="tape-end dear">گران‌تر</span>
        {t.needle && mine != null ? (
          <>
            <div className="tape-needle" style={start(t.needle.x)} />
            {/* Shifted by its own share of the width, so it never leaves the ruler. */}
            <b className="tape-tag" style={{ ...start(t.needle.x), transform: `translateX(${t.needle.x}%)` }}>
              این آگهی: {faMoney(mine)}
            </b>
          </>
        ) : (
          <div className="tape-label" style={start(t.shade.x + t.shade.width / 2)}>
            <small>{who}</small>
            {faRange(t.from, t.to)}
          </div>
        )}
      </div>
      <div className="tape-numbers" aria-hidden="true">
        {t.ticks.filter((k) => k.major && k.x > 5 && k.x < 95).map((k) => (
          <i key={k.value} style={start(k.x)}>{billions ? faName(Number((k.value / 1e9).toFixed(2))) : faAmount(k.value)}</i>
        ))}
      </div>
      <figcaption>
        {t.needle && <strong>{who} از {faRange(t.from, t.to)} است. </strong>}
        {t.needle?.off && "قیمت این آگهی بیرون از این خط‌کش است. "}
        هر نقطه یک آگهی است، به {billions ? "میلیارد" : "میلیون"} تومان.
        {t.outside > 0 && ` ${faCount(t.outside)} آگهی بیرون از این بازه است.`}
      </figcaption>
    </figure>
  );
}

export interface Trend {
  change_pct: number | null;
  window: { first_date: string | null };
  sample: { ad_count: number; thin: boolean };
  series: { date: string; index_value: number | null }[];
}

/** Longer than any history we hold, so the line starts where our data does. */
export const TREND_DAYS = 400;

/** Time runs left to right, unlike every price scale on the page. */
function TrendLine({ values }: { values: number[] }) {
  const lo = Math.min(...values);
  const span = Math.max(...values) - lo || 1;
  const points = values.map((v, i) =>
    `${((i / (values.length - 1)) * 100).toFixed(1)},${(96 - ((v - lo) / span) * 92).toFixed(1)}`);
  return (
    <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
      <polyline points={points.join(" ")} />
    </svg>
  );
}

/** One model's price since our data began: the line, its change and its size. */
export function TrendBody({ trend }: { trend: Trend }) {
  const values = trend.series.map((p) => p.index_value).filter((v): v is number => v != null);
  const first = trend.window.first_date;
  if (trend.sample.thin || trend.change_pct == null || !first || values.length < 2) {
    return <p className="rare">داده کم: هنوز روندی دیده نمی‌شود.</p>;
  }
  const change = Math.round(trend.change_pct);
  return (
    <>
      <TrendLine values={values} />
      <div className="trend-ends" dir="ltr">
        <span dir="rtl">{faDay(first, { day: "numeric", month: "long" })}</span><span>امروز</span>
      </div>
      <strong>{change === 0 ? "بدون تغییر" : `${faPct(change)} ${change < 0 ? "پایین‌تر" : "بالاتر"}`}</strong>
      <p className="soft">از {faCount(trend.sample.ad_count)} آگهی</p>
    </>
  );
}

export interface PricePoint { observed_at: string; price: number | null }
export interface PriceStep { at: number; price: number }

/** The asking prices this ad has really had, oldest first: no blanks, no repeats. */
export function priceSteps(series: PricePoint[]): PriceStep[] {
  const steps: PriceStep[] = [];
  for (const { observed_at, price } of series) {
    if (price && price !== steps[steps.length - 1]?.price) steps.push({ at: Date.parse(observed_at), price });
  }
  return steps;
}

/** The finding, not the topic. */
export function stepsHeading(steps: PriceStep[]): string {
  const changes = steps.length - 1;
  if (changes < 1) return "قیمتش عوض نشده";
  const downs = steps.filter((s, i) => i > 0 && s.price < steps[i - 1].price).length;
  const times = `${faCount(changes)} بار`;
  if (downs === changes) return `${times} ارزان‌تر شده`;
  return downs === 0 ? `${times} گران‌تر شده` : `${times} تغییر قیمت`;
}

/** Share of the chart a price label needs on the narrowest phone: across, and up. */
const LABEL_WIDTH = 30;
const LABEL_HEIGHT = 24;

/** The stepped line and which steps have room for a label. The first and the
 *  last come first and always do; the rest are in the list under the chart. */
export function stepsLayout(steps: PriceStep[], end: number) {
  const from = steps[0].at;
  const span = Math.max(1, end - from);
  const prices = steps.map((s) => s.price);
  const lo = Math.min(...prices);
  const height = Math.max(...prices) - lo;
  const points = steps.map((s) => ({
    ...s,
    x: Math.min(100, ((s.at - from) / span) * 100),
    y: height ? 100 - ((s.price - lo) / height) * 100 : 50,
  }));
  const line = points.flatMap((p, i) => [[p.x, p.y], [points[i + 1]?.x ?? 100, p.y]]);
  const all = points.map((p, i) => {
    const last = i === points.length - 1;
    // On the side the line does not leave from.
    const next = points[i + 1] ?? points[i - 1];
    return {
      price: p.price, y: p.y, under: Boolean(next && next.price > p.price),
      x: i === 0 ? 0 : last ? 100 : (p.x + points[i + 1].x) / 2,
    };
  });
  const side = (l: { x: number }) => l.x * (1 - LABEL_WIDTH / 100); // its left edge
  const labels = all.length > 1 ? [all[0], all[all.length - 1]] : [all[0]];
  // The cheapest and dearest first: they are the ones worth reading.
  const rest = all.slice(1, -1).sort((a, b) => Math.abs(b.y - 50) - Math.abs(a.y - 50));
  for (const label of rest) {
    const clash = labels.some((l) =>
      Math.abs(side(l) - side(label)) < LABEL_WIDTH && Math.abs(l.y - label.y) < LABEL_HEIGHT);
    if (!clash) labels.push(label);
  }
  return { line, labels };
}

/** This ad's price since its first day. Time runs left to right. */
export function PriceSteps({ steps, end, over }: { steps: PriceStep[]; end: number; over: boolean }) {
  const { line, labels } = stepsLayout(steps, end);
  return (
    <div className="price-steps" dir="ltr" role="img"
         aria-label={`از ${faMoney(steps[0].price)} تا ${faMoney(steps[steps.length - 1].price)} تومان`}>
      <div>
        <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
          <polyline points={line.map(([x, y]) => `${x.toFixed(2)},${y.toFixed(2)}`).join(" ")} />
        </svg>
        {labels.map((l) => (
          <b key={`${l.x}:${l.y}`} dir="rtl" className={l.under ? "under" : undefined}
             style={{ left: `${l.x}%`, top: `${l.y}%`, "--shift": `${-l.x}%` } as CSSProperties}>
            {faMoney(l.price)}
          </b>
        ))}
      </div>
      <p className="trend-ends"><span>روز اول</span><span>{over ? "روز آخر" : "امروز"}</span></p>
    </div>
  );
}

/** Days on sale against the usual number for the model. */
export function DaysBar({ days, usual }: { days: number; usual: number | null }) {
  const end = Math.max(days, usual ?? 0, 1) * 1.2;
  return (
    <div className="days-bar" dir="ltr" aria-hidden="true">
      <i style={{ width: `${(days / end) * 100}%` }} />
      {usual != null && <b style={{ left: `${(usual / end) * 100}%` }} />}
    </div>
  );
}
