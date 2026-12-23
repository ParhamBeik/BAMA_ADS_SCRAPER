/**
 * The price tape, plate and strip of docs/DESIGN.md.
 *
 * Shared by every public page. Cheaper is always on the right: positions are
 * `inset-inline-start` in a right-to-left page, so 0% is the cheap end.
 */
import { useSyncExternalStore, type CSSProperties } from "react";
import { faAmount, faCount, faMoney, faPct } from "@/format";

export const PRICE_LABELS = {
  best: "خیلی خوب",
  good: "خوب",
  fair: "معمول بازار",
  high: "کمی گران",
  over: "گران",
  rare: "داده کم",
} as const;
export type PriceLabel = keyof typeof PRICE_LABELS;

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
const STRIP_REACH = 20;

export function PriceStrip({ price, usual, band, label }: {
  price: number;
  usual: number;
  /** The middle half of similar ads. */
  band?: { p25: number; p75: number } | null;
  label?: PriceLabel;
}) {
  const at = (v: number) =>
    Math.max(0, Math.min(100, place((v / usual - 1) * 100, -STRIP_REACH, STRIP_REACH)));
  const gap = Math.round((price / usual - 1) * 100);
  const words = gap === 0 ? "برابر قیمت معمول" : `${faPct(gap)} ${gap < 0 ? "زیر" : "بالای"} قیمت معمول`;
  const x = at(price);
  return (
    <div className={`price-strip${label ? ` is-${label}` : ""}`} role="img" aria-label={words}>
      {band && <i style={{ ...start(at(band.p25)), width: `${at(band.p75) - at(band.p25)}%` }} />}
      <b style={start(Math.max(1, Math.min(99, x)))} />
      {/* Past the middle the words hang from the other side, or they leave the card. */}
      <span style={x > 50 ? { insetInlineEnd: `${100 - x}%` } : start(Math.max(0, x - 1))}>{words}</span>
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

/** Where everything on the tape goes. Pure, so the arithmetic can be tested. */
export function tapeLayout(prices: number[], range: TapeRange, narrow: boolean) {
  const rare = range.confidence === "low";
  // Identical asks have no spread to scale into; give them a little room.
  const span = Math.max(range.high - range.low, range.median * 0.04);
  const margin = span * (rare ? 0.12 : 0.3);
  const lo = range.low - margin;
  const hi = range.high + margin;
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

  const step = STEPS.find((s) => (hi - lo) / s <= (narrow ? 4.5 : 9)) ?? STEPS[STEPS.length - 1];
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

/** A full-width ruler of real asking prices. One per page. */
export function PriceTape({ prices, range }: { prices: number[]; range: TapeRange }) {
  const t = tapeLayout(prices, range, useNarrow());
  const who = t.rare ? "بازه‌ی محتمل قیمت" : "نیمی از آگهی‌ها";
  return (
    <figure className="price-tape">
      <div className={`tape-face${t.rare ? " is-rare" : ""}`} role="img"
           aria-label={`${who}، از ${faMoney(t.from)} تا ${faMoney(t.to)} تومان`}>
        <div className="tape-shade" style={{ ...start(t.shade.x), width: `${t.shade.width}%` }} />
        {t.dots.map((d, i) => (
          <u key={i} style={{ ...start(d.x), bottom: d.bottom, width: t.dotSize, height: t.dotSize }} />
        ))}
        {t.ticks.map((tick) => (
          <s key={tick.value} className={tick.major ? "major" : undefined} style={start(tick.x)} />
        ))}
        <span className="tape-end cheap">ارزان‌تر</span>
        <span className="tape-end dear">گران‌تر</span>
        <div className="tape-label" style={start(t.shade.x + t.shade.width / 2)}>
          <small>{who}</small>
          {faAmount(t.from)} تا {faMoney(t.to)}
        </div>
      </div>
      <div className="tape-numbers" aria-hidden="true">
        {t.ticks.filter((k) => k.major && k.x > 5 && k.x < 95).map((k) => (
          <i key={k.value} style={start(k.x)}>{faAmount(k.value)}</i>
        ))}
      </div>
      <figcaption>
        هر نقطه یک آگهی است، به {t.ticks.some((k) => k.value >= 1e9) ? "میلیارد" : "میلیون"} تومان.
        {t.outside > 0 && ` ${faCount(t.outside)} آگهی بیرون از این بازه است.`}
      </figcaption>
    </figure>
  );
}
