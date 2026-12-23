"""Persist one ad: dimensions, snapshot upsert, version, observation, price.

Idempotent — re-ingesting the same data leaves Ad / AdVersion /
PriceObservation counts unchanged. (A new FetchRun each run adds AdObservation
provenance rows, which is the point of them.)
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DataError, IntegrityError, models, transaction
from django.utils.text import slugify

from apps.common.parsing import (
    SEMANTIC_HASH_VERSION,
    fingerprint,
    front_photo,
    image_urls,
    listing_fingerprint,
    normalize_model_year,
    parse_int,
    parse_mileage,
    payload_hashes,
    pure_ad,
)
from apps.common.verify import verify_extracted
from apps.core import taxonomy
from apps.core.models import (
    Ad,
    AdObservation,
    AdVersion,
    AdVersionPhoto,
    Brand,
    City,
    Dealer,
    FetchRun,
    IngestReject,
    Model,
    PriceDropEvent,
    PriceObservation,
    Variant,
)
from apps.core.normalization import ad_search_document
from apps.core.quality import price_basis_unclear

# ---------------------------------------------------------------------------
# Dimension resolution
# ---------------------------------------------------------------------------
#
# A process-local cache so a bulk import of ~44k ads does O(unique values)
# lookups instead of O(ads). `reset_cache` at the start and end of every run.

# Location strings look like "تهران - منطقه ۱" or "تهران / فاطمی"; the first
# segment is the city, the rest is kept as the district.
_LOCATION_SEP = re.compile(r"\s*[-–،,/]\s*")

_DIM_CACHE: dict = {}


def reset_cache() -> None:
    _DIM_CACHE.clear()


def _brand(name: str | None, name_en: str | None = None) -> tuple[Any, bool]:
    """Resolve a brand — the badge Bama sends. Second element: minted by this call."""
    if not name:
        return None, False
    name = name.strip()
    key = ("brand", name)
    if key in _DIM_CACHE:
        return _DIM_CACHE[key], False  # whoever minted it reported that then
    brand = Brand.objects.filter(name_fa=name).first()
    minted = False
    if brand is None:
        slug = slugify(name, allow_unicode=True) or name
        minted = True
        fields = {"name_en": (name_en or "").strip() or None,
                  "is_confirmed": name in taxonomy.reviewed_brands()}
        try:
            brand = Brand.objects.create(name_fa=name, slug=slug, **fields)
        except IntegrityError:
            # Slug collided with a different brand name; keep the name unique.
            existing = Brand.objects.filter(name_fa=name).first()
            if existing is not None:
                brand, minted = existing, False
            else:
                brand = Brand.objects.create(name_fa=name, slug=f"{slug}-{name[:40]}", **fields)
    _DIM_CACHE[key] = brand
    return brand, minted


def _model(brand, name: str | None, reviewed: bool = False) -> tuple[Any, bool]:
    if not brand or not name:
        return None, False
    name = name.strip()
    key = ("model", brand.pk, name)
    if key in _DIM_CACHE:
        return _DIM_CACHE[key], False
    model, minted = Model.objects.get_or_create(
        brand=brand, name_fa=name, defaults={"is_confirmed": reviewed},
    )
    _DIM_CACHE[key] = model
    return model, minted


def _variant(model, name: str | None):
    if not model:
        return None
    name = (name or "default").strip() or "default"
    key = ("variant", model.pk, name)
    if key not in _DIM_CACHE:
        _DIM_CACHE[key] = Variant.objects.get_or_create(model=model, name_fa=name)[0]
    return _DIM_CACHE[key]


def split_location(location: str | None) -> tuple[str, str]:
    """``(city, district)`` from Bama's location string.

    Bama sends ``تهران / فاطمی`` as well as ``تهران - منطقه ۱``. Without ``/``
    in the separator, 1,174 neighbourhoods were stored as cities.
    """
    parts = [p.strip() for p in _LOCATION_SEP.split((location or "").strip()) if p.strip()]
    if not parts:
        return "", ""
    return parts[0], " / ".join(parts[1:])


def _city(location: str | None):
    first, _ = split_location(location)
    if not first:
        return None
    key = ("city", first)
    if key in _DIM_CACHE:
        return _DIM_CACHE[key]
    try:
        city, _ = City.objects.get_or_create(name_fa=first)
    except IntegrityError:
        city = City.objects.filter(name_fa=first).first()  # concurrent mint
        if city is None:
            raise
    _DIM_CACHE[key] = city
    return city


def _dealer(data: dict | None):
    if not data or not data.get("id"):
        return None
    try:
        dealer_id = int(data["id"])
    except (TypeError, ValueError):
        return None
    key = ("dealer", dealer_id)
    if key not in _DIM_CACHE:
        _DIM_CACHE[key] = Dealer.objects.get_or_create(
            id=dealer_id,
            defaults={
                "name": data.get("name") or "",
                "type": data.get("type") or "",
                "package_type": data.get("package_type") or "",
                "score": data.get("score"),
                "ad_count": data.get("ad_count"),
                "address": data.get("address") or "",
                "link": data.get("link") or "",
                "logo": data.get("logo") or "",
            },
        )[0]
    return _DIM_CACHE[key]


def resolve_dimensions(*, brand_name, model_name, trim_name, city_location, dealer=None,
                       brand_en=None, transmission=None) -> dict:
    """Resolve every dimension for one ad.

    The model is the real car — label plus powertrain, see ``apps.core.taxonomy``;
    the variant is Bama's trim. A label the taxonomy does not know is kept and
    marked ``needs_review``; ``minted`` names the levels this ad brought into
    existence, so a Bama title format change surfaces as a spike in one place
    rather than silently growing the catalog.
    """
    canonical_model, reviewed = taxonomy.model_name(brand_name, model_name, trim_name,
                                                    transmission)
    brand, brand_minted = _brand(brand_name, brand_en)
    model, model_minted = _model(brand, canonical_model, reviewed=reviewed)
    variant_name = (trim_name or "").strip()
    return {
        "brand": brand,
        "model": model,
        "variant": _variant(model, variant_name),
        "city": _city(city_location),
        "dealer": _dealer(dealer),
        "minted": [n for n, m in (("brand", brand_minted), ("model", model_minted)) if m],
        "classification_rule": "taxonomy" if reviewed else "unmapped",
        "classification_state": "verified" if reviewed else "needs_review",
    }


# ---------------------------------------------------------------------------
# Per-ad caches
# ---------------------------------------------------------------------------
#
# The most-recent (price fingerprint, price) per ad code, so the change-only
# check is O(1) when an ad is observed many times in one process. The *price* is
# cached alongside the fingerprint because PriceDropEvent needs the previous
# one: caching only the fingerprint left old_price as None and any second
# sighting of an ad inside one run silently lost its price cut.
_PRICE_FP_CACHE: dict[str, tuple[str, int | None]] = {}
_VERSION_CACHE: dict[tuple[str, str], AdVersion] = {}

# A price cut this large between two sightings is a unit switch (rials are 10x
# tomans), not a bargain. A PriceDropEvent is user-visible, and a rial->toman
# switch reads as a 90% cut that would top the deal board.
PRICE_DROP_SANITY_FACTOR = 3.0

# Bama sends modified_date as a bare local timestamp with no offset. Reading it
# as UTC would shift every value by Tehran's offset.
_SOURCE_TZ = ZoneInfo("Asia/Tehran")

def reset_price_cache() -> None:
    _PRICE_FP_CACHE.clear()
    _VERSION_CACHE.clear()


def forget_cached(code: str) -> None:
    """Drop one ad's cached version/price state after a rollback.

    Both caches hold Python objects that outlive the transaction that created
    them. When a write is rolled back, ``_VERSION_CACHE`` still holds an
    AdVersion whose row no longer exists, and the next sighting of that
    (code, semantic_hash) reuses it — inserting an AdObservation pointing at a
    version id Postgres never kept, which takes a whole run down.
    """
    _PRICE_FP_CACHE.pop(code, None)
    for key in [k for k in _VERSION_CACHE if k[0] == code]:
        del _VERSION_CACHE[key]


@dataclass(frozen=True)
class IngestResult:
    """What one ingest actually did."""

    ad: Ad | None
    created: bool = False
    price_changed: bool = False
    version_created: bool = False
    rejected: bool = False
    flags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def cohort(self) -> tuple[int, int | None, int | None] | None:
        """The (model, variant, year) cohort key, or None when unusable."""
        if self.ad is None or self.ad.model_id is None:
            return None
        return (self.ad.model_id, self.ad.variant_id, self.ad.year_jalali)

    @property
    def changed(self) -> bool:
        """Did this observation carry anything new at all?

        The delta stop condition. Price is not the only thing that changes: a
        seller rewriting a description produces a new semantic version, and
        counting only new ads and price moves read that page as stale.
        """
        return self.created or self.price_changed or self.version_created


def parse_source_datetime(raw) -> datetime | None:
    """The source's own timestamp, localised from Tehran, or None."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_SOURCE_TZ)
    return parsed.astimezone(dt_timezone.utc)


def _changed_fields(ad: Ad, values: dict) -> dict:
    """The subset of ``values`` that differs from what ``ad`` holds.

    Compared the way the database would store them: a relation by its id,
    a scalar through the field's ``to_python`` (so ``"1399"`` equals 1399), and
    JSON through the encoder (a tuple equals the list it comes back as). Anything
    that cannot be compared counts as changed, so the worst case is the old
    full write, never a lost one.
    """
    changed = {}
    for name, new in values.items():
        f = Ad._meta.get_field(name)
        try:
            if f.is_relation:
                old = getattr(ad, f.attname)
                new_cmp = new.pk if isinstance(new, models.Model) else new
                same = old == new_cmp
            elif isinstance(f, models.JSONField):
                same = (json.dumps(getattr(ad, name), cls=DjangoJSONEncoder, sort_keys=True)
                        == json.dumps(new, cls=DjangoJSONEncoder, sort_keys=True))
            else:
                same = getattr(ad, name) == f.to_python(new)
        except (TypeError, ValueError, ValidationError):
            same = False
        if not same:
            changed[name] = new
    return changed


def _ad_defaults(extracted: dict, dims: dict, observed_at, publish_at, quality_flags: list) -> dict:
    g = extracted.get
    detail = (g("raw_payload") or {}).get("detail") or {}
    # Normalise the model year once, here, where every ingest path funnels.
    year_jalali, year_gregorian, year_calendar = normalize_model_year(
        detail.get("year", g("year"))
    )
    # parse_mileage, unlike parse_int(positive=True), keeps a genuine 0 for
    # "صفر کیلومتر" instead of collapsing every brand-new car to NULL.
    mileage = parse_mileage(detail.get("mileage"))
    primary, gallery = image_urls(g("raw_payload") or {})
    authenticated = detail.get("authenticated")
    if isinstance(authenticated, str):
        authenticated = authenticated.strip().lower() in {"true", "1", "yes"}
    description = detail.get("description")
    description = description.strip()[:8000] if isinstance(description, str) else ""
    title = g("title") or ""
    price_type = g("price_type") or ""
    prepayment = g("current_prepayment")
    defaults = {
        "brand": dims["brand"],
        "model": dims["model"],
        "variant": dims["variant"],
        "city": dims["city"],
        "dealer": dims["dealer"],
        "title": title,
        "source_family": g("brand") or "",
        "year": g("year"),
        "year_jalali": year_jalali,
        "year_gregorian": year_gregorian,
        "year_calendar": year_calendar,
        # Fall back to the extractor's value only when the payload had no
        # mileage at all, so a missing payload never wipes a known number.
        "mileage": mileage if mileage is not None else g("mileage"),
        "category": g("category") or "",
        "transmission": g("transmission") or "",
        "current_price": g("current_price"),
        "current_payment": g("current_payment"),
        "current_prepayment": prepayment,
        "current_installments": g("current_installments"),
        "price_type": price_type,
        "publish_at": publish_at,
        "publish_phrase": g("publish_phrase") or "",
        "last_seen_at": observed_at,
        "trim": g("trim") or "",
        "location": g("location") or "",
        "district": split_location(g("location") or "")[1],
        "body_type": g("body_type") or "",
        "body_color": g("body_color") or "",
        "body_status": g("body_status") or "",
        "fuel": g("fuel") or "",
        "url": g("url") or "",
        # Derived here as well as in ``Ad.save``, because the re-ingest path
        # writes through ``queryset.update()`` — which never calls ``save`` — and
        # all four of its inputs are in this dict. Without it an ad that turned
        # into an instalment listing on a later crawl kept the flag it was first
        # seen with, which is the exact staleness this column exists to end.
        "price_basis_unclear": price_basis_unclear(
            title=title,
            description=description,
            price_type=price_type,
            prepayment=prepayment,
        ),
        "search_text": ad_search_document(
            title, dims["model"].name_fa, dims["brand"].name_fa, description,
        ),
        "canonical_path": (detail.get("url") or "")[:400],
        "image_count": parse_int(detail.get("image_count")) or (len(gallery) or None),
        "description": description,
        "primary_image_url": primary[:500],
        "image_urls": gallery,
        "description_length": len(description) or None,
        "seller_authenticated": authenticated if isinstance(authenticated, bool) else None,
        "source_modified_at": parse_source_datetime(detail.get("modified_date")),
        # Being observed now means the ad is active: clear any prior removal and
        # the inference that went with it. An ad we can see is not "likely sold".
        "status": Ad.Status.ACTIVE,
        "removed_at": None,
        "likely_reason": "",
        "reason_confidence": "",
        "listing_fingerprint": listing_fingerprint(
            brand=g("brand"), model=g("model"), trim=g("trim"),
            year=detail.get("year", g("year")), mileage=detail.get("mileage"),
            location=g("location"), body_color=g("body_color"),
            description=description,
        ),
        "raw_payload": pure_ad(g("raw_payload") or {}),
        # Recomputed every observation, so a row quarantined by a bad payload
        # clears itself the moment Bama sends a good one.
        "quality_flags": quality_flags,
    }
    if settings.ARCHIVE_ADMISSION_REQUIRED:
        cash = (g("price_type") == "lumpsum" and (g("current_price") or 0) > 0
                and not defaults["price_basis_unclear"])
        defaults["admission_state"] = Ad.Admission.PENDING if cash else Ad.Admission.HISTORY_ONLY
    return defaults


def ingest_ad(extracted: dict, *, run: FetchRun, observed_at: datetime,
              publish_at, dealer: dict | None = None, rank: int | None = None) -> IngestResult:
    """Persist one ad in its own savepoint, quarantining it if the DB rejects it.

    Callers ingest a whole page inside one transaction, so without this an ad
    violating a constraint rolled back every other ad on its page *and* failed
    the run — one bad payload out of ~30 ending a 20-minute sweep. A nested
    ``atomic()`` is a savepoint: rolling back to it discards only this ad's
    writes. The quarantine row is written after the rollback so the evidence
    survives and a wrong rule stays replayable.
    """
    code = (extracted.get("code") or "")[:16]
    try:
        with transaction.atomic():
            return _ingest_ad(extracted, run=run, observed_at=observed_at,
                              publish_at=publish_at, dealer=dealer, rank=rank)
    except (IntegrityError, DataError) as exc:
        # Both are about this ad's values. A lost or failing database raises
        # OperationalError or InterfaceError, which must still fail the run.
        rule = "data_error" if isinstance(exc, DataError) else "integrity_error"
        # The savepoint is gone, so anything cached from inside it is a lie —
        # including catalog rows (brand, model, variant, city, dealer) this ad
        # minted. Rollbacks are rare, so dropping the whole dimension cache is
        # cheaper than tracking which entries the savepoint created.
        forget_cached(code)
        reset_cache()
        IngestReject.objects.create(
            code=code, rule=rule, detail=str(exc)[:1000],
            raw_payload=pure_ad(extracted.get("raw_payload") or {}),
            fetch_run=run, observed_at=observed_at,
        )
        return IngestResult(ad=None, rejected=True, flags=(rule,))


def _ingest_ad(extracted, *, run, observed_at, publish_at, dealer=None, rank=None) -> IngestResult:
    payload = extracted.get("raw_payload") or {}

    rejections = verify_extracted(extracted, payload)
    quality_flags = [r.rule for r in rejections]
    hard = [r for r in rejections if r.hard]

    if hard:
        code = (extracted.get("code") or "")[:16]
        IngestReject.objects.bulk_create([
            IngestReject(code=code, rule=r.rule, detail=r.detail,
                         raw_payload=pure_ad(payload), fetch_run=run,
                         observed_at=observed_at)
            for r in hard
        ])
        # An ad that was clean and has now gone bad must not linger as a stale
        # good-looking row — but deleting it would CASCADE away its versions,
        # observations and prices. Appending the hard rules to quality_flags
        # makes verified() exclude it while keeping the history.
        if code:
            ad = Ad.objects.filter(code=code).first()
            if ad:
                ad.quality_flags = list(set(ad.quality_flags or []) | set(quality_flags))
                ad.save()
        return IngestResult(ad=None, rejected=True, flags=tuple(quality_flags))

    # An ad exists in the catalog only with a cash price (and a photo: the hard
    # ``photo_missing`` rule above). Checked on first sight only; an ad already
    # stored keeps its history when a later crawl turns it into an instalment
    # listing, and price_basis_unclear then hides it from every listing surface.
    if not Ad.objects.filter(code=extracted["code"]).exists():
        detail = payload.get("detail") or {}
        if (extracted.get("price_type") != "lumpsum" or
                not (extracted.get("current_price") or 0) > 0 or
                price_basis_unclear(
                    title=extracted.get("title") or "",
                    description=detail.get("description") or "",
                    price_type=extracted.get("price_type") or "",
                    prepayment=extracted.get("current_prepayment"),
                )):
            IngestReject.objects.create(
                code=extracted["code"], rule="cash_price_required",
                raw_payload=pure_ad(payload), fetch_run=run, observed_at=observed_at,
            )
            return IngestResult(ad=None, rejected=True, flags=("cash_price_required",))

    dims = resolve_dimensions(
        brand_name=extracted.get("brand"), model_name=extracted.get("model"),
        trim_name=extracted.get("trim"), city_location=extracted.get("location"),
        dealer=dealer, brand_en=extracted.get("brand_en"),
        transmission=extracted.get("transmission"),
    )
    # A dimension that did not exist a moment ago is either a genuinely new car
    # or a parse failure inventing catalog rows. Soft: the ad is fine, it is the
    # *catalog* that is now unproven.
    if dims["minted"]:
        quality_flags = [*quality_flags, "unknown_dimension"]

    code = extracted["code"]
    # The stored row *before* this observation. Loaded here because the
    # price-drop check compares against it, and the UPDATE below destroys it.
    ad = Ad.objects.filter(code=code).first()
    defaults = _ad_defaults(extracted, dims, observed_at, publish_at, quality_flags)

    # 1) Upsert the snapshot row.
    if ad is None:
        ad = Ad(code=code, first_seen_at=observed_at, **defaults)
        ad.save()
        created = True
    else:
        # Keep the lifecycle bounds monotonic. `observed_at` is NOT increasing
        # across calls — backfill and gap repair refetch pages out of order — so
        # the unconditional last_seen_at above dragged it *backwards*. 5,009 ads
        # ended up with last_seen_at < first_seen_at, making every time-on-feed
        # duration negative.
        if ad.last_seen_at and ad.last_seen_at > observed_at:
            defaults["last_seen_at"] = ad.last_seen_at
            # A stale sighting is not evidence the ad is live now, so it must
            # not resurrect a REMOVED row using page data older than the removal
            # decision — nor erase the inference recorded alongside it.
            defaults.pop("status", None)
            defaults.pop("removed_at", None)
            defaults.pop("likely_reason", None)
            defaults.pop("reason_confidence", None)
            defaults.pop("admission_state", None)
        if ad.first_seen_at and observed_at < ad.first_seen_at:
            defaults["first_seen_at"] = observed_at
        # Only the columns that differ. Writing all ~50 every sighting re-sent
        # `raw_payload` and `description` too, so every unchanged re-sighting
        # rewrote their TOAST data (2.98M full-row updates in 62 days, 13 ms
        # each). Usually only `last_seen_at` is left.
        changed = _changed_fields(ad, defaults)
        if changed:
            Ad.objects.filter(code=code).update(**changed)
        # update() never touches the in-memory instance. Later steps (version
        # FK, price-drop comparison) still use `ad`; without this they see
        # the pre-observation row.
        for k, v in changed.items():
            setattr(ad, k, v)
        created = False

    # 2) Immutable version, deduped by semantic hash.
    raw_hash, semantic_hash = payload_hashes(payload)
    version_key = (code, semantic_hash)
    version = _VERSION_CACHE.get(version_key)
    version_created = False
    if version is None:
        version, version_created = AdVersion.objects.get_or_create(
            ad=ad, semantic_hash=semantic_hash,
            defaults={
                "raw_hash": raw_hash,
                "semantic_hash_version": SEMANTIC_HASH_VERSION,
                "payload": pure_ad(payload),
                "origin": run.source if run else AdVersion.Origin.BULK_IMPORT,
                "first_observed_at": observed_at,
                "classified_model": dims["model"],
                "classified_variant": dims["variant"],
                "classification_state": dims["classification_state"],
                "classification_rule": dims["classification_rule"],
            },
        )
        _VERSION_CACHE[version_key] = version

    if version.classification_state != "verified" and dims["classification_state"] == "verified":
        AdVersion.objects.filter(pk=version.pk).update(
            classified_model=dims["model"], classified_variant=dims["variant"],
            classification_state="verified", classification_rule=dims["classification_rule"],
        )
        version.classification_state = "verified"
    # Only when it actually moves: re-pointing at the same version on every
    # fresh sighting was 5.2M no-op updates in 62 days.
    if ((not ad.current_version_id or ad.last_seen_at == observed_at)
            and ad.current_version_id != version.pk):
        Ad.objects.filter(pk=ad.pk).update(current_version=version)
        ad.current_version = version
    # Storage policy (docs/STORAGE-POLICY.md): only the front photo is kept on
    # the VPS; the rest of the gallery stays a CDN link in `image_urls`.
    front = front_photo(*image_urls(payload))
    if front:
        AdVersionPhoto.objects.bulk_create(
            [AdVersionPhoto(version=version, position=0, source_url=front)],
            ignore_conflicts=True,
        )
    if settings.ARCHIVE_ADMISSION_REQUIRED:
        from apps.core.admission import sync_admission
        sync_admission(ad)

    # 4) Change-only price: append only when the fingerprint differs from the
    # ad's immediately-preceding observation.
    price_fp = fingerprint(payload.get("price") or {})
    cached = _PRICE_FP_CACHE.get(code)
    if cached is not None:
        last_fp, old_price = cached
    else:
        latest = PriceObservation.objects.filter(ad=ad).order_by("-observed_at", "-id").first()
        last_fp = latest.fingerprint if latest else None
        old_price = latest.price if latest else None

    price_changed = last_fp != price_fp
    new_price = extracted.get("current_price")
    if price_changed:
        PriceObservation.objects.create(
            ad=ad, fetch_run=run, observed_at=observed_at, price=new_price,
            payment=extracted.get("current_payment"),
            prepayment=extracted.get("current_prepayment"),
            installments=extracted.get("current_installments"),
            price_type=extracted.get("price_type") or "", fingerprint=price_fp,
        )
        _PRICE_FP_CACHE[code] = (price_fp, new_price)
        # Idempotent: only fires when a new PriceObservation is written, and
        # re-importing unchanged data writes none.
        if (old_price and new_price is not None and new_price < old_price
                and new_price >= old_price / PRICE_DROP_SANITY_FACTOR):
            PriceDropEvent.objects.create(
                ad=ad, old_price=old_price, new_price=new_price,
                drop_amount=old_price - new_price,
                drop_pct=round((old_price - new_price) / old_price * 100, 2),
                observed_at=observed_at,
            )

    # 5) Change-only sighting (docs/STORAGE-POLICY.md): an AdObservation is written
    # only when the ad is new, its content changed, or its price changed. An
    # unchanged re-sighting only moves `Ad.last_seen_at`. One per (run, ad); history
    # replay knows the pair is unique, so it can skip get_or_create's SELECT.
    if created or version_created or price_changed:
        observation_fields = {
            "version": version, "observed_at": observed_at, "raw_hash": raw_hash,
            "rank": rank, "publish_phrase": extracted.get("publish_phrase") or "",
        }
        if run and run.source == FetchRun.Source.HISTORY_REPLAY:
            AdObservation.objects.create(fetch_run=run, ad=ad, **observation_fields)
        else:
            AdObservation.objects.get_or_create(fetch_run=run, ad=ad,
                                                defaults=observation_fields)

    return IngestResult(ad=ad, created=created, price_changed=price_changed,
                        version_created=version_created, flags=tuple(quality_flags))
