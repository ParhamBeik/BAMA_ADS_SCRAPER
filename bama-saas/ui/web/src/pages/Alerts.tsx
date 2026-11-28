/**
 * The alert feed, and the rules that fill it.
 *
 * Before this screen the app's only notifier was a staff-owned singleton
 * pointed at one Telegram chat: "tell me when a good deal appears" was the
 * headline of the product's third question and it was invisible to every
 * ordinary account.
 *
 * Two product decisions are visible here.
 *
 * **An alert keeps what was true when it fired.** The discount and peer median
 * shown are the values stored on the delivery, not a live join to the deal
 * board — that table is dropped and rebuilt on a schedule, so a joined feed
 * would blank out an alert the moment its listing stopped qualifying, which is
 * exactly the moment the reader most needs to see what it said.
 *
 * **A rule cannot be looser than the fair-price engine.** `min_peers` is
 * floored at 8 by the API, because below that the median being compared against
 * is not one the app will quote — let alone wake somebody up for.
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useMlEnabled } from "../auth";
import { Link, useSearchParams } from "react-router-dom";
import { BellOff, Pencil, Plus, Trash2, X } from "lucide-react";
import { api } from "../api";
import type { Paginated } from "../api";
import { Async, BamaLink, Card, Fa, NumberInput, Table, Thumb, HowWeKnow, humanError, useUndo } from "../ui";
import { km, num, parseBudget, pct, toman } from "../format";
import { ModelCombobox } from "../components/ModelCombobox";
import { useBrands } from "../catalogue";
import { Button } from "../components/ui/button";
import { Label } from "../components/ui/label";
import { Switch } from "../components/ui/switch";

interface Alert {
  id: number;
  code: string;
  title: string;
  price: number | null;
  year: number | null;
  mileage: number | null;
  city_name: string;
  status: string;
  image_url: string;
  bama_url: string;
  discount_pct: number | null;
  peer_median: number | null;
  residual_pct: number | null;
  rule_name: string;
  created_at: string;
  read_at: string | null;
}

interface Rule {
  id: number;
  name: string;
  enabled: boolean;
  brand_slug: string;
  model: number | null;
  variant: number | null;
  year_jalali: number | null;
  model_name: string;
  brand_name: string;
  min_discount_pct: number;
  min_residual_pct: number | null;
  min_peers: number;
  price_min: number | null;
  price_max: number | null;
  mileage_max: number | null;
  exclude_review: boolean;
  telegram_chat_id: string;
  model_ids: number[];
  brand_slugs: string[];
  cars: (
    | { kind: "brand"; id: string; brand_slug: string; brand: string }
    | { kind: "model"; id: number; brand_slug: string; brand: string; model: string }
  )[];
}

/** `brand` is the slug a model belongs to, or the brand itself. */
interface PickedCar { kind: "model" | "brand"; id: string; label: string; brand: string }
const MAX_CARS = 10;

const MIN_PEERS = 8;

function RuleForm({
  rule,
  initialModel,
  onDone,
}: {
  rule?: Rule;
  initialModel?: { id: string; label: string };
  onDone: () => void;
}) {
  const mlEnabled = useMlEnabled();
  const client = useQueryClient();
  const [brandQuery, setBrandQuery] = useState("");
  const [cars, setCars] = useState<PickedCar[]>(() => {
    const existing = (rule?.cars ?? []).map((c) => ({
      kind: c.kind, id: String(c.id), brand: c.brand_slug,
      label: c.kind === "brand" ? `همه‌ی ${c.brand}` : `${c.brand} ${c.model}`,
    }));
    if (existing.length || !initialModel) return existing;
    return [{ kind: "model", id: initialModel.id, label: initialModel.label, brand: "" }];
  });
  const { list: brandList } = useBrands();
  const filteredBrands = brandQuery.trim()
    ? brandList.filter((b) =>
        b.name_fa.includes(brandQuery.trim()) || b.slug.toLowerCase().includes(brandQuery.trim().toLowerCase())
      ).slice(0, 8)
    : [];
  // A brand and one of its models do not sit side by side: the server reads
  // that pair as "only this model" (`car_scope_q`), so "all Peugeot" beside a
  // 206 alerted on 206s alone. The newer pick replaces the other.
  const addCar = (car: PickedCar) =>
    setCars((now) => {
      if (now.some((c) => c.kind === car.kind && c.id === car.id)) return now;
      const kept = now.filter((c) => c.brand !== car.brand || c.kind === car.kind);
      return kept.length >= MAX_CARS ? now : [...kept, car];
    });
  const [form, setForm] = useState({
    name: rule?.name ?? "",
    min_discount_pct: (rule?.min_discount_pct ?? 12) as string | number,
    min_residual_pct: (rule?.min_residual_pct ?? "") as string | number,
    min_peers: rule?.min_peers ?? MIN_PEERS,
    price_max: rule?.price_max != null ? rule.price_max.toLocaleString("en-US") : "",
    mileage_max: (rule?.mileage_max ?? "") as string | number,
    exclude_review: rule?.exclude_review ?? true,
  });
  // The server refuses 0 and 100; say so beside the field, in Persian, before asking it.
  const discount = Number(form.min_discount_pct);
  const discountBad = !(discount > 0 && discount < 100);
  const priceMax = form.price_max.trim() ? parseBudget(form.price_max) : null;
  const priceBad = !!form.price_max.trim() && priceMax == null;

  const create = useMutation({
    mutationFn: () =>
      api[rule ? "patch" : "post"]<Rule>(rule ? `/api/alert-rules/${rule.id}/` : "/api/alert-rules/", {
        ...form,
        min_discount_pct: discount,
        model_ids: cars.filter((c) => c.kind === "model").map((c) => Number(c.id)),
        brand_slugs: cars.filter((c) => c.kind === "brand").map((c) => c.id),
        price_max: priceMax,
        mileage_max: form.mileage_max === "" ? null : Number(form.mileage_max),
        min_residual_pct:
          form.min_residual_pct === "" ? null : Number(form.min_residual_pct),
      }),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["alert-rules"] });
      onDone();
    },
  });

  const field =
    "border-border bg-panel w-full rounded-md border px-2.5 py-1.5 text-sm";

  return (
    <div className="stack">
      <div className="grid cols-2 gap-3">
        <label className="grid gap-1.5">
          <span className="text-muted-foreground text-xs font-semibold">نام قاعده</span>
          <input
            className={field}
            value={form.name}
            placeholder="مثلاً: پژو 206 زیر 800 میلیون"
            onChange={(e) => setForm({ ...form, name: e.target.value })}
          />
        </label>
        <div className="grid gap-1.5">
          <span className="text-muted-foreground text-xs font-semibold">
            خودروها {cars.length === 0 && "(خالی = همه خودروها)"}
          </span>
          {cars.length > 0 && (
            <div className="chips">
              {cars.map((c) => (
                <span key={`${c.kind}-${c.id}`} className="chip">
                  <Fa>{c.label}</Fa>
                  <button type="button" aria-label={`حذف ${c.label}`}
                          onClick={() => setCars(cars.filter((x) => x !== c))}>
                    <X size={12} />
                  </button>
                </span>
              ))}
            </div>
          )}
          <ModelCombobox
            placeholder="افزودن مدل…"
            onSelect={(picked) => picked && addCar({
              kind: "model", id: String(picked.id), label: `${picked.brand_name} ${picked.name_fa}`,
              brand: picked.brand_slug,
            })}
          />
          <div className="relative">
            <input
              type="search"
              className={field}
              value={brandQuery}
              placeholder="یا جست‌وجوی برند (همه‌ی مدل‌ها)…"
              aria-label="جست‌وجوی برند برای همه‌ی مدل‌ها"
              onChange={(e) => setBrandQuery(e.target.value)}
            />
            {filteredBrands.length > 0 && (
              <ul className="border-border bg-panel absolute z-20 mt-1 max-h-48 w-full overflow-y-auto rounded-md border p-1 shadow-md">
                {filteredBrands.map((b) => (
                  <li key={b.slug}>
                    <button
                      type="button"
                      className="hover:bg-accent w-full rounded px-2 py-1 text-right text-sm"
                      onClick={() => {
                        addCar({ kind: "brand", id: b.slug, label: `همه‌ی ${b.name_fa}`, brand: b.slug });
                        setBrandQuery("");
                      }}
                    >
                      <Fa>{b.name_fa}</Fa>
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
        <label className="grid gap-1.5">
          <span className="text-muted-foreground text-xs font-semibold">
            کمترین تخفیف (%)
          </span>
          <NumberInput
            className={field}
            value={form.min_discount_pct}
            onChange={(e) =>
              setForm({ ...form, min_discount_pct: e.target.value })
            }
          />
          {discountBad && (
            <span className="badge warn">عددی بین 1 تا 99 بنویسید.</span>
          )}
        </label>
        {mlEnabled && (
          <label className="grid gap-1.5">
            <span className="text-muted-foreground text-xs font-semibold">
              کمترین اختلاف با برآورد مدل (%)
            </span>
            <NumberInput
              className={field}
              value={form.min_residual_pct}
              placeholder="اختیاری"
              onChange={(e) =>
                setForm({ ...form, min_residual_pct: e.target.value })
              }
            />
            <span className="text-muted-foreground text-[11px]">
              خالی = فقط تخفیف نسبت به میانه هم‌گروه؛ عدد = زیر برآورد مدل هم باشد.
            </span>
          </label>
        )}
        <label className="grid gap-1.5">
          <span className="text-muted-foreground text-xs font-semibold">
            بیشترین قیمت
          </span>
          <input
            className={field}
            value={form.price_max}
            placeholder="مثلاً 800 میلیون"
            onChange={(e) => setForm({ ...form, price_max: e.target.value })}
          />
          {priceMax != null && (
            <span className="stat-sub">یعنی تا <bdi>{toman(priceMax)}</bdi> تومان</span>
          )}
          {priceBad && <span className="badge warn">این مبلغ خوانده نشد.</span>}
        </label>
        <label className="grid gap-1.5">
          <span className="text-muted-foreground text-xs font-semibold">
            بیشترین کارکرد (کیلومتر)
          </span>
          <NumberInput
            className={field}
            value={form.mileage_max}
            onChange={(e) => setForm({ ...form, mileage_max: e.target.value })}
          />
        </label>
      </div>

      <div className="flex items-center justify-between gap-3">
        <Label htmlFor="excl" className="text-sm">
          خودروهای رنگ‌شده و تعویضی را کنار بگذار
          <span className="stat-sub block">
            آگهی‌هایی که خودشان ارزانی‌شان را توضیح می‌دهند، پیشنهاد نیستند.
          </span>
        </Label>
        <Switch
          id="excl"
          checked={form.exclude_review}
          onCheckedChange={(v) => setForm({ ...form, exclude_review: v })}
        />
      </div>

      <div className="row">
        <Button onClick={() => create.mutate()}
                disabled={create.isPending || discountBad || priceBad}>
          {create.isPending ? "در حال ذخیره…" : rule ? "ذخیره تغییرات" : "ساخت قاعده"}
        </Button>
        <Button variant="ghost" onClick={onDone}>انصراف</Button>
        {create.isError && (
          <span className="badge warn">
            {humanError(create.error)}
          </span>
        )}
      </div>
    </div>
  );
}

function Rules({ initialModel }: { initialModel?: { id: string; label: string } }) {
  const mlEnabled = useMlEnabled();
  const client = useQueryClient();
  const [adding, setAdding] = useState(Boolean(initialModel));
  const [editing, setEditing] = useState<Rule | null>(null);
  const { offer, bar } = useUndo();
  const rules = useQuery({
    queryKey: ["alert-rules"],
    queryFn: ({ signal }) => api.get<Paginated<Rule>>("/api/alert-rules/", signal),
  });

  const remove = useMutation({
    mutationFn: (rule: Rule) => api.del(`/api/alert-rules/${rule.id}/`),
    onSuccess: (_, rule) => {
      client.invalidateQueries({ queryKey: ["alert-rules"] });
      offer("قاعده حذف شد", async () => {
        const { name, enabled, brand_slug, model, variant, year_jalali, min_discount_pct,
                min_residual_pct, min_peers, price_min, price_max, mileage_max,
                exclude_review, telegram_chat_id, model_ids, brand_slugs } = rule;
        await api.post("/api/alert-rules/", {
          name, enabled, brand_slug, model, variant, year_jalali, min_discount_pct,
          min_residual_pct, min_peers, price_min, price_max, mileage_max,
          exclude_review, telegram_chat_id, model_ids, brand_slugs,
        });
        client.invalidateQueries({ queryKey: ["alert-rules"] });
      });
    },
  });

  const toggle = useMutation({
    mutationFn: (rule: Rule) =>
      api.patch(`/api/alert-rules/${rule.id}/`, { enabled: !rule.enabled }),
    onSuccess: () => client.invalidateQueries({ queryKey: ["alert-rules"] }),
  });

  return (
    <Card
      title="قاعده‌های اعلان"
      action={
        !adding && (
          <Button variant="outline" size="sm" onClick={() => { setEditing(null); setAdding(true); }}>
            <Plus className="size-4" /> قاعده تازه
          </Button>
        )
      }
    >
      {adding && <RuleForm initialModel={initialModel} onDone={() => setAdding(false)} />}
      {!adding && editing && <RuleForm key={editing.id} rule={editing} onDone={() => setEditing(null)} />}
      <Async query={rules} shape="table" empty="هنوز قاعده‌ای نساخته‌اید.">
        {(data) =>
          data.results.length ? (
            <Table
              head={["قاعده", "خودرو", "کمترین تخفیف", "روشن", <span key="d" className="sr-only">حذف</span>]}
            >
              {data.results.map((rule) => (
                <tr key={rule.id}>
                  <td><Fa>{rule.name || "بدون نام"}</Fa></td>
                  <td>
                    <Fa>{[
                      rule.model_name && `${rule.brand_name} ${rule.model_name}`,
                      ...rule.cars.map((c) => c.kind === "brand"
                        ? `همه‌ی ${c.brand}` : `${c.brand} ${c.model}`),
                    ].filter(Boolean).join("، ") || "همه خودروها"}</Fa>
                    {rule.price_max != null && (
                      <div className="stat-sub">تا <bdi>{toman(rule.price_max)}</bdi> تومان</div>
                    )}
                    {rule.mileage_max != null && (
                      <div className="stat-sub">کارکرد تا {num(rule.mileage_max)} کیلومتر</div>
                    )}
                    {rule.exclude_review && (
                      <div className="stat-sub">بدون رنگ‌شده و تعویضی</div>
                    )}
                  </td>
                  <td className="num">
                    {pct(rule.min_discount_pct, 0)}
                    {mlEnabled && rule.min_residual_pct != null && (
                      <div className="stat-sub">مدل {pct(rule.min_residual_pct, 0)}</div>
                    )}
                  </td>
                  <td>
                    <Switch
                      checked={rule.enabled}
                      aria-label="روشن یا خاموش"
                      onCheckedChange={() => toggle.mutate(rule)}
                    />
                  </td>
                  <td className="num rule-actions">
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label="ویرایش قاعده"
                      onClick={() => { setAdding(false); setEditing(rule); }}
                    >
                      <Pencil className="size-4" />
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label="حذف قاعده"
                      onClick={() => remove.mutate(rule)}
                    >
                      <Trash2 className="size-4" />
                    </Button>
                  </td>
                </tr>
              ))}
            </Table>
          ) : (
            <div className="state">
              <strong>هنوز قاعده‌ای نساخته‌اید.</strong>
              <p className="empty-hint">
                یک قاعده بسازید تا وقتی آگهی مناسبی پیدا شد همین‌جا به شما گفته شود.
              </p>
            </div>
          )
        }
      </Async>
      {bar}
    </Card>
  );
}

export function Alerts() {
  const mlEnabled = useMlEnabled();
  const client = useQueryClient();
  const [searchParams] = useSearchParams();
  const prefillModel = searchParams.get("model");
  const initialModel = prefillModel
    ? { id: prefillModel, label: searchParams.get("label") || `مدل #${prefillModel}` }
    : undefined;
  const feed = useQuery({
    queryKey: ["alerts"],
    queryFn: ({ signal }) => api.get<Paginated<Alert>>("/api/alerts/", signal),
  });

  const markRead = useMutation({
    mutationFn: () => api.post("/api/alerts/mark-read/", {}),
    onSuccess: () => {
      client.invalidateQueries({ queryKey: ["alerts"] });
      client.invalidateQueries({ queryKey: ["alerts-unread"] });
    },
  });

  // Opening the feed is reading it. Fired once on mount rather than per render,
  // and only when there is something unread — otherwise every visit writes.
  const unread = feed.data?.results?.some((a) => !a.read_at) ?? false;
  useEffect(() => {
    if (unread && !markRead.isPending) markRead.mutate();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [unread]);

  // Same key as `Rules`, so this is the one request both read.
  const rules = useQuery({
    queryKey: ["alert-rules"],
    queryFn: ({ signal }) => api.get<Paginated<Rule>>("/api/alert-rules/", signal),
  });
  // No rule and nothing received: the empty inbox said only "make a rule
  // below", so the rule maker comes first and stands alone.
  if (rules.data?.results.length === 0 && feed.data?.results.length === 0) {
    return (
      <div className="stack">
        <p className="stat-sub">
          اعلان‌ها هر ۱۵ دقیقه از روی فهرست معامله‌ها ساخته می‌شوند. یک قاعده بسازید تا وقتی آگهی مناسبی پیدا شد خبر بگیرید.
        </p>
        <Rules initialModel={initialModel} />
      </div>
    );
  }

  return (
    <div className="stack">
      <Async query={feed} shape="cards" empty="هنوز اعلانی نرسیده است.">
        {(data) =>
          data.results.length ? (
            <div className="stack">
              <div className="grid-header">
                <h2 className="card-title">آگهی‌های رسیده</h2>
                <span className="stat-sub">{num(data.results.length)} آگهی</span>
              </div>
              <div className="card-grid">
                {data.results.map((alert) => (
                  <div key={alert.id} className="listing-card stretch-host">
                    <Thumb src={alert.image_url}>
                      {alert.discount_pct != null && (
                        <span className="ribbon">{pct(alert.discount_pct, 0)}</span>
                      )}
                    </Thumb>
                    <div className="listing-meta">
                      <strong>
                        <Link to={`/listing/${alert.code}`} className="stretch-link">
                          <Fa>{alert.title || alert.code}</Fa>
                        </Link>
                      </strong>
                      <div className="row">
                        <span className="deal-price">{toman(alert.price)}</span>
                        <span>{km(alert.mileage)}</span>
                        {/* The median as it stood when the alert fired, not as
                            it stands now — see the file header. */}
                        <span className="deal-median">{toman(alert.peer_median)}</span>
                      </div>
                      {mlEnabled && alert.residual_pct != null && (
                        <div className="stat-sub">
                          برآورد مدل: {pct(alert.residual_pct, 0)} ارزان‌تر
                        </div>
                      )}
                      <div className="row">
                        <Fa>{alert.city_name || "—"}</Fa>
                        <span>·</span>
                        <span>{alert.year ?? "—"}</span>
                      </div>
                      {alert.status !== "active" && (
                        <span className="badge warn">
                          <BellOff size={11} /> دیگر در باما فهرست نشده است
                        </span>
                      )}
                      <div className="row">
                        <BamaLink href={alert.bama_url} className="ghost above-stretch" />
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <Card title="آگهی‌های رسیده">
              <div className="state">
                <strong>هنوز اعلانی نرسیده است.</strong>
                <HowWeKnow><p>
                  اعلان‌ها هر 15 دقیقه از روی فهرست معامله‌ها ساخته می‌شوند. اگر
                  قاعده‌ای ندارید، پایین همین صفحه یکی بسازید.
                </p></HowWeKnow>
              </div>
            </Card>
          )
        }
      </Async>

      <Rules initialModel={initialModel} />
    </div>
  );
}
