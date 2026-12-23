/**
 * The front page: what is this car worth, which cars ask less than usual, and
 * where prices have gone. Sections and their order come from docs/DESIGN.md.
 *
 * The chosen car lives in the URL (`/?model=12`), so an answer can be shared and
 * the back button works.
 */
import { useState } from "react";
import { keepPreviousData, useQueries, useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, type Envelope } from "../api";
import { useAuth } from "../auth";
import { ModelCombobox, type ModelRow } from "../components/ModelCombobox";
import { onePerSeller, type DealBoard } from "../components/DealCard";
import { PictureCard } from "../components/PictureCard";
import { PriceTape, STRIP_REACH, type TapeRange } from "../components/PriceParts";
import { qs, useFilters } from "../filters";
import { conditionLabel, faAmount, faCount, faMoney, faName, faPct, fullName } from "../format";
import { Async } from "../ui";

const SHORTLIST = 6;
const CHIPS = 6;
const TRENDS = 4;
/** Longer than any history we hold, so the line starts where our data does. */
const TREND_DAYS = 400;
/** Fetched a page at a time past the shortlist so one-per-seller still fills
 *  it; capped so a board of one dealer's stock cannot page forever. */
const SHORTLIST_POOL = 30;
const SHORTLIST_SCAN = 300;

const shortlist = (rows: DealBoard["results"]) =>
  onePerSeller(rows.filter((r) => r.usual?.confidence !== "low"), SHORTLIST);

/** Board pages until SHORTLIST distinct sellers are in hand or it runs out:
 *  a big dealer can own the whole first page. */
async function sellerDiverse(band: string | undefined, signal: AbortSignal): Promise<DealBoard> {
  let board: DealBoard | undefined;
  const rows: DealBoard["results"] = [];
  for (let offset = 0; offset < SHORTLIST_SCAN; offset += SHORTLIST_POOL) {
    board = await api.get<DealBoard>(
      `/api/analytics/deal-scores/${qs({ limit: SHORTLIST_POOL, offset, band })}`, signal);
    rows.push(...(board.results ?? []));
    if (shortlist(rows).length >= SHORTLIST || offset + SHORTLIST_POOL >= (board.count ?? 0)) break;
  }
  return { ...board!, results: rows };
}

interface Tape {
  available: boolean;
  reason?: string;
  model: { id: number; name: string; brand: string };
  variant: string;
  year: number;
  condition: string;
  range: TapeRange & { count: number };
  prices: number[];
  /** One real ad of this group, the most typically priced one with a photo. */
  photo: { code: string; url: string } | null;
}

interface Trend {
  change_pct: number | null;
  window: { first_date: string | null };
  sample: { ad_count: number; thin: boolean };
  series: { date: string; index_value: number | null }[];
}

interface Overview extends Envelope {
  active_listings: number;
}

const faDay = (iso: string, options: Intl.DateTimeFormatOptions) =>
  new Date(iso).toLocaleDateString("fa-IR", { timeZone: "Asia/Tehran", ...options });

/** The price in words. A thin group gets its range, never one confident number. */
function Answer({ tape }: { tape: Tape }) {
  const { range, model } = tape;
  const low = range.confidence === "low";
  return (
    <div className="answer">
      <div>
        <p className="soft">
          {[fullName(model.brand, model.name), faName(tape.variant), faName(tape.year),
            conditionLabel(tape.condition)].join("، ")}
        </p>
        <strong>
          {low ? `${faAmount(range.low)} تا ${faMoney(range.high)} تومان` : `${faMoney(range.median)} تومان`}
        </strong>
      </div>
      <p className="answer-basis">
        {!low ? `قیمت معمول، از ${faCount(range.count)} آگهی مشابه`
          : range.reasons.includes("few_peers")
            ? <span className="rare">داده کم: فقط {faCount(range.count)} آگهی مشابه</span>
            : <span className="rare">داده کم: قیمت {faCount(range.count)} آگهی مشابه پراکنده است</span>}
      </p>
      <Link to={`/price?model=${model.id}`}>سال‌ها و تیپ‌های دیگر</Link>
    </div>
  );
}

/** A real car from the group on the tape. Without a photo it leaves no gap. */
function AskPhoto({ tape }: { tape: Tape }) {
  const [failed, setFailed] = useState<string>();
  const { photo, model } = tape;
  if (!photo || failed === photo.url) return null;
  return (
    <Link className="ask-photo" to={`/listing/${photo.code}`}>
      <img src={photo.url} alt={fullName(model.brand, model.name)} fetchPriority="high"
        onError={() => setFailed(photo.url)} />
      <span>یکی از همین آگهی‌ها</span>
    </Link>
  );
}

function PriceQuestion({ popular, popularError }: { popular: ModelRow[]; popularError: unknown }) {
  const filters = useFilters();
  const chosen = filters.get("model");
  const id = chosen ?? popular[0]?.id;
  const tape = useQuery({
    queryKey: ["tape", String(id)],
    enabled: id != null,
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) => api.get<Tape>(`/api/models/${id}/tape/`, signal),
  });
  // Without a chosen car the tape waits for the popular list, and fails with it.
  const error = tape.error ?? (id == null ? popularError : null);
  const data = tape.data;
  const shown = data?.available ? data : undefined;
  const waiting = !data && !error;
  return (
    <section className="ask" aria-busy={tape.isPlaceholderData || undefined}>
      <div className="ask-hero bleed">
        <div>
          <h1>این خودرو چند می‌ارزد؟</h1>
          <div className="ask-search">
            <ModelCombobox
              value={chosen}
              onSelect={(model) => filters.set({ model: model?.id })}
              placeholder="نام خودرو را بنویسید، مثلاً دنا"
            />
            <Link to="/price?mode=budget">با بودجه‌ی من</Link>
          </div>
          <nav className="chips" aria-label="خودروهای پرآگهی">
            {popular.slice(0, CHIPS).map((m) => (
              <Link key={m.id} to={`/?model=${m.id}`} aria-current={String(m.id) === String(id) || undefined}>
                {fullName(m.brand_name, m.name_fa)}
              </Link>
            ))}
          </nav>
          <div className="ask-answer">
            <Async query={{ data, error, isLoading: waiting }}>
              {(found) => <Answer tape={found} />}
            </Async>
          </div>
        </div>
        {waiting ? <div className="ask-photo" /> : shown && <AskPhoto tape={shown} />}
      </div>
      {waiting ? <div className="tape-wait" /> : shown && <PriceTape prices={shown.prices} range={shown.range} />}
    </section>
  );
}

function BelowUsual() {
  const top = useQuery({
    queryKey: ["home-deals"],
    queryFn: ({ signal }) => sellerDiverse(undefined, signal),
  });
  // A quiet day can leave no verdict of "deal"; the page then shows the
  // cheapest-against-peers cars, which carry no «خیلی خوب» plate.
  const quiet = top.data?.results?.length === 0;
  const all = useQuery({
    queryKey: ["home-deals", "all"],
    enabled: quiet,
    queryFn: ({ signal }) => sellerDiverse("all", signal),
  });
  const deals = quiet ? all : top;
  return (
    <section>
      <div className="section-head">
        <h2>{deals.data?.count ? `${faCount(deals.data.count)} خودرو` : "خودروهای"} پایین‌تر از قیمت معمول</h2>
        <Link to={quiet ? "/cars?deals=1&band=all" : "/cars?deals=1"}>همه‌ی ارزان‌ترها</Link>
      </div>
      <Async query={deals} shape="cards">
        {(board) => {
          const rows = shortlist(board.results ?? []);
          return rows.length
            ? (
              <>
                <div className="pic-cards">{rows.map((deal) => <PictureCard key={deal.code} deal={deal} />)}</div>
                <p className="soft strip-scale">
                  خط زیر هر قیمت: راست {faPct(STRIP_REACH)} ارزان‌تر، چپ {faPct(STRIP_REACH)} گران‌تر از قیمت معمول
                </p>
              </>
            )
            : <div className="state">امروز آگهی‌ای به این حد نرسیده است.</div>;
        }}
      </Async>
    </section>
  );
}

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

function TrendCard({ model, trend }: { model: ModelRow; trend: Trend }) {
  const values = trend.series.map((p) => p.index_value).filter((v): v is number => v != null);
  const first = trend.window.first_date;
  const usable = !trend.sample.thin && trend.change_pct != null && first && values.length > 1;
  const change = Math.round(trend.change_pct ?? 0);
  return (
    <Link to={`/price?model=${model.id}`}>
      <h3>{fullName(model.brand_name, model.name_fa)}</h3>
      {usable ? (
        <>
          <TrendLine values={values} />
          <div className="trend-ends" dir="ltr">
            <span dir="rtl">{faDay(first, { day: "numeric", month: "long" })}</span><span>امروز</span>
          </div>
          <strong>{change === 0 ? "بدون تغییر" : `${faPct(change)} ${change < 0 ? "پایین‌تر" : "بالاتر"}`}</strong>
          <p className="soft">از {faCount(trend.sample.ad_count)} آگهی</p>
        </>
      ) : <p className="rare">داده کم: هنوز روندی دیده نمی‌شود.</p>}
    </Link>
  );
}

function Trends({ models }: { models: ModelRow[] }) {
  const trends = useQueries({
    queries: models.map((m) => ({
      queryKey: ["home-trend", m.id],
      staleTime: 30 * 60_000,
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        api.get<Trend>(`/api/analytics/market-index/${qs({ scope: "model", id: m.id, days: TREND_DAYS })}`, signal),
    })),
  });
  // Our history is younger than a year, so the heading names its real start.
  const starts = trends.map((t) => t.data?.window.first_date).filter((d): d is string => Boolean(d)).sort();
  return (
    <section className="bleed">
      <div className="section-head">
        <h2>{starts[0] ? `قیمت‌ها از ${faDay(starts[0], { month: "long" })} تا امروز` : "قیمت‌ها تا امروز"}</h2>
      </div>
      <div className="trends">
        {models.map((m, i) => (
          <Async key={m.id} query={trends[i]} shape="chart">
            {(trend) => <TrendCard model={m} trend={trend} />}
          </Async>
        ))}
      </div>
    </section>
  );
}

function AccountPitch() {
  return (
    <section className="pitch bleed">
      <div>
        <h2>دیدن آزاد است، ذخیره حساب می‌خواهد</h2>
        <p className="soft">با حساب، خودرو را نگه می‌دارید و از تغییر قیمتش خبر می‌گیرید.</p>
      </div>
      <div className="pitch-actions">
        <Link to="/signup" className="main">ساخت حساب</Link>
        <Link to="/login">ورود</Link>
      </div>
    </section>
  );
}

export function Home() {
  const { user } = useAuth();
  const popular = useQuery({
    queryKey: ["home-popular-models"],
    staleTime: 5 * 60_000,
    queryFn: ({ signal }) => api.get<ModelRow[]>("/api/models/", signal),
  });
  const overview = useQuery({
    queryKey: ["overview"],
    queryFn: ({ signal }) => api.get<Overview>("/api/analytics/overview/", signal),
  });
  const models = popular.data ?? [];
  return (
    <div className="front">
      <PriceQuestion popular={models} popularError={popular.error} />
      <BelowUsual />
      {models.length > 0 && <Trends models={models.slice(0, TRENDS)} />}
      {!user && <AccountPitch />}
      <footer className="soft">
        همه‌ی قیمت‌ها قیمت پیشنهادی فروشنده در آگهی‌های باما است، نه قیمت فروش.
        {overview.data && ` ${faCount(overview.data.active_listings)} آگهی فعال`}
        {overview.data?.as_of && `، ${faDay(overview.data.as_of, { day: "numeric", month: "long", year: "numeric" })}`}
        {overview.data && "."} <Link to="/methodology">چطور می‌دانیم؟</Link>
      </footer>
    </div>
  );
}
