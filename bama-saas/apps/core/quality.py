"""Which rows are trustworthy, and which prices are not one car's cash price.

Two independent gates, deliberately not merged:

* ``verified`` / ``without_*_outliers`` — queryset filters over the flags
  ingestion and the cohort pass wrote. Every analytical read funnels through
  them so no consumer can forget the filter.
* ``price_basis_unclear`` / ``exclude_unclear_price`` — a text+field verdict on
  whether ``current_price`` is the car at all. See below; this was the whole
  product's largest error.
"""

from __future__ import annotations

import re

from django.db.models import Q

from apps.common.rules import HARD_RULE_IDS  # noqa: F401 - public compatibility export

# ---------------------------------------------------------------------------
# Row-level trust
# ---------------------------------------------------------------------------

# Cohort-pass verdicts, kept apart from quality_flags: quality_flags is
# recomputed from the payload on every observation, so an out-of-band verdict
# written there would be erased within one fetch tick.
FLAG_OUTLIER_HIGH = "price_outlier_high"
FLAG_OUTLIER_LOW = "price_outlier_low"
# Suspected wrong prices, judged against peers. Kept out of every baseline and
# range, never hidden from the listings themselves.
FLAG_SUSPECT_INSTALLMENT = "suspect_installment_price"
FLAG_SUSPECT_MISFILED = "suspect_misfiled"
# Not a car's price at all: a placeholder (111,111,111), a deposit or a dropped
# zero, judged by `pricing.flag_suspects`. The one suspect the listings hide.
FLAG_PRICE_IMPLAUSIBLE = "price_implausible"
SUSPECT_FLAGS = (FLAG_SUSPECT_INSTALLMENT, FLAG_SUSPECT_MISFILED, FLAG_PRICE_IMPLAUSIBLE)
COHORT_FLAGS = frozenset({FLAG_OUTLIER_HIGH, FLAG_OUTLIER_LOW, *SUSPECT_FLAGS})


def verified(qs):
    """Ads that failed no *hard* verification rule, and that a human has not
    excluded.

    Soft flags stay in the data and only serve monitoring, so one unparseable
    publish phrase never removes an otherwise perfect price from the statistics.

    Reads the ``is_verified`` generated column, not the flags themselves. This
    used to be five NOT-containment predicates over ``quality_flags``, which no
    index can serve — GIN accelerates a positive ``@>`` and this asks the
    opposite — so every analytical read sequential-scanned the table. Postgres
    computes the column, which means none of the three write paths can forget to
    maintain it.

    ``excluded_from_analytics`` is the manual override, set only from the review
    queue. It belongs here rather than at each call site for the same reason
    everything else in this module does: this function is the single definition
    of "an ad the numbers may be built from", and a rule enforced in four places
    is a rule enforced in three.
    """
    return qs.filter(is_verified=True)


def without_cohort_outliers(qs):
    """Drop both cohort outlier sides and the suspect prices. Only for computing
    a *baseline* or a range.

    An outlier must not help define the number that judges it, but it is still a
    real listing — anything shown to a user should keep it and surface the flag.
    """
    qs = qs.filter(has_high_outlier=False, has_low_outlier=False)
    for flag in SUSPECT_FLAGS:
        qs = qs.exclude(cohort_flags__contains=[flag])
    return qs


def without_high_outliers(qs):
    """The browse-list filter: drop prices far *above* peers, and prices too low
    to be a car.

    An absurd asking price is noise (a 206 was listed at 5.8 trillion toman). A
    cheap one is usually the underpriced car this product exists to find, so
    only the implausible kind goes: before it did, cheapest-first opened on a
    2026 Camry at 11,111,111 toman in every brand a buyer tried.
    """
    return qs.filter(has_high_outlier=False).exclude(
        cohort_flags__contains=[FLAG_PRICE_IMPLAUSIBLE])


def verified_by_ad(qs, field: str = "ad"):
    """Same gate for a queryset that *references* Ad (prices, scores, episodes)."""
    return qs.filter(**{f"{field}__is_verified": True})


# ---------------------------------------------------------------------------
# What kind of number is in the price field
# ---------------------------------------------------------------------------
#
# The deal board assumes `current_price` is what one car costs. On Bama it often
# is not: an audit of the top 200 rows found 148 of them (74%) were installment
# (اقساطی) listings whose advertised price is the پیش‌پرداخت. Contamination
# tracked the discount almost perfectly — 3% of rows at 0-5% off, 76% at 45-50%,
# 100% above 50% — so ranking by discount selected *precisely* the artifacts.
#
# This cannot key off `price_type`: Bama's own field says "lumpsum" for most of
# them (dealers type the down payment into the cash box and the terms in free
# text), and the artifact arrives under several vocabularies.

# Written to run unchanged in both Python's `re` and Postgres' POSIX engine, so
# the queryset filter and the per-row badge can never disagree about one ad.
# `.?` absorbs the optional space or ZWNJ ("پیش فروش" / "پیش‌فروش").
#
# Only words that say the *listed price* is not a car's cash price: an allocation
# (حواله), a pre-sale or registration (پیش فروش, ثبت نام, a delivery lead time),
# a deposit (پیش پرداخت) or staged payment (مرحله ای). Financing vocabulary
# (اقساط, قسط, لیزینگ) is deliberately absent: measured 2026-09-29 on a labelled
# sample it had 0.44 precision, because the most common dealer boilerplate is
# "معاوضه و اقساط نداریم فقط فروش نقدی" — cash only — and used-car sellers
# offer optional financing on a full cash price. Dropping it cleared 1,133
# active cash ads at unchanged recall. Too-cheap deposits without any of these
# words are caught by the cohort floor in ``purge_ineligible``, not here.
FINANCE = (
    r"حواله|پیش.?پرداخت|پیش.?فروش|ثبت.?نام|مرحله.?ای"
    r"|تحویل.{0,3}[0-9۰-۹]+.{0,3}(روزه|ماهه|روز.?کاری)"
)

# Reasons a car is honestly cheap, read off the seller's prose. Badge material,
# NEVER a filter: a تصادفی car is really for sale at really that price, so the
# honest answer is to label the row, not to hide it. Free-zone plates belong
# here for the same reason — a real cash price for a car that simply cannot be
# driven on the mainland without a permit.
#
# This regex is the *weak* signal and always was: measured on production it
# fires on 2,133 of the 7,907 active ads whose structured `body_status` already
# declares damage, because sellers fill in Bama's own field instead of repeating
# themselves in the description. `condition_band` below is the strong one.
CONDITION = (
    r"تصادفی|دوررنگ|دور.?رنگ|صافکاری|اوراقی|مونتاژ|بدون.?سند|در.?رهن"
    r"|منطقه.?آزاد|مناطق.?آزاد|پلاک.?منطقه|پلاک.?اروند"
)

_FINANCE_RE = re.compile(FINANCE)

# Instalment wording that FINANCE deliberately leaves out, because "نقد و اقساط"
# and "اقساط نداریم" are mostly boilerplate on cash prices. Only a suspect when
# the price is also far below its peers (`pricing.flag_suspects`).
INSTALLMENT_WORDS_RE = re.compile(r"اقساط|قسط|لیزینگ|وام")

# Words that explain a low price. Each was kept only if, across all 28,169 live
# ads on 2026-10-12, ads using it were priced clearly under their strict peer
# group (median gap; share more than 10% under, against a 13% baseline):
#   free-zone plates / customs  -34 to -41%, 80-90% under
#   "خرج داره" (needs money)   -14%, 57% under
#   "نیاز به تعمیر"            -5%,  43% under
#   engine burnt                -22% (n=2)
# Measured and dropped as no signal, mostly denials or routine paperwork:
# وکالت +5%, تملیکی and مزایده (+10 to +47%, "مزایده‌ای نیست"), "تعمیر اساسی
# شده" 0%, bare تصادف / ایراد / تعمیر / صافکاری / "به شرط" / تعویض پلاک / پلاک
# ملی (all within 2% of their peers). حواله, پیش‌فروش and the like are absent
# here because FINANCE already removes those ads.
# Added 2026-10-22: "نیمه فول" (a lower trim than the variant's peers) sat
# 11.6% under its peers against -0.9% overall, 55% more than 10% under against
# 16% (n=11). "بدون سقف"/"بدون آپشن"/"ساده" measured as noise and stay out.
RED_FLAGS = (r"منطقه.?آزاد|مناطق.?آزاد|پلاک.?(منطقه|موقت)|گمرک|اسقاط|اوراق"
             r"|خرج.?(داره|دارد)|نیمه.?فول")
_RED_FLAGS_RE = re.compile(RED_FLAGS)
# Damage stated as a fact, after denials are removed. "روغن موتور/گیربکس
# تعویض" is an oil change, not a new engine.
_DAMAGE = (
    r"((?<!روغن )(?<!روغن)(?<!دسته )موتور.?(باز|خراب|تعویض|سوخته)"
    r"|(?<!روغن )(?<!روغن)(?<!خنک کن )(?<!سرد کن )(?<!فیلتر )گیربکس.?(خراب|تعویض)"
    r"|نیاز.?به.?تعمیر|تصادفی|شاسی.?(تعویض|خورده|جوش)"
    # Chassis damage in free word order ("شاسی جلو سمت راننده ضربه"). Stops at a
    # denial so "شاسی ها پلمپ بدون ضربه" passes. 2026-11-02: about 10 of the 34
    # current deals naming شاسی admitted damage, one of them ranked first.
    r"|شاسی(?:(?!سالم|پلمپ|پلمب|بدون|بی )[^.،\n]){0,20}(خوردگی|ضربه|فشار|ترمیم|صافکاری))"
)
_DAMAGE_RE = re.compile(_DAMAGE)
_NEGATED_DAMAGE_RE = re.compile(
    r"(بدون|بی|عدم|هیچ|فاقد|غیر|نه)[\s\u200c]*(گونه[\s\u200c]*)?"
    + r"(\S+[\s\u200c]*و[\s\u200c]*)?" + _DAMAGE
    + r"|" + _DAMAGE + r"[\s\u200c]*(ندارد|نداره|نداشته|نشده|نخورده|نیست|نمی.?باشد)"
)
# Paintwork named in prose on an ad whose structured field says "no paint".
# Not bare "رنگ": that is also the word for colour ("رنگ سفید").
_PROSE_DAMAGE_RE = re.compile(
    r"(?<!بدون )(?<!بی )(رنگ.?شده|رنگ.?(دارد|داره)|دور.?رنگ|تک.?لکه|\d.?لکه)"
)
# Bama text mixes Arabic and Persian letters ("تعويض" vs "تعویض").
_ARABIC_TO_PERSIAN = str.maketrans("يكىة", "یکیه")


def red_flags(*, title: str = "", description: str = "", body_status: str = "") -> bool:
    """True when the ad's own words explain a low price."""
    text = f"{title or ''}\n{description or ''}".translate(_ARABIC_TO_PERSIAN)
    if _RED_FLAGS_RE.search(text) or _DAMAGE_RE.search(_NEGATED_DAMAGE_RE.sub(" ", text)):
        return True
    prose = (description or "").translate(_ARABIC_TO_PERSIAN)
    return condition_band(body_status) == CLEAN and bool(_PROSE_DAMAGE_RE.search(prose))


_CONDITION_RE = re.compile(CONDITION)


# ---------------------------------------------------------------------------
# Body condition — the strongest price signal in the corpus
# ---------------------------------------------------------------------------
#
# `Ad.body_status` carries Bama's own paint/repair verdict on 100% of ads, in 19
# values that form a clean severity ladder. Measured against cohort medians on
# production, the market prices that ladder monotonically: a fully-repainted car
# trades ~16.5% under its cohort, دور رنگ ~9%, a single spot ~1.4%. Scoring that
# was blind to it reported those as bargains — 69% of the served board was a
# damage-declared car against 26% of the catalogue.
#
# Four bands, not 19: the raw values split cohorts far too thin to clear
# MIN_PEERS. Derived from keywords rather than an exact list of the 19 known
# strings so a value Bama adds later ("سه لکه رنگ") lands in the right band
# instead of silently falling through to "unknown".
#
# Order matters and is load-bearing:
#   * structural first — "کاپوت تعویض" must not be read as paint;
#   * cosmetic before clean — "صافکاری بدون رنگ" contains "بدون رنگ";
#   * clean before painted — "بدون رنگ" contains "رنگ".
CLEAN, COSMETIC, PAINTED, STRUCTURAL = "clean", "cosmetic", "painted", "structural"

# Severity order, for anything that needs to compare two bands.
CONDITION_BANDS = (CLEAN, COSMETIC, PAINTED, STRUCTURAL)

_BAND_RULES = (
    # تعویض (panel replaced), تصادفی (accident), سوخته, اوراقی, اتاق (chassis swap)
    (STRUCTURAL, re.compile(r"تعویض|تصادفی|سوخته|اوراقی|اتاق")),
    # Multi-spot and full panel paint: چند لکه, دو لکه, دور رنگ, کامل رنگ, درب/گلگیر/کاپوت رنگ
    (
        PAINTED,
        re.compile(
            r"چند.?لکه|دو.?لکه|سه.?لکه|چهار.?لکه|دور.?رنگ|کامل.?رنگ|تمام.?رنگ"
            r"|درب.?رنگ|گلگیر.?رنگ|کاپوت.?رنگ|سقف.?رنگ"
        ),
    ),
    # Minor cosmetic blemishes: یک لکه رنگ, صافکاری, خط و خش, لیسه, قلم گیری
    (COSMETIC, re.compile(r"یک.?لکه|لکه|صافکاری|خط.?و.?خش|لیسه|قلم.?گیری")),
    # Clean: بدون رنگ
    (CLEAN, re.compile(r"بدون.?رنگ")),
    # Catch-all paint
    (PAINTED, re.compile(r"رنگ")),
)


def condition_band(body_status: str | None) -> str | None:
    """Bama's `body_status` collapsed to one of four severity bands.

    ``None`` for an empty or unrecognised value — which must mean "no
    adjustment", never "clean". Guessing clean on an unknown string would
    reintroduce exactly the bug this exists to fix.
    """
    text = (body_status or "").strip()
    if not text:
        return None
    for band, pattern in _BAND_RULES:
        if pattern.search(text):
            return band
    return None


# Peer groups split new cars from used ones as well as by condition. Measured
# 2026-10-12: where both exist in one trim/year/condition group, 0 km cars ask
# a median 5.7% more (-10% to +37%), and mixing them made 0 km cars 54% of the
# deal board from 20% of the catalogue.
NEW = "new"
PEER_BANDS = (NEW, *CONDITION_BANDS)


def peer_band(body_status: str | None, mileage: int | None) -> str | None:
    """The condition part of a peer key: ``new`` at 0 km, else the body band."""
    return NEW if mileage == 0 else condition_band(body_status)


# ---------------------------------------------------------------------------
# Number plate — the one thing that makes two identical cars different goods
# ---------------------------------------------------------------------------
#
# A free-zone plate cannot be driven on the mainland and a taxi has a taxi's
# plate and life. Bama has no field for either, so both sat in the same peer
# group as ordinary cars. Measured 2026-12-23 on live ads: free-zone cars ask a
# median 41% less than the national cars of the same trim, year and condition,
# taxis 23% less, and in 2.5 L 1405 Outlanders the free-zone ones outnumbered
# the others and set the price. Read from the seller's words, never stored.
PLATE_FREE_ZONE, PLATE_TAXI = "free_zone", "taxi"

_ZONES = "اروند|انزلی|کیش|قشم|چابهار|ارس|ماکو"
_FREE_ZONE_RE = re.compile(
    r"(منطقه|مناطق).?ی?.?ازاد|(پلاک|دا[ئی]م|موقت|شماره).{0,8}منطقه"
    r"|منطقه.?(دا[ئی]م|شده|انزلی|ارس|ماکو|کیش|اروند|مازندران)"
    rf"|(?<!قاب )پلاک.?(دا[ئی]م.?|موقت.?)?({_ZONES})(?!ت|ال)|گذر.?موقت|اروندی"
)
# "Will swap for / wants to buy a free-zone car" describes another car.
_OTHER_CAR_BEFORE_RE = re.compile(r"(معاوضه|تعویض با|خرید|بخرم|واسه|مابه|می.?خوام)[^.]{0,45}$")
_OTHER_CAR_AFTER_RE = re.compile(r"^[^.]{0,25}(می.?خوا|بخرم|بگیرم|معاوضه)")
_TAXI_RE = re.compile("تاکسی")
# "Taxi driver", "taxi loan terms", "swap for a taxi".
_NOT_TAXI_BEFORE_RE = re.compile(
    r"(راننده|درب|به|شرایط|اسنپ و|اسنپ|معاوضه[^.]{0,30}|خرید[^.]{0,20}) ?$")
_NOT_TAXI_AFTER_RE = re.compile(r"^.?(نیست|نبوده|نشده|نمی)")
# Cheap test first: this runs on every live ad several times per rescore.
_MAYBE_PLATE_RE = re.compile("منطق|مناطق|پلا[کك]|تا[کك]س|اروند|گذر")
_PLATE_LETTERS = str.maketrans("يكىةآ", "یکیها")


def plate_class(description: str | None) -> str:
    """``free_zone``, ``taxi`` or ``""`` for an ordinary plate, from the ad's text."""
    if not description or not _MAYBE_PLATE_RE.search(description):
        return ""
    # A run of dots is a pause inside one sentence, not its end.
    text = re.sub(r"\.{2,}|[\u200c\s]+", " ", description.translate(_PLATE_LETTERS))
    for m in _FREE_ZONE_RE.finditer(text):
        if not (_OTHER_CAR_BEFORE_RE.search(text[max(0, m.start() - 60):m.start()])
                or _OTHER_CAR_AFTER_RE.search(text[m.end():m.end() + 40])):
            return PLATE_FREE_ZONE
    for m in _TAXI_RE.finditer(text):
        if not (_NOT_TAXI_BEFORE_RE.search(text[max(0, m.start() - 45):m.start()])
                or _NOT_TAXI_AFTER_RE.search(text[m.end():])):
            return PLATE_TAXI
    return ""


def condition_band_q(band: str, *, prefix: str = "") -> Q:
    """``condition_band`` as a queryset predicate, derived from the same rules.

    ``_BAND_RULES`` is ordered and first-match-wins, and that ordering is
    load-bearing — "صافکاری بدون رنگ" contains "بدون رنگ", "بدون رنگ" contains
    "رنگ", and PAINTED appears twice because the last rule is a catch-all that
    must only fire once the specific ones have not. Reproducing that as a
    hand-written include/exclude pair per band is how the two definitions drift,
    so this builds the predicate *from the rules themselves*: for each position
    the band occupies, match that rule and exclude every rule before it.

    ``apps/core/filters.py`` used to carry its own copy of these regexes. It now
    calls this, so a rule added to ``_BAND_RULES`` reaches the filter, the
    distribution and the scorer at once.
    """
    field = f"{prefix}body_status"
    combined = Q()
    matched = False
    for i, (rule_band, pattern) in enumerate(_BAND_RULES):
        if rule_band != band:
            continue
        matched = True
        clause = Q(**{f"{field}__regex": pattern.pattern})
        for _, earlier in _BAND_RULES[:i]:
            clause &= ~Q(**{f"{field}__regex": earlier.pattern})
        combined |= clause
    if not matched:
        # An unknown band must select nothing, never everything: an empty Q()
        # passed to filter() is a no-op and would return the whole scope under a
        # label saying it had been narrowed.
        return Q(pk__in=[])
    return combined


def price_basis_unclear(
    *,
    title: str = "",
    description: str = "",
    price_type: str = "",
    prepayment: int | None = None,
) -> bool:
    """True when ``current_price`` is a deposit/instalment rather than the car.

    Keyword-only: four strings-or-numbers about the same ad, where a positional
    slip would silently pass the description as a title.
    """
    if price_type == "installment" or (prepayment or 0) > 0:
        return True
    return bool(_FINANCE_RE.search(f"{title or ''}\n{description or ''}"))


def condition_discounted(*, title: str = "", description: str = "",
                         body_status: str = "") -> bool:
    """True when the listing itself explains why it is under its cohort.

    Reads Bama's structured ``body_status`` first (populated on every ad);
    the description regex is the fallback for free-zone plates and prose
    that never made it into the column.
    """
    band = condition_band(body_status)
    if band in (COSMETIC, PAINTED, STRUCTURAL):
        return True
    return bool(_CONDITION_RE.search(f"{title or ''}\n{description or ''}"))


def exclude_unclear_price(qs, prefix: str = ""):
    """Drop ads whose price is not one car's cash price.

    ``prefix`` is the relation path to the Ad ("" for Ad itself, "ad__" for the
    notifier's DealScoreCache). One function, so the predicate cannot drift
    between the board and the alerts that quote it.

    Reads the indexed column ``Ad.price_basis_unclear`` rather than re-running
    ``FINANCE`` over every description. That regex has no index and scanned all
    ~27k active priced ads per call — tolerable once per deal-board rebuild, and
    the reason the browse endpoints never applied this filter at all, which is
    how «حواله» rows ended up at the top of "cheapest first" while the analytics
    on the next screen counted a different population. ``Ad.save`` derives the
    column from ``price_basis_unclear``, so the verdict is still defined in
    exactly one place.
    """
    return qs.exclude(**{f"{prefix}price_basis_unclear": True})


# The band table and the finance/condition vocabularies used to be asserted
# again in an `if __name__ == "__main__"` block here. Nothing ran it, so it
# drifted until it contradicted the ladder above: it called the three multi-spot
# values COSMETIC where `_BAND_RULES` calls them PAINTED. Those checks now live
# in `tests/test_pricing.py`, where CI executes them — `BODY_STATUS_BANDS` is
# the 19 production values with their row counts and expected bands.
