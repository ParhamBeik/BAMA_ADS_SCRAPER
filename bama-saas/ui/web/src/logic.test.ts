/**
 * The pure logic behind the screens, and one deliberate cross-language mirror.
 *
 * Kept to functions with no React in them on purpose. Rendering tests would
 * need a DOM, a query client and a router around every component, and would
 * mostly assert that Radix still renders Radix. What is worth pinning here is
 * the arithmetic and the string formats that something *else* also depends on:
 * `scopeKey` mirrors a server function, and `toman` has to agree with the
 * Telegram notifier that quotes the same price.
 */
import { describe, expect, it } from "vitest";
import { conditionTag, onePerSeller, verdictNote } from "./components/DealCard";
import { scopeKey } from "./components/FollowButton";
import { qs } from "./filters";
import { ApiError } from "./api";
import { humanError } from "./ui";
import { isMobile, onlyDigits, phoneErrorText, showPhone } from "./phone";
import { mileageLabel } from "./components/FilterPanel";
import { dealLabel } from "./components/PictureCard";
import { gapWords, priceLabel, priceSteps, stepsHeading, stepsLayout, tapeLayout, type TapeRange } from "./components/PriceParts";
import { carName, fa, faAmount, faCount, faMoney, faName, faPct, faRange, fullName, modelYear, parseAmount, parseBudget, pct, toman, tomanRange, trimNote, bothDates, faDateTime, tooLow } from "./format";
import { modelFamilies } from "./components/ModelCombobox";

it("shows the server's own Persian sentence for a limit, and never an English one", () => {
  expect(humanError(new ApiError(429, "یک دقیقه صبر کنید."))).toBe("یک دقیقه صبر کنید.");
  expect(humanError(new ApiError(503, "فیلتر بیشتری بزنید."))).toBe("فیلتر بیشتری بزنید.");
  expect(humanError(new ApiError(429, "Request was throttled."))).toMatch(/^درخواست‌ها/);
  expect(humanError(new ApiError(503, "Request failed (503)"))).toMatch(/^خطایی/);
});

it("parses Persian and Arabic-Indic budget input without dropping its digits", () => {
  expect(parseBudget("۱٬۲۰۰٬۰۰۰٬۰۰۰")).toBe(1_200_000_000);
  expect(parseBudget("١٢٠٠٠٠٠٠٠٠")).toBe(1_200_000_000);
  expect(parseBudget("abc")).toBeNull();
  expect(parseBudget("800")).toBe(800_000_000);
  expect(parseBudget("۲")).toBe(2_000_000_000);
  expect(parseBudget("800 میلیون")).toBe(800_000_000);
});

it("reads a price the way it is said", () => {
  expect(parseAmount("۸۰۰ میلیون")).toBe(800_000_000);
  expect(parseAmount("1٫5 میلیارد")).toBe(1_500_000_000);
  expect(parseAmount("50 هزار")).toBe(50_000);
  expect(parseAmount("12.5")).toBe(13);
  expect(parseAmount("میلیون")).toBeNull();
});

it("names a mileage pair as one filter", () => {
  expect(mileageLabel("0", "0")).toBe("صفر کیلومتر");
  expect(mileageLabel("1", "5000")).toBe("کارکرد زیر 5,000");
  expect(mileageLabel("100001", undefined)).toBe("کارکرد بالای 100,001");
  expect(mileageLabel(undefined, undefined)).toBeNull();
});

/**
 * Exactly the strings `ScopedToACar.build_scope_key` produces.
 *
 * This is the mirror, and it is the reason the table is literal rather than
 * generated: the unique constraint that stops a user following «all of Peugeot»
 * twice is on the server's key, and this client decides whether to draw the
 * button as "followed" by comparing against it. If the two derivations drift,
 * the button reads "follow" for something already followed and pressing it
 * returns the existing row — a bug with no error to explain it.
 *
 * `tests/test_api.py::test_the_scope_key_format_is_the_one_the_client_mirrors`
 * asserts this same table on the Python side, so a change to either derivation
 * fails on one side or the other.
 */
const SCOPE_KEYS: ReadonlyArray<[Record<string, string>, string]> = [
  [{}, "market"],
  [{ brand: "peugeot" }, "brand:peugeot"],
  [{ model: "12" }, "model:12"],
  [{ brand: "peugeot", model: "12" }, "brand:peugeot/model:12"],
  [{ brand: "peugeot", model: "12", variant: "7" }, "brand:peugeot/model:12/variant:7"],
  [
    { brand: "peugeot", model: "12", variant: "7", year: "1401" },
    "brand:peugeot/model:12/variant:7/year:1401",
  ],
  // Narrowest last, and gaps simply omitted — which is what makes a prefix
  // match find everything under a brand.
  [{ brand: "peugeot", year: "1401" }, "brand:peugeot/year:1401"],
  [{ model: "12", year: "1401" }, "model:12/year:1401"],
];

describe("scopeKey", () => {
  it.each(SCOPE_KEYS)("%o -> %s", (scope, expected) => {
    expect(scopeKey(scope)).toBe(expected);
  });

  it("treats an empty string as an absent field, not as a value", () => {
    // A cleared picker writes "" into the URL rather than removing the param.
    // Read as a value it would produce "brand:" and match nothing on the server.
    expect(scopeKey({ brand: "", model: "12" })).toBe("model:12");
  });

  it("never returns an empty key", () => {
    // "" would compare equal to nothing and the button would render for the
    // whole market, where every alert matches.
    expect(scopeKey({})).toBe("market");
  });
});

describe("toman", () => {
  // The same thresholds `apps/core/notify.py:toman` applies (its English
  // Telegram text keeps "2.20B"; the UI spells the unit in Persian), because the deal
  // board and the Telegram message quote one price and disagreeing about its
  // magnitude is how a 2.2B car once read as "220M".
  it.each([
    [null, "—"],
    [undefined, "—"],
    [0, "0"],
    [999_999, "999,999"],
    [1_000_000, "1 میلیون"],
    [2_500_000, "3 میلیون"],
    [999_000_000, "999 میلیون"],
    [1_000_000_000, "1 میلیارد"],
    [2_200_000_000, "2.2 میلیارد"],
    [10_950_000_000, "10.95 میلیارد"],
  ])("%s -> %s", (value, expected) => {
    expect(toman(value)).toBe(expected);
  });

  it("switches unit exactly at the boundary, not near it", () => {
    expect(toman(999_999_999)).toBe("1000 میلیون");
    expect(toman(1_000_000_000)).toBe("1 میلیارد");
  });
});

describe("pct", () => {
  it.each([
    [null, "—"],
    [0, "0.0%"],
    [12.34, "12.3%"],
    [-5, "-5.0%"],
  ])("%s -> %s", (value, expected) => {
    expect(pct(value)).toBe(expected);
  });

  it("keeps zero distinct from absent", () => {
    // A 0% move is a fact; a missing one is not, and an em dash is how the
    // screens say so. `value == null` rather than a falsy check is what keeps
    // these apart.
    expect(pct(0)).not.toBe(pct(null));
  });
});

describe("qs", () => {
  it("omits undefined, null and empty values", () => {
    expect(qs({ a: 1, b: undefined, c: null, d: "", e: "x" })).toBe("?a=1&e=x");
  });

  it("returns an empty string rather than a bare question mark", () => {
    expect(qs({})).toBe("");
    expect(qs({ a: undefined })).toBe("");
  });

  it("keeps zero, which is a value", () => {
    // The same rule the backend states about mileage: "صفر کیلومتر" is 0, not
    // absent, so a falsy check here would silently drop the filter.
    expect(qs({ mileage_min: 0 })).toBe("?mileage_min=0");
  });

  it("percent-encodes Persian text", () => {
    expect(qs({ q: "پژو" })).toBe("?q=%D9%BE%DA%98%D9%88");
  });
});

describe("modelYear", () => {
  it("shows both calendars, the ad's own first", () => {
    expect(modelYear(1402)).toBe("1402 · 2023");
    expect(modelYear(1402, "gregorian")).toBe("1402 · 2023");
    expect(modelYear(null)).toBe("—");
  });
});

describe("conditionTag", () => {
  it("never names a clean body on a warning", () => {
    expect(conditionTag({ body_status: "بدون رنگ", condition_band: "clean" })).toBe("توضیحات آگهی را بخوانید");
    expect(conditionTag({ body_status: "دو لکه رنگ", condition_band: "painted" })).toBe("دو لکه رنگ");
  });
});

describe("verdictNote", () => {
  it("gives a review card with no named reason the gap itself as its reason", () => {
    expect(verdictNote({ deal_status: "check", deal_reasons: [] })).toBe("اختلاف قیمت غیرعادی زیاد است");
  });

  it("names the reasons a cheap car went to review", () => {
    expect(verdictNote({ deal_status: "check", deal_reasons: ["stale_price"], price_age_days: 40 }))
      .toBe(`قیمت قدیمی · قیمت بدون تغییر از ${fa(40)} روز پیش`);
  });
  it("states the comparison behind a deal", () => {
    expect(verdictNote({ deal_status: "deal", cheaper_than_pct: 90, fresh_peers: 20, price_age_days: 0 }))
      .toBe(`ارزان‌تر از ${fa(90)}% از ${fa(20)} آگهی تازه · قیمت امروز`);
  });
  it("says nothing when no peer group could judge", () => {
    expect(verdictNote({ deal_status: null })).toBeNull();
  });
});

describe("tomanRange", () => {
  it("says the shared unit once", () => {
    expect(tomanRange(1_130_000_000, 1_370_000_000)).toBe("1.13 – 1.37 میلیارد");
  });
  it("keeps both units when they differ", () => {
    expect(tomanRange(950_000_000, 1_100_000_000)).toBe("950 میلیون – 1.1 میلیارد");
  });
});

it("names a car without the words its trim repeats", () => {
  expect(carName("کیا", "ریو (مونتاژ) دنده ای", "دنده ای")).toBe("کیا ریو (مونتاژ) دنده ای");
  expect(carName("ام وی ام", "110 دنده ای", "4 سیلندر دنده ای")).toBe("ام وی ام 110 دنده ای 4 سیلندر");
  expect(carName("پژو", "206 دنده ای", "تیپ 2")).toBe("پژو 206 دنده ای تیپ 2");
  expect(carName("پژو", "206", "")).toBe("پژو 206");
});

it("keeps one car per dealer on a shortlist, and every private seller", () => {
  const rows = [
    { code: "a", dealer_id: 5175 }, { code: "b", dealer_id: 5175 },
    { code: "c", dealer_id: null }, { code: "d", dealer_id: null },
    { code: "e", dealer_id: 718 }, { code: "f", dealer_id: 5175 },
  ];
  expect(onePerSeller(rows, 6).map((r) => r.code)).toEqual(["a", "c", "d", "e"]);
  expect(onePerSeller(rows, 2).map((r) => r.code)).toEqual(["a", "c"]);
});

it("keeps one listing per car on a shortlist", () => {
  const rows = [
    { code: "a", dealer_id: null, model_name: "206", year: 1384 },
    { code: "b", dealer_id: null, model_name: "206", year: 1384 },
    { code: "c", dealer_id: null, model_name: "206", year: 1390 },
  ];
  expect(onePerSeller(rows, 6).map((r) => r.code)).toEqual(["a", "c"]);
});

describe("final pass", () => {
  it("parseAmount reads grouped digits as one number", () => {
    expect(parseAmount("1,500,000,000")).toBe(1500000000);
  });
  it("trimNote hides a trim the title already names", () => {
    expect(trimNote("پژو 206 تیپ 2", "تیپ 2")).toBe("");
  });
});

describe("modelFamilies", () => {
  const row = (id: number, name: string, brand = "پژو") =>
    ({ id, name_fa: name, brand_slug: brand, brand_name: brand, ad_count: 1 });
  it("groups models by brand and first word, dropping singletons", () => {
    const fams = modelFamilies([row(1, "207 TU5"), row(2, "207 اتوماتیک"), row(3, "405 دنده ای")] as never);
    expect(fams).toHaveLength(1);
    expect(fams[0].models.map((m) => m.id)).toEqual([1, 2]);
  });
});

describe("bothDates", () => {
  it("pairs the Jalali date with a Persian age, no English month", () => {
    const out = bothDates("2026-10-26T10:00:00Z", new Date("2026-10-29T12:00:00Z"));
    expect(out).toMatch(/· 3 روز پیش$/);
    expect(out).not.toMatch(/[A-Za-z]/);
  });
});

describe("faDateTime", () => {
  it("drops seconds and uses the Persian comma", () => {
    const out = faDateTime("2026-10-29T13:05:39Z");
    expect(out).toContain("، ");
    expect(out).not.toMatch(/:\d\d:\d\d/);
  });
});

it("flags a price far under the range's cheap end", () => {
  expect(tooLow(1_150_000_000, 2_900_000_000)).toBe(true);
  expect(tooLow(2_500_000_000, 2_900_000_000)).toBe(false);
  expect(tooLow(null, 2_900_000_000)).toBe(false);
});

it("writes public numbers in Persian, leaving a Latin trim alone", () => {
  expect(faMoney(2_640_000_000)).toBe("۲٫۶۴ میلیارد");
  expect(faMoney(850_000_000)).toBe("۸۵۰ میلیون");
  expect(faAmount(3_000_000_000)).toBe("۳");
  expect(faRange(1_470_000_000, 1_630_000_000)).toBe("۱٫۴۷ تا ۱٫۶۳ میلیارد");
  expect(faRange(850_000_000, 1_720_000_000)).toBe("۸۵۰ میلیون تا ۱٫۷۲ میلیارد");
  expect(faCount(54_000)).toBe("۵۴٬۰۰۰");
  expect(faPct(-12.4)).toBe("۱۲٪");
  expect(faName("2.5 لیتر")).toBe("۲٫۵ لیتر");
  expect(faName("207 TU5")).toBe("۲۰۷ TU5\u200f");
  expect(fullName("پژو", "پژو پارس")).toBe("پژو پارس");
  expect(fullName("پژو", "206")).toBe("پژو ۲۰۶");
});

it("never calls a car a good buy on thin evidence", () => {
  const usual = { p25: 1, p75: 2, confidence: "low" as const };
  expect(dealLabel({ deal_status: "deal", usual })).toBe("rare");
  expect(dealLabel({ deal_status: "deal", usual: null })).toBe("best");
  expect(dealLabel({ deal_status: null })).toBeUndefined();
});

describe("tapeLayout", () => {
  const range: TapeRange = {
    low: 1_000e6, p25: 1_100e6, median: 1_200e6, p75: 1_300e6, high: 1_400e6,
    confidence: "normal", reasons: [],
  };

  it("draws one dot per ad and counts the ones off the ruler", () => {
    const t = tapeLayout([1_000e6, 1_200e6, 1_200e6, 1_400e6, 9_000e6], range, false);
    expect(t.dots).toHaveLength(4);
    expect(t.outside).toBe(1);
    const cheap = Math.min(...t.dots.map((d) => d.x));
    expect(cheap).toBeGreaterThan(0);
    expect([t.from, t.to]).toEqual([range.p25, range.p75]);
  });

  it("shades the whole range when there is too little data", () => {
    const t = tapeLayout([1_200e6], { ...range, confidence: "low" }, true);
    expect(t.rare).toBe(true);
    expect([t.from, t.to]).toEqual([range.low, range.high]);
  });

  it("stretches to reach this car, and says when it is off the ruler", () => {
    const near = tapeLayout([1_200e6], range, false, 800e6);
    expect(near.needle?.off).toBe(false);
    expect(near.needle?.x).toBeGreaterThan(0.5);
    expect(near.shade.x).toBeGreaterThan(near.needle!.x);
    // A down payment typed as a price must not squash the real ads into a corner.
    const down = tapeLayout([1_200e6], range, false, 100e6);
    expect(down.needle).toEqual({ x: 0.5, off: true });
    expect(down.shade.width).toBeGreaterThan(10);
    expect(tapeLayout([1_200e6], range, false, 9_000e6).needle).toEqual({ x: 99.5, off: true });
    expect(tapeLayout([1_200e6], range, false).needle).toBeNull();
  });

  it("survives every ad asking the same price", () => {
    const same = { ...range, low: 1e9, p25: 1e9, median: 1e9, p75: 1e9, high: 1e9 };
    const t = tapeLayout(Array(9).fill(1e9), same, false);
    expect(t.dots).toHaveLength(9);
    expect(t.ticks.length).toBeGreaterThan(1);
    expect(t.dots.every((d) => Number.isFinite(d.x) && Number.isFinite(d.bottom))).toBe(true);
  });
});

it("gives a price the label it has earned", () => {
  expect(priceLabel({ verdict: "below" })).toBe("good");
  expect(priceLabel({ verdict: "inline" })).toBe("fair");
  expect(priceLabel({ verdict: "above" })).toBe("high");
  expect(priceLabel({ verdict: "below", deal: true })).toBe("best");
  expect(priceLabel({ verdict: "unknown" })).toBeUndefined();
  expect(priceLabel({ verdict: "below", deal: true, thin: true })).toBe("rare");
  // A probable down payment is never called a good price.
  expect(priceLabel({ verdict: "below", doubtful: true })).toBeUndefined();
});

it("says which way a gap goes", () => {
  expect(gapWords(81e6, 100e6)).toBe("۱۹٪ زیر قیمت معمول");
  expect(gapWords(107e6, 100e6)).toBe("۷٪ بالای قیمت معمول");
  expect(gapWords(100.2e6, 100e6)).toBe("برابر قیمت معمول");
});

describe("price steps", () => {
  const day = (n: number, price: number | null) =>
    ({ observed_at: new Date(Date.UTC(2026, 9, n)).toISOString(), price });

  it("keeps only real changes and names what happened", () => {
    expect(priceSteps([])).toEqual([]);
    const flat = priceSteps([day(1, 5e8), day(2, 0), day(3, null), day(4, 5e8)]);
    expect(flat).toHaveLength(1);
    expect(stepsHeading(flat)).toBe("قیمتش عوض نشده");
    expect(stepsHeading(priceSteps([day(1, 5e8), day(2, 4e8), day(3, 3e8)]))).toBe("۲ بار ارزان‌تر شده");
    expect(stepsHeading(priceSteps([day(1, 5e8), day(2, 6e8)]))).toBe("۱ بار گران‌تر شده");
    expect(stepsHeading(priceSteps([day(1, 5e8), day(2, 4e8), day(3, 5e8)]))).toBe("۲ بار تغییر قیمت");
  });

  it("always labels the first and last price, and never crowds the rest", () => {
    const steps = priceSteps([1, 2, 3, 4, 5, 6, 7, 8].map((n) => day(n, n * 1e8)));
    const { line, labels } = stepsLayout(steps, Date.UTC(2026, 9, 9));
    expect(labels[0]).toMatchObject({ price: 1e8, x: 0 });
    expect(labels[1]).toMatchObject({ price: 8e8, x: 100 });
    expect(labels.length).toBeLessThan(8);
    expect(line[line.length - 1]).toEqual([100, 0]);
  });

  it("names the bottom of a dip, however late it came", () => {
    const steps = priceSteps([day(1, 14e9), day(20, 12e9), day(22, 14e9)]);
    const { labels } = stepsLayout(steps, Date.UTC(2026, 9, 28));
    expect(labels.map((l) => l.price)).toEqual([14e9, 14e9, 12e9]);
    expect(labels[2].under).toBe(true);
  });

  it("draws a change made this minute without dividing by zero", () => {
    const steps = priceSteps([day(1, 5e8)]);
    expect(stepsLayout(steps, steps[0].at).line.flat().every(Number.isFinite)).toBe(true);
  });
});

describe("phone numbers and codes", () => {
  it("accepts every way people write a mobile number, and nothing else", () => {
    for (const text of ["09121234567", "9121234567", "+98 912 123 4567", "00989121234567",
                        "0912-123-4567", "۰۹۱۲۱۲۳۴۵۶۷", "٠٩١٢١٢٣٤٥٦٧"]) {
      expect(isMobile(text), text).toBe(true);
    }
    for (const text of ["", "0912123456", "02112345678", "+14155550100", "abc"]) {
      expect(isMobile(text), text).toBe(false);
    }
  });

  it("finds the code in a pasted message", () => {
    expect(onlyDigits("کد شما: ۱۲۳۴۵۶")).toBe("123456");
  });

  it("shows a number in Persian digits, held left to right", () => {
    expect(showPhone("+989121234567")).toBe("\u2066۰۹۱۲ ۱۲۳ ۴۵۶۷\u2069");
  });

  it("shows the server's sentence for a refusal, and never an English one", () => {
    expect(phoneErrorText(new ApiError(400, "کد درست نیست.", { reason: "code_wrong" })))
      .toBe("کد درست نیست.");
    expect(phoneErrorText(new ApiError(429, "Request was throttled."))).toMatch(/^از این اتصال/);
    expect(phoneErrorText(new ApiError(404, "Phone sign-in is not switched on."))).toMatch(/^ورود/);
  });
});
