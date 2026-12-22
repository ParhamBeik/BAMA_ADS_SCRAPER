/**
 * The market pulse — what a buyer or seller should know before looking at a
 * single car.
 *
 * This page exists because the front door used to be the deal board: a filtered
 * list, useful only to someone who already knew what they were after. Everything
 * here is arithmetic over rows the worker already writes, and every number
 * carries the sample it was computed from.
 *
 * Four questions, in the order they matter:
 *
 *   1. Did the market move? The composition-controlled index, never a raw
 *      median — a median moves whenever the *mix* of listings moves.
 *   2. Which cars moved? Per-brand and per-model series have been built every
 *      warm tick since the index shipped; nothing had ever asked for them.
 *   3. What is arriving, and what is leaving? Supply against demand.
 *   4. What is cheap right now? A shortlist off the deal board.
 *
 * Every panel degrades through `Async`'s "not enough data" branch rather than
 * drawing an empty chart, because several of these series are younger than the
 * windows people will ask for.
 */
import { lazy, Suspense } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router-dom";
import { AlertTriangle, ArrowLeft, Wallet } from "lucide-react";
import { api } from "../api";
import type { Envelope } from "../api";
import { qs, useFilters } from "../filters";
import { Async, Card, Fa, HowWeKnow, Provenance, SeriesCaveats, Stat, type IndexSample } from "../ui";
import { fa, num, pct } from "../format";
import { WindowPicker } from "../components/WindowPicker";
import { ModelCombobox, type ModelRow } from "../components/ModelCombobox";
import { DealCard, onePerSeller, type DealBoard } from "../components/DealCard";
import { Button } from "../components/ui/button";

const Chart = lazy(() => import("@/components/Chart").then((m) => ({ default: m.Chart })));

const DEFAULT_DAYS = 30;
const SHORTLIST = 6;
/** Fetched a page at a time past the shortlist so one-per-seller still fills
 *  it; capped so a board of one dealer's stock cannot page forever. */
const SHORTLIST_POOL = 30;
const SHORTLIST_SCAN = 300;

/** Board pages until SHORTLIST distinct sellers are in hand or it runs out:
 *  a big dealer can own the whole first page. */
async function sellerDiverse(band: string | undefined, signal: AbortSignal): Promise<DealBoard> {
  let board: DealBoard | undefined;
  const rows: DealBoard["results"] = [];
  for (let offset = 0; offset < SHORTLIST_SCAN; offset += SHORTLIST_POOL) {
    board = await api.get<DealBoard>(
      `/api/analytics/deal-scores/${qs({ limit: SHORTLIST_POOL, offset, band })}`, signal);
    rows.push(...(board.results ?? []));
    if (onePerSeller(rows, SHORTLIST).length >= SHORTLIST
        || offset + SHORTLIST_POOL >= (board.count ?? 0)) break;
  }
  return { ...board!, results: rows };
}



interface OverviewData extends Envelope {
  active_listings: number;
  /** Listings kept out of every count because their price is a down payment. */
  instalment_listings: number;
  brands: number;
  models: number;
  top_brands: { brand__name_fa: string; n: number }[];
}

interface IndexPoint {
  date: string;
  index_value: number | null;
  return_pct: number | null;
  cohort_count: number;
  ad_count: number;
  /** Calendar days this point is chained across; 1 on a healthy series. */
  gap_days: number | null;
  /** The crawler under-covered this day, so no return was taken from it. */
  low_coverage: boolean;
}

interface MarketIndex extends Partial<Envelope> {
  base_value: number;
  latest_index: number | null;
  change_pct: number | null;
  window: { requested_days: number; days: number; clamped: boolean;
            first_date: string | null; last_date: string | null };
  sample: IndexSample;
  series: IndexPoint[];
}

function toneOf(change: number | null | undefined) {
  if (change == null) return undefined;
  return change >= 0 ? ("up" as const) : ("down" as const);
}

interface MarketRead extends Partial<Envelope> {
  position: "sellers_market" | "buyers_market" | "stable" | "mixed";
  price_direction: "up" | "down" | "flat";
  price_trend: { slope_pct: number; recent_slope_pct: number; turning: boolean };
  flow: "tightening" | "building" | "balanced" | "unknown";
  absorption: number | null;
  arrived: number;
  departed: number;
  window_days: number;
  /** Days the slope really stands on; `window_days` is only what was asked for. */
  index_days: number;
}

/**
 * The one sentence the front page was missing.
 *
 * The index, arrivals and turnover panels below have always been here and have
 * always been correct; what they never did was combine. A rising index with
 * stock clearing and a rising index with inventory piling up are opposite
 * markets, and a reader was left to work that out from three separate cards.
 *
 * Deliberately not a score and not a forecast. It names what the market is
 * doing now and prints both inputs underneath, so a reader who disagrees can
 * see exactly which half they disagree with.
 */
const POSITION: Record<string, { title: string; advice: string }> = {
  sellers_market: {
    title: "بازار به سود فروشنده",
    advice: "قیمت‌ها بالا می‌روند و آگهی‌ها سریع‌تر از ورودشان خارج می‌شوند.",
  },
  buyers_market: {
    title: "بازار به سود خریدار",
    advice: "قیمت‌ها پایین می‌آیند و موجودی در حال انباشت است.",
  },
  stable: {
    title: "بازار آرام",
    advice: "قیمت و جریان ورود و خروج آگهی‌ها متوازن است.",
  },
  mixed: {
    title: "بازار بدون جهت واحد",
    advice: "قیمت و جریان عرضه هم‌جهت نیستند؛ دو شاخص را جداگانه بسنجید.",
  },
};

const DIRECTION_LABEL: Record<string, string> = {
  up: "رو به بالا", down: "رو به پایین", flat: "بدون جهت مشخص",
};

const FLOW_LABEL: Record<string, string> = {
  tightening: "خروج سریع‌تر از ورود",
  building: "انباشت موجودی",
  balanced: "ورود و خروج متوازن",
  unknown: "داده ناکافی",
};

function BestBuys() {
  const top = useQuery({
    queryKey: ["home-deals"],
    queryFn: ({ signal }) => sellerDiverse(undefined, signal),
  });
  // A quiet day can leave no verdict of "deal"; the strip then shows the
  // cheapest-against-peers cars instead of an empty box at the top of Home.
  const fallback = useQuery({
    queryKey: ["home-deals", "all"],
    enabled: top.data?.results?.length === 0,
    queryFn: ({ signal }) => sellerDiverse("all", signal),
  });
  // Switch to the fallback as soon as top is known empty, so its loading and
  // error states render instead of top's definitive "nothing today".
  const usingFallback = top.data?.results?.length === 0;
  const deals = usingFallback ? fallback : top;

  return (
    <Card
      // Prices here were set within two weeks, freshest first; "today" overclaimed.
      title="بهترین خریدهای تازه"
      action={
        <Button asChild variant="ghost" size="sm">
          <Link to={usingFallback ? "/cars?deals=1&band=all" : "/cars?deals=1"}>همه معامله‌ها <ArrowLeft className="size-4" /></Link>
        </Button>
      }
    >
      <Async query={deals} shape="cards" empty="هنوز امتیازی محاسبه نشده است.">
        {(board) => {
          const rows = onePerSeller(board.results ?? [], SHORTLIST);
          if (!rows.length) {
            return <div className="state">امروز آگهی‌ای به این حد نرسیده است.</div>;
          }
          const ceiling = board.window?.ceiling_pct ?? 25;
          return (
            <>
              <div className="card-grid card-strip strip-fit">
                {rows.map((deal) => (
                  <DealCard
                    key={deal.code}
                    deal={deal}
                    suspect={(deal.discount_pct ?? 0) > ceiling}
                  />
                ))}
              </div>
            </>
          );
        }}
      </Async>
    </Card>
  );
}

export function Home() {
  const filters = useFilters();
  const navigate = useNavigate();
  const days = filters.getInt("days") ?? DEFAULT_DAYS;

  const overview = useQuery({
    queryKey: ["overview"],
    queryFn: ({ signal }) => api.get<OverviewData>("/api/analytics/overview/", signal),
  });
  const index = useQuery({
    queryKey: ["market-index", days],
    queryFn: ({ signal }) =>
      api.get<MarketIndex>(`/api/analytics/market-index/${qs({ days })}`, signal),
  });
  const read = useQuery({
    queryKey: ["market-read", days],
    queryFn: ({ signal }) =>
      api.get<MarketRead>(`/api/analytics/market-read/${qs({ days })}`, signal),
  });
  const popularModels = useQuery({
    queryKey: ["home-popular-models"],
    staleTime: 5 * 60_000,
    queryFn: ({ signal }) => api.get<ModelRow[]>("/api/models/", signal),
  });

  const readData = read.data && read.data.available !== false ? read.data : undefined;
  const position = readData ? (POSITION[readData.position] ?? POSITION.mixed) : null;
  const quickModels = (popularModels.data ?? []).slice(0, 6);
  const verdictTone =
    readData?.position === "buyers_market"
      ? " verdict-below"
      : readData?.position === "sellers_market"
        ? " verdict-above"
        : " verdict-inline";

  return (
    <div className="stack">
      {/* Spotlight Hero: what most visitors came for, first — one car's fair price. */}
      <section className="hero-spotlight">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h1 className="m-0 text-xl font-extrabold tracking-tight sm:text-2xl">
              قیمت واقعی خودرو، در یک نگاه
            </h1>
            <p className="text-muted-foreground m-0 mt-0.5 text-xs sm:text-[13px]">
              مدل را انتخاب کنید تا بازه منصفانه، همتایان تازه و آگهی‌های زیر قیمت را ببینید.
            </p>
          </div>
          {overview.data && (
            <span className="border-border bg-panel-2 text-muted-foreground inline-flex items-center gap-1.5 rounded-full border px-3 py-1 text-xs font-medium">
              <span className="bg-up size-1.5 rounded-full" aria-hidden="true" />
              <span className="font-mono">{num(overview.data.active_listings)}</span> آگهی فعال
            </span>
          )}
        </div>

        <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
          <div className="min-w-0 flex-1">
            <ModelCombobox
              onSelect={(model) => model && navigate(`/price?model=${model.id}`)}
              placeholder="نام مدل را بنویسید (مثلاً ۲۰۷، دنا، تارا)…"
              className="h-11 w-full rounded-xl text-sm"
            />
          </div>
          <Button asChild size="lg" className="h-11 shrink-0 rounded-xl px-4">
            <Link to="/price?mode=budget">
              <Wallet className="size-4" /> با بودجه‌ی من
            </Link>
          </Button>
        </div>

        {quickModels.length > 0 && (
          <div className="mt-3 flex flex-wrap items-center gap-1.5">
            <span className="text-muted-foreground me-1 text-[11.5px]">پرجستجو:</span>
            {quickModels.map((m) => (
              <Link key={m.id} to={`/price?model=${m.id}`} className="quick-chip">
                <Fa>{m.name_fa}</Fa>
              </Link>
            ))}
          </div>
        )}
      </section>
      <BestBuys />

      <div className="row between gap-y-2" style={{ marginBottom: 2 }}>
        <div className="min-w-0">
          <h2 style={{ margin: 0, fontSize: 19, letterSpacing: "-0.01em" }}>
            نبض بازار خودرو
          </h2>
        </div>
        <WindowPicker className="w-full sm:w-auto" defaultDays={DEFAULT_DAYS} />
      </div>

      <Card title="شاخص قیمت و وضعیت بازار">
        <Async query={index} shape="chart" empty="هنوز سابقه‌ای برای شاخص وجود ندارد.">
          {(data) => {
            const points = data.series ?? [];
            const last = points[points.length - 1];
            return (
              <>
                {position && readData && (
                  <div className={`verdict${verdictTone}`} style={{ marginBottom: 12 }}>
                    <strong>{position.title}</strong>
                    <span className="muted">{position.advice}</span>
                    {readData.price_trend?.turning && (
                      <span className="badge warn">
                        <AlertTriangle size={11} /> در حال چرخش
                      </span>
                    )}
                  </div>
                )}

                <div className="grid cols-4">
                  <Stat
                    label="تغییر شاخص"
                    value={pct(data.change_pct)}
                    tone={toneOf(data.change_pct)}
                    // Persian digits, like the window chips directly above
                    // this card. The two sat side by side reading «۳۰ روز» and
                    // "30 روز" — the same value in two numeral systems.
                    sub={
                      data.window.clamped
                        ? `${fa(data.window.days)} روز از ${fa(data.window.requested_days)} روز · پایه ${fa(data.base_value)}`
                        : `در ${fa(data.window.days)} روز · شاخص ${data.latest_index != null ? data.latest_index.toFixed(1) : "—"}`
                    }
                  />
                  {readData ? (
                    <Stat
                      label="عرضه و تقاضا"
                      value={FLOW_LABEL[readData.flow] ?? "—"}
                      sub={
                        readData.absorption != null
                          ? `${num(readData.departed)} خروج در برابر ${num(readData.arrived)} ورود`
                          : `جهت قیمت: ${DIRECTION_LABEL[readData.price_direction] ?? "—"}`
                      }
                    />
                  ) : (
                    <Stat
                      label="شاخص"
                      value={data.latest_index != null ? data.latest_index.toFixed(1) : "—"}
                      sub={`پایه ${fa(data.base_value)}`}
                    />
                  )}
                  <Async query={overview}>
                    {(o) => (
                      <Stat
                        label="آگهی‌های فعال"
                        value={num(o.active_listings)}
                        // The sub-label used to read "N آگهی قیمت‌دار" over the
                        // same N: it counted priced ads inside a population
                        // that was already priced, so the tile captioned
                        // itself. This is a number that can differ.
                        sub={`${num(o.instalment_listings)} اقساطی کنار گذاشته شده`}
                      />
                    )}
                  </Async>
                  <Async query={overview}>
                    {(o) => (
                      <Stat
                        label="برند و مدل"
                        value={`${num(o.brands)} / ${num(o.models)}`}
                        sub="برند / مدل فعال"
                      />
                    )}
                  </Async>
                </div>

                {/* The index's own sample size, which is much smaller than the
                    sweep's coverage reported in the strip below — printed here
                    so the two are never read as the same number. */}
                <SeriesCaveats window={data.window} sample={data.sample} />
                {points.length ? (
                  <Suspense fallback={<p className="muted">…</p>}>
                    {/* A real time axis. As a category axis the four multi-day
                        holes in this series were drawn as ordinary one-day
                        steps, which put the market's largest "daily" move on a
                        gap the crawler never covered. */}
                    <Chart
                      xType="time"
                      x={points.map((p) => p.date)}
                      series={[{ name: "شاخص", data: points.map((p) => p.index_value), area: true }]}
                      yFormatter={(v) => v.toFixed(1)}
                      height={220}
                    />
                  </Suspense>
                ) : (
                  <div className="state">هنوز سابقه‌ای برای شاخص وجود ندارد.</div>
                )}
                {last && (
                  <HowWeKnow><p>
                    ساخته‌شده از {num(data.sample.cohort_count)} دسته
                    و {num(data.sample.ad_count)} آگهی در آخرین روزِ
                    دارای پوشش کامل. هر دسته فقط با خودش مقایسه می‌شود تا تغییر در
                    ترکیب آگهی‌ها به‌اشتباه حرکت قیمت دیده نشود.
                  </p></HowWeKnow>
                )}
              </>
            );
          }}
        </Async>
      </Card>

      <Provenance envelope={index.data ?? overview.data} />
    </div>
  );
}
