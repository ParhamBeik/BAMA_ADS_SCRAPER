/**
 * One car: is this price good, and is this the car I want?
 *
 * Sections and their order come from docs/DESIGN.md. The route stays open for
 * an ad that has left the feed, because a saved car must still open and say so.
 */
import { useState, type ReactNode } from "react";
import { useQuery, type UseQueryResult } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, ApiError } from "../api";
import { useAuth, useMlEnabled } from "../auth";
import { DEAL_REASON, type Deal } from "../components/DealCard";
import { FollowButton } from "../components/FollowButton";
import { ModelEstimate } from "../components/ModelEstimate";
import { dealLabel, PictureCard, priceDoubted } from "../components/PictureCard";
import {
  DaysBar, gapWords, priceLabel, PricePlate, priceSteps, PriceSteps, PriceTape, STRIP_REACH,
  stepsHeading, TREND_DAYS, TrendBody, type PricePoint, type TapeRange, type Trend,
} from "../components/PriceParts";
import { qs } from "../filters";
import { faCount, faDay, faMoney, faName, faPct, faRange, fullName, tooLow, trimNote } from "../format";
import { Async, BamaLink, FLAG_LABEL, HowWeKnow, ListingActions } from "../ui";
import type { Distribution, PriceRange, Verdict } from "../ui";

interface Ad {
  code: string;
  title: string;
  brand_name: string;
  model_id: number | null;
  model_name: string;
  variant_id: number | null;
  variant_name: string;
  year_jalali: number | null;
  mileage: number | null;
  current_price: number | null;
  first_seen_at?: string | null;
  publish_at?: string | null;
  transmission: string;
  body_type: string;
  fuel: string;
  city_name: string;
  district?: string;
  body_status?: string;
  description: string;
  /** Proxied through our own origin (apps/core/images.py), not hotlinked. */
  image_url: string;
  image_urls: string[];
  bama_url: string;
  seller_authenticated: boolean | null;
  cohort_flags: string[];
  status?: string;
  last_seen_at?: string | null;
  removed_at?: string | null;
  likely_reason?: string;
  reason_confidence?: string;
  reposted_from?: string | null;
  price_basis_unclear?: boolean;
  condition_flagged?: boolean;
  condition_band?: string | null;
  mileage_implausible?: boolean;
  seller_type?: "dealer" | "private" | null;
  dealer_name?: string | null;
}

interface FairPrice {
  reason?: string;
  fair_value?: number | null;
  median_verdict?: Verdict;
  position_pct?: number | null;
  cohort_stale?: boolean;
  distribution?: Distribution;
  price_range?: PriceRange | null;
  /** The asks behind the range, for the tape. */
  tape?: { prices: number[]; range: TapeRange & { count: number } };
  /** A free-zone or taxi plate is compared only with its own kind. */
  plate?: "" | "free_zone" | "taxi";
  /** Codes of the peers, sent only for a thin group so it can be checked. */
  peers?: string[];
}

interface Liquidity {
  available?: boolean;
  median_days?: number | null;
  median_days_at_least?: number | null;
}

const DAY = 86_400_000;
const LONG_DAY = { day: "numeric", month: "long", year: "numeric" } as const;
/** Flags that doubt the price itself. A high outlier is only expensive. */
const DOUBTFUL_FLAGS = ["price_outlier_low", "suspect_installment_price", "suspect_misfiled", "price_implausible"];

/** What the page may say about this price, decided once for every section. */
function judge(ad: Ad, fair?: FairPrice, deal?: Deal) {
  const thin = fair?.tape?.range.confidence === "low";
  const low = tooLow(ad.current_price, fair?.distribution?.p10);
  const doubtful = Boolean(ad.price_basis_unclear || low || priceDoubted(deal?.deal_reasons)
    || ad.cohort_flags?.some((f) => DOUBTFUL_FLAGS.includes(f)));
  return {
    thin, low, doubtful,
    label: fair?.tape && ad.current_price
      ? priceLabel({ thin, doubtful, deal: deal?.deal_status === "deal", verdict: fair.median_verdict })
      : undefined,
  };
}
type Judgement = ReturnType<typeof judge>;

/** One large photo and the rest as small ones. A photo that fails is dropped. */
function Gallery({ name, urls }: { name: string; urls: string[] }) {
  const [failed, setFailed] = useState<string[]>([]);
  const [chosen, setChosen] = useState<string>();
  const shown = urls.filter((u) => !failed.includes(u));
  const current = chosen && shown.includes(chosen) ? chosen : shown[0];
  const drop = (url: string) => setFailed((old) => [...old, url]);
  if (!current) return <div className="car-photo is-empty">{name}<small>این آگهی عکس ندارد</small></div>;
  return (
    <>
      <div className="car-photo">
        <img key={current} src={current} fetchPriority="high" onError={() => drop(current)}
          alt={`${name}، عکس ${faCount(shown.indexOf(current) + 1)} از ${faCount(shown.length)}`} />
      </div>
      {shown.length > 1 && (
        <div className="car-thumbs">
          {shown.map((url, i) => (
            <button key={url} type="button" aria-label={`عکس ${faCount(i + 1)}`}
              aria-current={url === current || undefined} onClick={() => setChosen(url)}>
              <img src={url} alt="" loading="lazy" onError={() => drop(url)} />
            </button>
          ))}
        </div>
      )}
    </>
  );
}

const GONE_REASON: Record<string, string> = {
  likely_sold: "فروخته شده",
  likely_expired: "اعتبار آگهی تمام شده",
  reposted: "با آگهی تازه‌ای دوباره ثبت شده",
};

/**
 * What we know about an ad that is not on the feed, and how sure we are. That it
 * is absent is something we saw; why is something we guessed. Kept apart so the
 * page never states a sale Bama did not report.
 */
function ListingState({ ad }: { ad: Ad }) {
  const seen = ad.last_seen_at && `آخرین بار ${faDay(ad.last_seen_at, LONG_DAY)} دیده شد.`;
  const why = ad.likely_reason && GONE_REASON[ad.likely_reason];
  return (
    <p className="car-gone" role="status">
      {ad.status === "unverified" ? (
        <><strong>نمی‌دانیم هنوز در فروش است یا نه.</strong> بررسی آخر ما از باما کامل نبود. {seen}</>
      ) : (
        <>
          <strong>این خودرو دیگر در باما نیست.</strong> {seen}
          {why && ` ${ad.reason_confidence === "low" ? "حدس ما" : "به احتمال زیاد"}: ${why}.`}
        </>
      )}
      {ad.reposted_from && <> <Link to={`/listing/${ad.reposted_from}`}>آگهی پیشین همین خودرو</Link></>}
    </p>
  );
}

function Warnings({ ad, deal, state }: { ad: Ad; deal?: Deal; state: Judgement }) {
  const notes = new Set<string>();
  if (ad.price_basis_unclear) notes.add("این عدد به احتمال زیاد پیش‌پرداخت یا قسط است، نه قیمت کامل خودرو.");
  for (const flag of ad.cohort_flags ?? []) notes.add(FLAG_LABEL[flag] ?? flag);
  if (state.low && notes.size === 0) notes.add("این قیمت خیلی پایین‌تر از مشابه‌هاست؛ شاید پیش‌پرداخت یا اشتباه ثبت باشد.");
  if (deal?.deal_status === "check" && deal.deal_reasons?.length) {
    notes.add(`پیش از تصمیم بررسی کنید: ${deal.deal_reasons.map((r) => DEAL_REASON[r] ?? r).join("، ")}`);
  }
  // Name the field the flag came from: it fires first on the seller's own body
  // status, and only then on the words of the ad.
  if (ad.condition_flagged) {
    notes.add(ad.condition_band && ad.condition_band !== "clean" && ad.body_status
      ? `فروشنده بدنه را «${faName(ad.body_status)}» ثبت کرده است.`
      : "نوشته‌ی آگهی به تصادف، پلاک منطقه آزاد یا مانند آن اشاره دارد. آن را بخوانید.");
  }
  if (ad.mileage_implausible) notes.add("کارکرد نوشته‌شده باورپذیر نیست و در قیمت حساب نشده است.");
  if (!notes.size) return null;
  return <ul className="car-warn" aria-label="هشدارها">{[...notes].map((n) => <li key={n}>{n}</li>)}</ul>;
}

/** The answer in words. Never one number when the evidence is thin. */
function Headline({ ad, fair, state }: { ad: Ad; fair: FairPrice; state: Judgement }) {
  const range = fair.tape?.range;
  const price = ad.current_price;
  if (!range) {
    return (
      <>
        <strong>آگهی مشابهی برای مقایسه نیست</strong>
        <p>هیچ خودرویی با همین تیپ، سال و وضعیت در فروش نیست.</p>
      </>
    );
  }
  const similar = `${faCount(range.count)} آگهی مشابه`;
  if (state.thin) {
    return (
      <>
        <strong>مشابه‌ها از {faRange(range.low, range.high)}</strong>
        <p className="rare">
          {range.reasons.includes("few_peers")
            ? `داده کم: فقط ${similar}` : `داده کم: قیمت ${similar} پراکنده است`}
        </p>
      </>
    );
  }
  return (
    <>
      <strong>
        {state.doubtful ? "شاید این قیمت کامل خودرو نباشد"
          : price ? gapWords(price, range.median) : `قیمت معمول: ${faMoney(range.median)}`}
      </strong>
      <p>
        {price ? `قیمت معمول ${faMoney(range.median)} تومان، از ${similar}` : `از ${similar}`}
      </p>
    </>
  );
}

function Facts({ ad, days }: { ad: Ad; days: number | null }) {
  const gone = ad.status === "removed";
  const seller = ad.seller_type === "dealer" ? faName(`نمایشگاه ${ad.dealer_name ?? ""}`.trim())
    : ad.seller_type === "private" ? "شخصی" : "نامشخص";
  const rows: [string, ReactNode][] = [
    ["کارکرد", ad.mileage == null ? "نامشخص" : ad.mileage === 0 ? "صفر کیلومتر" : `${faCount(ad.mileage)} کیلومتر`],
    ["بدنه", faName(ad.body_status || "نامشخص")],
    ["فروشنده", ad.seller_authenticated ? `${seller}، احراز شده` : seller],
    [gone ? "در فروش بود" : "در فروش", days == null ? "نامشخص" : days === 0 ? (gone ? "کمتر از یک روز" : "از امروز") : `${faCount(days)} روز`],
  ];
  return <dl className="car-facts">{rows.map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>;
}

const PLATE_NOTE = {
  free_zone: "پلاک منطقه آزاد: فقط با خودروهای پلاک منطقه آزاد مقایسه شده است.",
  taxi: "تاکسی: فقط با تاکسی‌ها مقایسه شده است.",
} as const;

function TapeSection({ ad, fair, thin }: { ad: Ad; fair: FairPrice; thin: boolean }) {
  const mlEnabled = useMlEnabled();
  const d = fair.distribution;
  return (
    <section className="car-tape" aria-label="جای این قیمت میان آگهی‌های مشابه">
      {fair.tape && <PriceTape prices={fair.tape.prices} range={fair.tape.range} mine={ad.current_price} />}
      <div className="car-notes">
        {fair.plate && <p>{PLATE_NOTE[fair.plate]}</p>}
        {ad.model_id != null && (
          <Link to={`/price${qs({
            model: ad.model_id, variant: ad.variant_id ?? undefined, year: ad.year_jalali ?? undefined,
          })}`}>
            قیمت سال‌ها و تیپ‌های دیگر
          </Link>
        )}
        <HowWeKnow>
          <p>
            {fair.tape?.range.reasons.includes("near_year")
              ? "برای همین سال آگهی کافی نبود، پس همین تیپ در سال‌های نزدیک هم حساب شده است. "
              : "مشابه یعنی همین تیپ و سال، با همین وضعیت بدنه و نوع پلاک. "}
            قیمت‌ها پیشنهاد فروشنده‌اند.
          </p>
          {thin ? <p>آگهی مشابه کم یا پراکنده است، پس بازه را عمداً پهن گرفته‌ایم و درباره‌ی این قیمت حکم نمی‌دهیم.</p> : (
            <>
              {fair.position_pct != null && <p>این آگهی گران‌تر از {faPct(fair.position_pct)} مشابه‌هاست.</p>}
              {fair.fair_value != null && <p>با در نظر گرفتن کارکرد، قیمت معمول {faMoney(fair.fair_value)} تومان می‌شود.</p>}
              {d?.mode?.value != null && (
                <p>پرتکرارترین قیمت {faMoney(d.mode.value)} تومان است، در {faCount(d.mode.count)} آگهی.</p>
              )}
            </>
          )}
          {fair.cohort_stale && <p>آگهی‌های مشابه مدتی است دوباره دیده نشده‌اند.</p>}
          {fair.peers && fair.peers.length > 0 && (
            <p className="car-peers">
              آگهی‌های مشابه: {fair.peers.map((c, i) => <Link key={c} to={`/listing/${c}`}>آگهی {faCount(i + 1)}</Link>)}
            </p>
          )}
          <p><Link to="/methodology">روش محاسبه</Link></p>
        </HowWeKnow>
        {mlEnabled && <ModelEstimate code={ad.code} lowConfidence={thin} />}
      </div>
    </section>
  );
}

function StepsPart({ history, ad, end }: { history: PricePoint[]; ad: Ad; end: number }) {
  const steps = priceSteps(history);
  if (!steps.length) {
    return (
      <>
        <h2>سابقه‌ی قیمتی ندارد</h2>
        <p className="soft">{ad.current_price ? "هنوز قیمتی برای این آگهی ثبت نکرده‌ایم." : "فروشنده قیمتی ننوشته است."}</p>
      </>
    );
  }
  const first = steps[0];
  const change = Math.round((steps[steps.length - 1].price / first.price - 1) * 100);
  return (
    <>
      <h2>{stepsHeading(steps)}</h2>
      <p className="soft">
        {steps.length === 1 ? `از ${faDay(first.at, LONG_DAY)} همین قیمت را دارد.`
          : change === 0 ? "حالا تقریباً همان قیمت روز اول است."
            : `حالا ${faPct(change)} ${change < 0 ? "پایین‌تر" : "بالاتر"} از روز اول است.`}
      </p>
      {steps.length > 1 && (
        <>
          <PriceSteps steps={steps} end={end} over={ad.status === "removed"} />
          <HowWeKnow label="همه‌ی قیمت‌ها">
            <ul className="car-prices">
              {[...steps].reverse().map((s) => (
                <li key={s.at}><span>{faDay(s.at, LONG_DAY)}</span><b>{faMoney(s.price)}</b></li>
              ))}
            </ul>
          </HowWeKnow>
        </>
      )}
    </>
  );
}

function DaysPart({ ad, days }: { ad: Ad; days: number }) {
  const liquidity = useQuery({
    queryKey: ["liquidity", ad.model_id],
    enabled: ad.model_id != null,
    staleTime: 30 * 60_000,
    queryFn: ({ signal }) => api.get<Liquidity>(`/api/research/liquidity/${ad.model_id}/`, signal),
  });
  const found = liquidity.data?.available === false ? undefined : liquidity.data;
  const usual = found?.median_days == null ? null : Math.max(1, Math.round(found.median_days));
  const gone = ad.status === "removed";
  return (
    <div className="car-days">
      <h2>{days === 0 ? (gone ? "کمتر از یک روز در فروش بود" : "امروز آگهی شده") : `${faCount(days)} روز در فروش${gone ? " بود" : ""}`}</h2>
      <DaysBar days={days} usual={usual} />
      <p className="soft">
        {usual != null ? <><b className="usual">معمول: {faCount(usual)} روز.</b> نیمی از آگهی‌های این مدل تا آن روز از باما برداشته می‌شوند.</>
          : found?.median_days_at_least != null
            ? `بیشتر آگهی‌های این مدل بیش از ${faCount(found.median_days_at_least)} روز می‌مانند.`
            : !liquidity.isLoading && "هنوز نمی‌دانیم آگهی‌های این مدل معمولاً چند روز می‌مانند."}
      </p>
    </div>
  );
}

function TrendPart({ ad }: { ad: Ad }) {
  const trend = useQuery({
    queryKey: ["home-trend", ad.model_id],
    staleTime: 30 * 60_000,
    queryFn: ({ signal }) => api.get<Trend>(
      `/api/analytics/market-index/${qs({ scope: "model", id: ad.model_id ?? undefined, days: TREND_DAYS })}`, signal),
  });
  const start = trend.data?.window.first_date;
  return (
    <div className="car-trend trends">
      <h2>
        {fullName(ad.brand_name, ad.model_name)}{start && ` از ${faDay(start, { month: "long" })} تا امروز`}
      </h2>
      <Async query={trend} shape="chart">{(t) => <TrendBody trend={t} />}</Async>
    </div>
  );
}

function Similar({ ad }: { ad: Ad }) {
  const similar = useQuery({
    queryKey: ["similar", ad.code],
    queryFn: ({ signal }) => api.get<{ results: Deal[] }>(`/api/ads/${ad.code}/similar/`, signal),
  });
  const rows = similar.data?.results;
  return (
    <section>
      <div className="section-head">
        <h2>{rows?.length === 0 ? "خودروی مشابهی در فروش نیست" : "خودروهای مشابه"}</h2>
        {ad.model_id != null && (
          <Link to={`/cars${qs({ model: ad.model_id })}`}>همه‌ی آگهی‌های {fullName(ad.brand_name, ad.model_name)}</Link>
        )}
      </div>
      {rows?.length !== 0 && (
        <Async query={similar} shape="cards">
          {({ results }) => (
            <>
              <div className="pic-cards similar">{results.map((d) => <PictureCard key={d.code} deal={d} />)}</div>
              {results.some((d) => dealLabel(d) !== "rare") && (
                <p className="soft strip-scale">
                  خط زیر هر قیمت: راست {faPct(STRIP_REACH)} ارزان‌تر، چپ {faPct(STRIP_REACH)} گران‌تر از قیمت معمول
                </p>
              )}
            </>
          )}
        </Async>
      )}
    </section>
  );
}

function SellerWords({ ad }: { ad: Ad }) {
  const rows = ([
    ["سال ساخت", ad.year_jalali && faName(`${ad.year_jalali} (${ad.year_jalali + 621})`)],
    ["تیپ", faName(ad.variant_name)],
    ["گیربکس", ad.transmission],
    ["سوخت", ad.fuel],
    ["نوع بدنه", ad.body_type],
    ["شهر", faName([ad.city_name, ad.district].filter(Boolean).join("، "))],
    ["اولین بار دیده شد", ad.first_seen_at && faDay(ad.first_seen_at, LONG_DAY)],
    ["آخرین تغییر در باما", ad.publish_at && faDay(ad.publish_at, LONG_DAY)],
  ] as [string, string | null][]).filter(([, v]) => v);
  return (
    <section className="car-words">
      <div>
        <h2>نوشته‌ی فروشنده</h2>
        <p dir="auto">{ad.description || "فروشنده توضیحی ننوشته است."}</p>
      </div>
      <dl className="car-specs">{rows.map(([k, v]) => <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>
    </section>
  );
}

function FollowPitch({ ad }: { ad: Ad }) {
  const { user } = useAuth();
  if (ad.model_id == null) return null;
  return (
    <section className="pitch bleed">
      <div>
        <h2>قیمت خودروهای مثل این را دنبال کنید</h2>
        <p className="soft">
          {user ? "تغییرها را در صفحه‌ی «من» می‌بینید." : "تغییرها را در صفحه‌ی «من» می‌بینید. حساب رایگان می‌خواهد."}
        </p>
      </div>
      <FollowButton scope={{
        model: String(ad.model_id),
        variant: ad.variant_id != null ? String(ad.variant_id) : undefined,
        year: ad.year_jalali != null ? String(ad.year_jalali) : undefined,
      }} />
    </section>
  );
}

/** The queries start together, but nothing under the photo is drawn before the
 *  car itself is: the rest would only be pushed down when it lands. */
function Car({ ad, fair, deal, history }: {
  ad: Ad;
  fair: UseQueryResult<FairPrice>;
  deal: UseQueryResult<Deal>;
  history: UseQueryResult<{ series?: PricePoint[] }>;
}) {
  const navigate = useNavigate();
  // Bama writes «پژو، 206»; the comma belongs to its form, not to the name.
  const name = faName(ad.title.replace("،", ""));
  const photos = ad.image_urls?.length ? ad.image_urls : ad.image_url ? [ad.image_url] : [];
  const gone = ad.status === "removed" ? ad.removed_at ?? ad.last_seen_at : null;
  const end = gone ? Date.parse(gone) : Date.now();
  // Bama restarts its date when the seller renews the ad; our first sight does not.
  const starts = [ad.first_seen_at, ad.publish_at].filter(Boolean).map((d) => Date.parse(d!));
  const days = starts.length ? Math.max(0, Math.floor((end - Math.min(...starts)) / DAY)) : null;
  const state = judge(ad, fair.data, deal.data);
  // A price that never changed leaves half the band empty; the days fill it.
  const flat = history.isError || (history.data && priceSteps(history.data.series ?? []).length < 2);
  const onSale = days != null && <DaysPart ad={ad} days={days} />;
  // Neither the word nor the warning may change after it is read.
  const judged = !fair.isLoading && !deal.isLoading;
  return (
    <>
      <section className="car-stage bleed">
        {window.history.length > 1
          ? <button type="button" className="car-back" onClick={() => navigate(-1)}>بازگشت</button>
          : <Link className="car-back" to="/cars">همه‌ی خودروها</Link>}
        <h1>{name}</h1>
        <p>{[faName(trimNote(ad.title, ad.variant_name)), faName(ad.year_jalali), faName(ad.city_name)]
          .filter(Boolean).join("، ")}</p>
        <Gallery name={name} urls={photos} />
      </section>
      <section className="car-answer">
        <div>
          {ad.status && ad.status !== "active" && <ListingState ad={ad} />}
          {ad.current_price
            ? <PricePlate price={ad.current_price} label={judged ? state.label : undefined} />
            : <p className="car-noprice">قیمت در آگهی نیامده است</p>}
          <div className="car-headline">
            <Async query={{ ...fair, isLoading: !judged, data: fair.data && { fair: fair.data } }}>
              {(data) => <Headline ad={ad} fair={data.fair} state={state} />}
            </Async>
          </div>
          {judged && <Warnings ad={ad} deal={deal.data} state={state} />}
          <div className="car-actions">
            <BamaLink href={ad.bama_url} className="main">دیدن آگهی در باما</BamaLink>
            <ListingActions code={ad.code} />
          </div>
        </div>
        <Facts ad={ad} days={days} />
      </section>
      {fair.isLoading ? <div className="tape-wait" /> : fair.data && <TapeSection ad={ad} fair={fair.data} thin={state.thin} />}
      <section className="car-band bleed">
        <div>
          <Async query={history} shape="chart">
            {(rows) => <StepsPart history={rows.series ?? []} ad={ad} end={end} />}
          </Async>
          {flat && onSale}
        </div>
        <div>
          {!flat && onSale}
          {ad.model_id != null && <TrendPart ad={ad} />}
        </div>
      </section>
      <SellerWords ad={ad} />
      <Similar ad={ad} />
      <FollowPitch ad={ad} />
    </>
  );
}

export function ListingDetail() {
  const { code = "" } = useParams();
  const ad = useQuery({
    queryKey: ["ad", code],
    queryFn: ({ signal }) => api.get<Ad>(`/api/ads/${code}/`, signal),
    enabled: !!code,
  });
  const fair = useQuery({
    queryKey: ["fair-price", code],
    queryFn: ({ signal }) => api.get<FairPrice>(`/api/ads/${code}/fair-price/`, signal),
    enabled: !!code,
  });
  const history = useQuery({
    queryKey: ["price-history", code],
    queryFn: ({ signal }) => api.get<{ series?: PricePoint[] }>(`/api/ads/${code}/price-history/`, signal),
    enabled: !!code,
  });
  // Not on the board is the common case, not a failure: never retried or shown.
  const deal = useQuery({
    queryKey: ["deal-score", code],
    enabled: !!code,
    retry: false,
    queryFn: ({ signal }) => api.get<Deal>(`/api/analytics/deal-scores/${code}/`, signal),
  });
  return (
    <div className="front car-page">
      {ad.error instanceof ApiError && ad.error.status === 404 ? (
        <section className="state">
          <h1>این آگهی پیدا نشد</h1>
          <p>شاید حذف شده یا نشانی اشتباه است.</p>
          <Link to="/cars" className="empty-action">دیدن خودروها</Link>
        </section>
      ) : (
        <Async query={ad}>
          {(data) => <Car key={code} ad={data} fair={fair} deal={deal} history={history} />}
        </Async>
      )}
      <footer className="soft">
        همه‌ی قیمت‌ها قیمت پیشنهادی فروشنده در آگهی‌های باما است، نه قیمت فروش.{" "}
        <Link to="/methodology">چطور می‌دانیم؟</Link>
      </footer>
    </div>
  );
}
