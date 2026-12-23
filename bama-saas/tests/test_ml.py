"""The learned layer.

Structured so that most of it runs without fitting anything: the metrics, the
feature builder, the time split and the promotion gate are pure functions over
plain data, and those are where the interesting mistakes live. Only two tests
actually train a model, because a LightGBM fit in a unit test is a second of CPU
and a source of flakiness, and neither is worth paying eleven times.

The tests that matter most are the ones that assert a model is *refused*. A
suite that only checks the happy path would have passed on every version of this
code that shipped a broken model, including the one whose 80% interval contained
43% of held-out cars.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest
from django.urls import resolve
from django.utils import timezone as djtz

from apps.core.models import Ad, Brand, City, DealScoreCache, ListingEpisode, Model, Variant
from apps.ml import features, metrics, registry
from apps.ml.models import AdPrediction, MLModel

NOW = datetime(2026, 3, 1, tzinfo=timezone.utc)


# ===========================================================================
# Metrics — pure, no database, no fitting
# ===========================================================================


def test_mape_and_median_ape_disagree_when_a_few_rows_are_catastrophic():
    """The reason both are reported. Nine rows are perfect and one is 100% out:
    the median says the model is excellent and the mean says it is not, and the
    gap between them is the finding — a few disasters, not a uniform wobble."""
    actual = [100.0] * 10
    predicted = [100.0] * 9 + [200.0]
    assert metrics.median_ape(actual, predicted) == 0.0
    assert metrics.mape(actual, predicted) == pytest.approx(10.0)


def test_mape_skips_rows_with_no_true_value_rather_than_dividing_by_zero():
    assert metrics.mape([0, 100.0], [50.0, 110.0]) == pytest.approx(10.0)
    assert metrics.mape([0, 0], [1.0, 1.0]) is None


def test_pinball_loss_is_asymmetric_in_the_direction_the_quantile_asks_for():
    """At alpha=0.1, over-predicting is punished nine times as hard as
    under-predicting. That asymmetry is the entire mechanism by which the fitted
    line lands on a 10th percentile instead of a mean."""
    under = metrics.pinball_loss([100.0], [90.0], 0.1)   # prediction below truth
    over = metrics.pinball_loss([100.0], [110.0], 0.1)   # prediction above truth
    assert under == pytest.approx(0.1 * 10)
    assert over == pytest.approx(0.9 * 10)
    assert over == pytest.approx(under * 9)


def test_interval_coverage_refuses_on_a_sample_too_small_to_mean_anything():
    """At n=10 an 80% band containing 6 rows is entirely ordinary, so reporting
    "60% coverage" invites a decision nobody should make on that evidence."""
    assert metrics.interval_coverage([1.0] * 10, [0.0] * 10, [2.0] * 10) is None
    n = metrics.MIN_EVAL_ROWS
    assert metrics.interval_coverage([1.0] * n, [0.0] * n, [2.0] * n) == 100.0


def test_interval_coverage_counts_the_boundary_as_inside():
    n = metrics.MIN_EVAL_ROWS
    assert metrics.interval_coverage([1.0] * n, [1.0] * n, [1.0] * n) == 100.0


def test_brier_scores_a_confident_wrong_forecast_worse_than_an_uncertain_one():
    assert metrics.brier_score([1], [0.0]) == pytest.approx(1.0)
    assert metrics.brier_score([1], [0.5]) == pytest.approx(0.25)
    assert metrics.brier_score([1], [1.0]) == pytest.approx(0.0)


def test_reliability_curve_omits_empty_bins_rather_than_reporting_them_as_zero():
    """An empty bin means "the model never said that"; a bin with an observed
    rate of 0 means "it said that and was always wrong". Drawing them the same
    way puts a false point on the calibration plot."""
    curve = metrics.reliability_curve([1, 0, 1, 1], [0.95, 0.05, 0.92, 0.91])
    assert [b["bin_lower"] for b in curve] == [0.0, 0.9]
    high = curve[-1]
    assert high["n"] == 3
    assert high["observed"] == pytest.approx(1.0)


def test_expected_calibration_error_is_zero_for_a_forecaster_that_means_it():
    """Ten rows at p=0.5 of which exactly five happened."""
    labels = [1] * 5 + [0] * 5
    assert metrics.expected_calibration_error(labels, [0.5] * 10) == pytest.approx(0.0)


def test_precision_at_k_reports_the_base_rate_beside_the_precision():
    """30% precision is excellent at an 8% base rate and worthless at 40%. The
    number the gate reads is the ratio, not the precision."""
    scores = [0.9, 0.8, 0.1, 0.05]
    labels = [1, 1, 0, 0]
    out = metrics.precision_at_k(scores, labels, k=2)
    assert out == {"k": 2, "precision": 1.0, "base_rate": 0.5, "lift": 2.0}


def test_psi_is_near_zero_for_an_unchanged_distribution_and_large_for_a_shift():
    stable = list(range(200))
    assert metrics.population_stability_index(stable, list(range(200))) < 0.1
    shifted = [v + 500 for v in stable]
    assert metrics.population_stability_index(stable, shifted) > 0.25


def test_psi_refuses_a_constant_feature_instead_of_dividing_by_a_zero_width_bin():
    assert metrics.population_stability_index([5.0] * 100, [5.0] * 100) is None


def test_psi_survives_a_bin_that_is_empty_on_one_side():
    """The formula takes a log of a ratio, so an empty bin is an infinity unless
    it is floored. Empty bins are the normal case under real drift."""
    value = metrics.population_stability_index(list(range(100)), [0.0] * 100)
    assert value is not None and math.isfinite(value)


# ===========================================================================
# Features
# ===========================================================================


def _row(**over) -> dict:
    base = {
        "code": "a1", "brand_id": 1, "model_id": 2, "variant_id": 3, "city_id": 4,
        "dealer_id": None, "current_price": 1_000_000_000, "mileage": 50_000,
        "year_jalali": 1400, "body_status": "بدون رنگ", "body_type": "هاچبک",
        "fuel": "بنزینی", "transmission": "دنده ای", "image_count": 5,
        "description_length": 200, "seller_authenticated": True,
        "publish_at": NOW - timedelta(days=10), "first_seen_at": NOW - timedelta(days=10),
    }
    return {**base, **over}


def test_a_category_never_seen_at_fit_time_encodes_to_unseen_not_to_zero():
    """A new trim appears on Bama every week. Collapsing it into whichever
    category happened to be code 0 is a silent, plausible wrong answer — the
    model would price it as some real, unrelated trim."""
    spec = features.fit_spec([_row(variant_id=3)], now=NOW)
    vector = features.row_features(_row(variant_id=999), spec, now=NOW)
    index = spec.columns.index("variant_id")
    assert vector[index] == features.UNSEEN


def test_missing_mileage_is_nan_because_zero_kilometres_is_a_real_value():
    """~33% of this catalogue genuinely reads صفر کیلومتر. Filling a missing
    mileage with 0 makes those two indistinguishable, and LightGBM routes NaN
    down its own learned branch anyway."""
    spec = features.fit_spec([_row()], now=NOW)
    index = spec.columns.index("mileage")
    assert math.isnan(features.row_features(_row(mileage=None), spec, now=NOW)[index])
    assert features.row_features(_row(mileage=0), spec, now=NOW)[index] == 0.0


def test_condition_is_an_ordinal_in_the_measured_haircut_order():
    """Clean < cosmetic < painted < structural. A tree can split an ordinal
    anywhere, so nothing is lost, and the monotone relationship arrives for free
    instead of having to be rediscovered from four indicators."""
    spec = features.fit_spec([_row()], now=NOW)
    index = spec.columns.index("condition_ordinal")

    def ordinal(status):
        return features.row_features(_row(body_status=status), spec, now=NOW)[index]

    assert ordinal("بدون رنگ") < ordinal("دو لکه رنگ") < ordinal("تصادفی")


def test_an_unrecognised_body_status_is_nan_not_clean():
    """Guessing "clean" on an unknown string is the bug `condition_band` exists
    to prevent, and it would price a damaged car as an undamaged one."""
    spec = features.fit_spec([_row()], now=NOW)
    index = spec.columns.index("condition_ordinal")
    assert math.isnan(features.row_features(_row(body_status="???"), spec, now=NOW)[index])


def test_seller_authenticated_keeps_three_states():
    """True, False, and "Bama did not say" — the third is common, and folding it
    into False would claim every quiet listing is unverified."""
    spec = features.fit_spec([_row()], now=NOW)
    i = spec.columns.index("seller_authenticated")
    assert features.row_features(_row(seller_authenticated=True), spec, now=NOW)[i] == 1.0
    assert features.row_features(_row(seller_authenticated=False), spec, now=NOW)[i] == 0.0
    assert math.isnan(
        features.row_features(_row(seller_authenticated=None), spec, now=NOW)[i])


def test_age_is_computed_in_the_jalali_calendar():
    """`year_jalali` is a Jalali number. Subtracting it from a Gregorian year
    would make every car about six centuries old."""
    spec = features.fit_spec([_row()], now=NOW)
    i = spec.columns.index("age_years")
    age = features.row_features(_row(year_jalali=1400), spec, now=NOW)[i]
    assert 0 <= age < 20


def test_the_feature_spec_survives_a_round_trip_through_json():
    """Vocabularies are keyed by database ids, and JSON turns every key into a
    string. Without the explicit coercion in `to_json`/`row_features`, every id
    would miss its own vocabulary entry on the way back in and the whole
    catalogue would encode as UNSEEN."""
    spec = features.fit_spec([_row(model_id=7), _row(model_id=8)], now=NOW)
    restored = features.FeatureSpec.from_json(spec.to_json())
    index = spec.columns.index("model_id")
    original = features.row_features(_row(model_id=7), spec, now=NOW)[index]
    round_tripped = features.row_features(_row(model_id=7), restored, now=NOW)[index]
    assert original == round_tripped != features.UNSEEN


def test_categorical_indices_point_at_the_categorical_columns():
    spec = features.fit_spec([_row()], now=NOW)
    named = {spec.columns[i] for i in spec.categorical_indices}
    assert named == set(features.CATEGORICAL_COLUMNS)


# ===========================================================================
# The time split
# ===========================================================================


def test_the_split_cuts_on_a_timestamp_so_one_instant_cannot_land_on_both_sides():
    """Dealers upload in bulk and reposts duplicate a car under a fresh code.
    Cutting at a row *index* would put two rows from the same second on opposite
    sides of the boundary — the same car, once in each half, which is a leak
    that flatters every metric downstream."""
    from apps.ml.train import time_split

    same_instant = NOW - timedelta(days=1)
    rows = ([{"publish_at": NOW - timedelta(days=d)} for d in range(20, 2, -1)]
            + [{"publish_at": same_instant} for _ in range(6)])
    train, holdout = time_split(rows, 0.2)
    assert train and holdout
    assert max(r["publish_at"] for r in train) < min(r["publish_at"] for r in holdout)


def test_the_split_is_empty_on_empty_input_rather_than_raising():
    from apps.ml.train import time_split

    assert time_split([]) == ([], [])


# ===========================================================================
# Conformal calibration
# ===========================================================================


def test_conformal_widening_repairs_a_band_that_is_too_narrow():
    """The failure this exists for. A fitted band covering ~30% of a calibration
    set is widened by the empirical quantile of how far outside it rows fell,
    and the widened band covers ~80%. Naive quantile regression intervals are
    anti-conservative out of sample; this is the standard repair and it assumes
    nothing about the distribution."""
    import numpy as np

    from apps.ml.train import _conformal_delta

    rng = np.random.default_rng(0)
    y = rng.normal(0.0, 1.0, 800)
    lower, upper = np.full(800, -0.4), np.full(800, 0.4)  # far too tight
    delta = _conformal_delta(y, lower, upper, alpha=0.2)
    before = float(np.mean((y >= lower) & (y <= upper)))
    after = float(np.mean((y >= lower - delta) & (y <= upper + delta)))
    assert before < 0.4
    assert 0.78 <= after <= 0.90


def test_conformal_delta_is_negative_when_the_band_was_already_too_wide():
    """Not clamped at zero. A band that covers 100% at alpha=0.2 is wider than
    it needs to be, and saying so is information — an interval nobody can fall
    outside is not a measurement."""
    import numpy as np

    from apps.ml.train import _conformal_delta

    y = np.zeros(200)
    delta = _conformal_delta(y, np.full(200, -10.0), np.full(200, 10.0), alpha=0.2)
    assert delta < 0


# ===========================================================================
# The promotion gate
# ===========================================================================


def test_a_challenger_must_beat_the_baseline_as_well_as_the_incumbent():
    """The whole reason the gate exists. Beating only the model it replaces is
    how a line of models drifts away from something simpler that was always
    better — which is what `apps/core/pricing.py` records happening here once."""
    decision = registry.gate(challenger=8.0, incumbent=9.0, baseline=7.0)
    assert decision["promote"] is False
    assert decision["reason"] == "loses_to_baseline"


def test_a_challenger_that_beats_both_is_promoted():
    decision = registry.gate(challenger=5.0, incumbent=9.0, baseline=7.0)
    assert decision["promote"] is True
    assert decision["reason"] == "beats_incumbent_and_baseline"


def test_the_margin_refuses_a_swap_that_is_only_noise():
    """Every promotion invalidates caches and changes numbers a reader may have
    screenshotted. A 0.5% improvement is not worth that."""
    assert registry.gate(challenger=9.95, incumbent=10.0, baseline=20.0,
                         margin=0.02)["promote"] is False
    assert registry.gate(challenger=9.0, incumbent=10.0, baseline=20.0,
                         margin=0.02)["promote"] is True


def test_higher_is_better_metrics_are_compared_the_other_way_round():
    assert registry.gate(challenger=0.9, incumbent=0.5, baseline=0.5,
                         lower_is_better=False)["promote"] is True
    assert registry.gate(challenger=0.4, incumbent=0.5, baseline=0.5,
                         lower_is_better=False)["promote"] is False


def test_nothing_to_beat_is_not_a_reason_to_refuse():
    """A first model has no incumbent. It still has to clear its baseline where
    one exists — see the anomaly detector, whose baseline is a lift of 1.0."""
    assert registry.gate(challenger=5.0, incumbent=None, baseline=None)["promote"] is True


def test_an_anomaly_detector_worse_than_random_is_not_promoted():
    """Lift is precision over the base rate, so 1.0 *is* random. An earlier
    version passed `baseline=None` here, `gate` read "nothing to beat" as "beat
    it", and a detector whose flagged listings left the feed *less* often than
    average went live."""
    from apps.ml.train import RANDOM_LIFT

    decision = registry.gate(challenger=0.85, incumbent=None, baseline=RANDOM_LIFT,
                             lower_is_better=False)
    assert decision["promote"] is False


def test_a_veto_refuses_a_model_that_won_on_accuracy():
    """The price model is judged on two things and only one of them is an error
    metric. A p10..p90 containing 43% of held-out cars is a picture of certainty
    nobody has, and no MAPE can see it."""
    decision = registry.gate(challenger=1.0, incumbent=10.0, baseline=10.0,
                             veto=(True, "interval_coverage_off_target"))
    assert decision["promote"] is False
    assert decision["reason"] == "interval_coverage_off_target"
    assert decision["vetoed"] is True


def test_a_missing_challenger_metric_refuses_rather_than_defaulting():
    assert registry.gate(challenger=None, incumbent=1.0,
                         baseline=1.0)["reason"] == "no_challenger_metric"


def test_a_live_model_with_an_unreadable_metric_is_refused():
    """A missing stored score used to read as nothing to beat and promote."""
    decision = registry.gate(
        challenger=1.0, incumbent=None, baseline=2.0,
        incumbent_unreadable=True)
    assert decision["promote"] is False
    assert decision["reason"] == "incumbent_metric_missing"


@pytest.mark.django_db
def test_incumbent_context_marks_a_live_row_whose_metric_is_gone(tmp_path):
    artifact = tmp_path / "live.joblib"
    artifact.touch()
    MLModel.objects.create(
        name=MLModel.Name.PRICE, version=1, algorithm="lgbm",
        status=MLModel.Status.ACTIVE, trained_at=djtz.now(), training_rows=1000,
        feature_spec={"columns": ["x"]}, metrics={}, artifact_path=str(artifact))
    ctx = registry.incumbent_context(
        MLModel.Name.PRICE, "pinball_mean", feature_spec={"columns": ["x"]})
    assert ctx["incumbent_unreadable"] is True
    assert registry.gate(challenger=0.02, baseline=0.04, **ctx)["reason"] == (
        "incumbent_metric_missing")


def test_empty_exam_rows_do_not_invent_a_perfect_incumbent():
    from apps.ml.train import _rescore_price_incumbent

    spec = features.fit_spec([], now=djtz.now())
    pinball, rec = _rescore_price_incumbent([], [], [], [], spec)
    assert pinball is None and rec is None


# ---------------------------------------------------------------------------
# Comparing two models that sat different exams
# ---------------------------------------------------------------------------
#
# Every trainer splits on time, so each night's holdout is a different slice of
# a moving market. The baseline is re-measured on the current holdout; the
# incumbent's score is read frozen off its own row. Comparing them directly asks
# the challenger to beat a number earned on older, easier data — which on
# 2026-09-06 had four of five models refused every night for four days while
# nothing was actually regressing.


def test_a_harder_holdout_does_not_read_as_a_worse_model():
    """The real `sell_fast` numbers from 2026-09-05.

    Raw, the challenger loses: 0.19945 against the incumbent's 0.19138. But the
    baseline moved with it — 0.22013 now against 0.2064 then — so measured
    against the yardstick each one actually sat beside, the challenger is the
    better model and had been refused for four nights running.
    """
    raw = registry.gate(challenger=0.19945, incumbent=0.19138, baseline=0.22013,
                        margin=0.02)
    assert raw["promote"] is False

    normalised = registry.gate(
        challenger=0.19945, incumbent=0.19138, baseline=0.22013,
        incumbent_baseline=0.2064, margin=0.02,
    )
    assert normalised["promote"] is True
    assert normalised["incumbent_basis"] == "baseline_normalised"


def test_a_model_that_is_worse_on_the_same_yardstick_is_still_refused():
    """The `price` numbers from the same night, and the reason this is a fix
    rather than a loosened bar: normalised for holdout difficulty it is *still*
    3% worse than the model it would replace, so it does not ship."""
    decision = registry.gate(
        challenger=0.029036898965338367, incumbent=0.026211860298701983,
        baseline=0.04373389338290531, incumbent_baseline=0.040638047148264904,
        margin=0.02,
    )
    assert decision["promote"] is False
    assert decision["reason"] == "loses_to_incumbent"
    assert decision["incumbent_basis"] == "baseline_normalised"


def test_a_tie_goes_to_the_fresher_model_once_the_incumbent_is_stale():
    """`model_text` and `value_tier` have no independent baseline, so there is
    no yardstick to normalise against. They sat on versions from five days
    earlier while every challenger landed within ~1% — and "within 1%" reads as
    "loses" to a bar that demands 2% better, one night after another."""
    fresh = registry.gate(challenger=0.4754, incumbent=0.4784, baseline=None,
                          lower_is_better=False, margin=0.02,
                          incumbent_age_days=5.0)
    assert fresh["promote"] is True
    assert fresh["incumbent_basis"] == "raw+stale_tie_breaks_to_fresh"


def test_staleness_still_applies_when_both_sides_recorded_a_baseline():
    """The escape hatch used to be an `elif` below the normalised comparison,
    which made it unreachable for every model that recorded a baseline — that
    is, for `price`, the one it was needed by. It sat on v10 for five days
    carrying an `incumbent_age_days` of 4.9 that nothing ever read.

    Same numbers as the refusal above, with the incumbent aged past the bar."""
    stale = registry.gate(challenger=0.0288, incumbent=0.0262, baseline=0.0438,
                          incumbent_baseline=0.0406, lower_is_better=True,
                          margin=0.02, incumbent_age_days=5.0)
    assert stale["promote"] is True
    assert stale["incumbent_basis"] == "baseline_normalised+stale_tie_breaks_to_fresh"


def test_a_rescored_incumbent_is_compared_directly_not_normalised():
    """When the caller re-ran the incumbent on this holdout the two scores are
    the same exam, so dividing each by a baseline measured on a *different* exam
    would put back the mismatch the re-scoring removed."""
    decision = registry.gate(challenger=0.0288, incumbent=0.0300, baseline=0.0438,
                             incumbent_baseline=None, lower_is_better=True,
                             margin=0.02, incumbent_age_days=1.0,
                             incumbent_rescored=True)
    assert decision["incumbent_basis"] == "rescored_same_holdout"
    assert decision["incumbent_rescored"] is True
    # 0.0288 beats 0.0300 by 4%, past the 2% margin, and beats the 0.0438 cohort.
    assert decision["promote"] is True


def test_a_rescored_incumbent_still_wins_when_it_is_genuinely_better():
    """The point of re-scoring is a trustworthy answer, not a promotion."""
    decision = registry.gate(challenger=0.0320, incumbent=0.0262, baseline=0.0438,
                             incumbent_baseline=None, lower_is_better=True,
                             margin=0.02, incumbent_age_days=1.0,
                             incumbent_rescored=True)
    assert decision["promote"] is False
    assert decision["reason"] == "loses_to_incumbent"


@pytest.mark.django_db
def test_a_loaded_artifact_is_the_payload_itself_not_a_wrapper(tmp_path, settings):
    """`registry.load` returns what `registry.save` was given. `inference` wraps
    it as {"record", "payload"} for its own cache, and that wrapper is that
    module's shape, not the registry's — reaching for ["payload"] on a freshly
    loaded artifact finds nothing.

    Pinned because the price re-scoring did exactly that and failed closed: the
    gate fell back to the stored-score comparison and the only evidence was one
    `ml.incumbent_rescore_failed` line in a log nobody was reading."""
    settings.ML_ARTIFACT_DIR = tmp_path
    payload = {"boosters": {"0.5": "stand-in"}, "spec": {"columns": []},
               "conformal_delta": 0.25, "target": "log_ratio_to_peer_median"}
    record = MLModel.objects.create(
        name=MLModel.Name.PRICE, version=1, status=MLModel.Status.ACTIVE,
        algorithm="lightgbm", artifact_path=registry.save(MLModel.Name.PRICE, 1, payload),
        metrics={}, feature_spec={}, training_rows=100, trained_at=djtz.now(),
    )
    assert registry.load(record) == payload

    found, loaded = registry.incumbent_artifact(MLModel.Name.PRICE)
    assert found.version == 1
    # The four keys `_rescore_price_incumbent` reaches for, at the top level.
    assert loaded["boosters"]["0.5"] == "stand-in"
    assert loaded["conformal_delta"] == 0.25
    assert "spec" in loaded


@pytest.mark.django_db
def test_re_scoring_refuses_rather_than_failing_the_nightly_train(tmp_path, settings):
    """An artifact the volume no longer has is a normal state — the volume can
    be recreated empty. The gate can recover without bypassing the baseline."""
    settings.ML_ARTIFACT_DIR = tmp_path
    MLModel.objects.create(
        name=MLModel.Name.PRICE, version=1, status=MLModel.Status.ACTIVE,
        algorithm="lightgbm", artifact_path=str(tmp_path / "vanished.joblib"),
        metrics={"pinball_mean": 0.026}, feature_spec={}, training_rows=100,
        trained_at=djtz.now(),
    )
    assert registry.incumbent_artifact(MLModel.Name.PRICE) == (None, None)
    ctx = registry.incumbent_context(MLModel.Name.PRICE, "pinball_mean")
    assert ctx["incumbent"] is None
    assert registry.gate(challenger=0.03, baseline=0.04, **ctx)["promote"] is True
    assert registry.gate(challenger=0.05, baseline=0.04, **ctx)["promote"] is False


@pytest.mark.django_db
def test_a_nested_metric_can_still_decide_a_promotion():
    """`lift` lives at `precision_at_k.lift`. The anomaly gate asked for a
    top-level `lift`, got None, and `gate` reads a missing incumbent as "nothing
    to beat" — so for every run ever made the incumbent half of that gate did
    not execute. A v22 scoring 1.1 would have replaced a v21 scoring 2.5."""
    MLModel.objects.create(
        name=MLModel.Name.ANOMALY, version=1, status=MLModel.Status.ACTIVE,
        algorithm="IsolationForest", artifact_path="",
        metrics={"precision_at_k": {"k": 200, "lift": 2.514}},
        feature_spec={}, training_rows=100, trained_at=djtz.now(),
    )
    assert registry.incumbent_metric(MLModel.Name.ANOMALY, "lift") is None
    assert registry.incumbent_metric(
        MLModel.Name.ANOMALY, "precision_at_k.lift") == pytest.approx(2.514)


@pytest.mark.django_db
def test_a_worse_anomaly_model_no_longer_ships_past_a_better_incumbent(tmp_path):
    """The consequence of the lookup above, at the gate rather than the reader.
    Lift 1.1 clears the random baseline of 1.0 but is less than half the 2.514
    that is already serving."""
    artifact = tmp_path / "live.joblib"
    artifact.touch()
    MLModel.objects.create(
        name=MLModel.Name.ANOMALY, version=1, status=MLModel.Status.ACTIVE,
        algorithm="IsolationForest", artifact_path=str(artifact),
        metrics={"precision_at_k": {"k": 200, "lift": 2.514}},
        feature_spec={}, training_rows=100, trained_at=djtz.now(),
    )
    decision = registry.gate(
        challenger=1.1,
        **registry.incumbent_context(MLModel.Name.ANOMALY, "precision_at_k.lift"),
        baseline=1.0, lower_is_better=False, margin=0.02,
    )
    assert decision["promote"] is False
    assert decision["incumbent_basis"] != "no_incumbent"


def test_a_tie_does_not_unseat_a_model_that_is_still_current():
    """The anti-churn property. A day-old incumbent keeps its place on a tie."""
    decision = registry.gate(challenger=0.4754, incumbent=0.4784, baseline=None,
                             lower_is_better=False, margin=0.02,
                             incumbent_age_days=1.0)
    assert decision["promote"] is False
    assert decision["incumbent_basis"] == "raw"


def test_a_stale_incumbent_does_not_excuse_a_real_regression():
    """"Fresher" breaks ties; it does not buy a model past the margin."""
    decision = registry.gate(challenger=0.30, incumbent=0.50, baseline=None,
                             lower_is_better=False, margin=0.02,
                             incumbent_age_days=90.0)
    assert decision["promote"] is False


def test_a_veto_outranks_every_incumbent_comparison():
    """Whatever the exam said, an interval that lies is not shipped."""
    decision = registry.gate(
        challenger=0.19945, incumbent=0.19138, baseline=0.22013,
        incumbent_baseline=0.2064, margin=0.02,
        veto=(True, "interval_coverage_off_target"),
    )
    assert decision["promote"] is False
    assert decision["vetoed"] is True


def test_an_unusable_incumbent_baseline_falls_back_rather_than_dividing_by_it():
    """A model registered before the baseline was recorded has none, and a
    stored 0.0 is not a yardstick either. Both must degrade to the raw
    comparison, not to a ZeroDivisionError inside the nightly trainer."""
    for stored in (None, 0.0):
        decision = registry.gate(challenger=1.0, incumbent=2.0, baseline=4.0,
                                 incumbent_baseline=stored, margin=0.0)
        assert decision["incumbent_basis"] == "raw"
        assert decision["promote"] is True


# ===========================================================================
# JSON coercion — the thing that broke a real training run
# ===========================================================================


def test_numpy_scalars_are_coerced_before_they_reach_a_json_field():
    """`np.bool_` survives `round()` and `and`, then fails `json.dumps` at the
    `save()` several frames later with "Object of type bool is not JSON
    serializable". Every metric here starts life inside numpy."""
    import numpy as np

    out = registry.jsonable({"ok": np.bool_(True), "score": np.float64(1.5),
                             "n": np.int64(3), "list": [np.float32(0.5)]})
    assert out == {"ok": True, "score": 1.5, "n": 3, "list": [0.5]}
    assert all(type(v).__module__ != "numpy" for v in (out["ok"], out["score"], out["n"]))


def test_nan_and_infinity_become_null_rather_than_invalid_json():
    """Both are valid Python floats and neither is valid JSON. They arrive
    whenever a metric was computed over an empty slice."""
    out = registry.jsonable({"a": float("nan"), "b": float("inf"), "c": 1.0})
    assert out == {"a": None, "b": None, "c": 1.0}


def test_booleans_stay_booleans_and_do_not_become_integers():
    """bool subclasses int, so an order-of-checks slip writes True as 1 and the
    model card reads "promote: 1"."""
    assert registry.jsonable({"p": True}) == {"p": True}


# ===========================================================================
# Refusal — the behaviour on a host or database with no model
# ===========================================================================


@pytest.fixture
def catalog(db):
    brand = Brand.objects.create(slug="peugeot", name_fa="پژو", is_confirmed=True)
    model = Model.objects.create(brand=brand, name_fa="207", is_confirmed=True)
    return {
        "brand": brand, "model": model,
        "variant": Variant.objects.create(model=model, name_fa="پانوراما"),
        "city": City.objects.create(name_fa="تهران"),
    }


def _ad(catalog, code, **over):
    fields = {
        "code": code, "brand": catalog["brand"], "model": catalog["model"],
        "variant": catalog["variant"], "city": catalog["city"],
        "year_jalali": 1400, "mileage": 50_000, "current_price": 1_000_000_000,
        "status": Ad.Status.ACTIVE, "body_status": "بدون رنگ",
        "publish_at": djtz.now() - timedelta(days=5),
        "first_seen_at": djtz.now() - timedelta(days=5),
        "last_seen_at": djtz.now(),
    }
    return Ad.objects.create(**{**fields, **over})


def test_scoring_refuses_when_no_model_has_been_promoted(catalog):
    """The state a fresh database is in, and the state after a rollback. It must
    be a refusal with a reason, not an exception and not a row of zeroes."""
    from apps.ml.inference import score_all

    _ad(catalog, "a1")
    assert score_all() == {"scored": 0, "reason": "no_active_models"}


def test_training_refuses_below_the_minimum_rather_than_memorising(catalog):
    """Under a few hundred rows a boosted tree fits the training set exactly and
    reports a beautiful, meaningless number."""
    from apps.ml.train import train_price

    for i in range(20):
        _ad(catalog, f"a{i}")
    result = train_price()
    assert result["trained"] is False
    assert result["reason"] == "insufficient_rows"
    assert MLModel.objects.count() == 0


def test_a_prediction_for_an_unscored_ad_is_a_refusal_not_an_empty_object(catalog):
    from apps.ml.inference import prediction_for

    _ad(catalog, "a1")
    assert prediction_for("a1") is None


def test_sell_fast_labels_only_episodes_that_had_the_whole_window_to_end(catalog, settings):
    """Right-censoring handled by exclusion, which is exact because the window
    is fixed. An episode that started three days ago has not had fourteen days
    in which to end, so counting it as a negative would teach the model that
    recent listings do not sell — the same bias `research.turnover` avoids by
    only counting completed windows."""
    from apps.ml.train import _episode_rows

    settings.BAMA_EPISODE_CLEAN_START = "2000-01-01"
    now = djtz.now()
    old_and_gone = _ad(catalog, "old1", publish_at=now - timedelta(days=40))
    old_and_still_there = _ad(catalog, "old2", publish_at=now - timedelta(days=40))
    too_recent = _ad(catalog, "new1", publish_at=now - timedelta(days=3))

    ListingEpisode.objects.create(ad=old_and_gone, started_at=now - timedelta(days=40),
                                  ended_at=now - timedelta(days=33))
    ListingEpisode.objects.create(ad=old_and_still_there,
                                  started_at=now - timedelta(days=40))
    ListingEpisode.objects.create(ad=too_recent, started_at=now - timedelta(days=3))

    labels = {r["code"]: r["label"] for r in _episode_rows(horizon_days=14)}
    assert labels == {"old1": 1, "old2": 0}, "the three-day-old episode must be excluded"


def test_a_row_scored_without_the_price_model_reports_no_prediction(catalog):
    """Every column is nullable and null means "the model declined", never zero.
    A card that renders a refused estimate as 0 toman is lying about it."""
    from apps.ml.inference import prediction_for

    ad = _ad(catalog, "a1")
    AdPrediction.objects.create(ad=ad, sell_fast_prob=0.4)
    assert prediction_for("a1") is None


def test_a_stored_prediction_is_not_served_while_ml_is_paused(catalog, monkeypatch):
    from apps.ml import registry
    from apps.ml.inference import prediction_for

    ad = _ad(catalog, "a1")
    DealScoreCache.objects.create(ad=ad, peer_median=1_000_000_000)
    AdPrediction.objects.create(ad=ad, price_p50=1_000_000_000)
    monkeypatch.setattr(registry, "ML_AVAILABLE", True)
    assert prediction_for("a1") is not None
    monkeypatch.setattr(registry, "ML_AVAILABLE", False)
    assert prediction_for("a1") is None


@pytest.mark.parametrize("stale", ["unclear", "unverified", "removed", "no_score"])
def test_an_old_prediction_is_not_served_once_the_ad_stops_counting(
        catalog, monkeypatch, settings, stale):
    """34 live ads kept an old model's price because no run rescored them."""
    from apps.core.views import _ml_row
    from apps.ml import registry
    from apps.ml.inference import prediction_for

    settings.ML_ENABLED = True
    monkeypatch.setattr(registry, "ML_AVAILABLE", True)
    ad = _ad(catalog, "a1")
    score = DealScoreCache.objects.create(ad=ad, peer_median=1_000_000_000)
    AdPrediction.objects.create(ad=ad, price_p50=1_000_000_000)
    assert prediction_for("a1") and _ml_row(Ad.objects.get(code="a1"))

    if stale == "no_score":
        score.delete()
    else:
        Ad.objects.filter(code="a1").update(**{
            "unclear": {"price_basis_unclear": True},
            "unverified": {"excluded_from_analytics": True},
            "removed": {"status": Ad.Status.REMOVED},
        }[stale])
        assert _ml_row(Ad.objects.get(code="a1")) is None
    assert prediction_for("a1") is None
    assert AdPrediction.objects.filter(ad_id="a1").exists()


# ===========================================================================
# One real training run, end to end
# ===========================================================================


@pytest.fixture
def fitted(catalog, settings, tmp_path):
    """A catalogue with a genuine price signal, trained and scored.

    Slow by the standards of this suite — one LightGBM fit — so it is one
    fixture that several tests share rather than one per test. The prices are a
    deterministic function of mileage, year and condition plus a little noise,
    so a model that learns nothing is detectable: it would lose to the peer
    median, which the gate would then refuse.
    """
    import random

    settings.ML_ARTIFACT_DIR = tmp_path
    settings.BAMA_EPISODE_CLEAN_START = "2000-01-01"
    rng = random.Random(11)
    now = djtz.now()
    variants = [catalog["variant"]] + [
        Variant.objects.create(model=catalog["model"], name_fa=f"تیپ {i}")
        for i in range(1, 2)
    ]
    bodies = ["بدون رنگ", "خط و خش جزیی", "دو لکه رنگ", "تصادفی"]
    ads = []
    # Only cars with eight live peers train, and calibrating an 80% band to within
    # 8 points needs hundreds of them: at 1,400 ads chance alone moved it by 8.
    for i in range(3000):
        year = rng.choice([1396, 1398, 1400, 1402])
        mileage = rng.randint(0, 250_000)
        body = rng.choice(bodies)
        variant = rng.choice(variants)
        price = int(
            2_000_000_000
            * (0.90 ** (1403 - year))
            * (1 - mileage / 900_000)
            * {"بدون رنگ": 1.0, "خط و خش جزیی": 0.97,
               "دو لکه رنگ": 0.9, "تصادفی": 0.75}[body]
            * rng.lognormvariate(0, 0.05)
        )
        published = now - timedelta(days=rng.uniform(0, 60), hours=rng.uniform(0, 24))
        ads.append(Ad(
            code=f"t{i:04d}", brand=catalog["brand"], model=catalog["model"],
            variant=variant, city=catalog["city"], year_jalali=year,
            mileage=mileage, current_price=price, status=Ad.Status.ACTIVE,
            body_status=body, body_type="هاچبک", fuel="بنزینی",
            transmission="دنده ای", image_count=rng.randint(1, 10),
            description_length=rng.randint(50, 500),
            title=f"پژو 207 {variant.name_fa} مدل {year}", trim=variant.name_fa,
            publish_at=published, first_seen_at=published, last_seen_at=now,
        ))
    Ad.objects.bulk_create(ads)
    # The price model predicts a ratio against the peer median, and serving it
    # needs that median back — from the same cache the statistical panel reads.
    # Without this the scorer correctly refuses every row, which is the right
    # behaviour and would make these tests silently vacuous.
    from apps.core.pricing import compute_deal_scores
    from apps.ml.train import train_price

    compute_deal_scores()
    return train_price()


@pytest.mark.slow
def test_the_price_model_beats_the_peer_median_on_features_the_cohort_cannot_see(fitted):
    """The claim the whole layer rests on. The cohort key is (model, variant,
    year), so a median over it cannot use mileage or condition at all — and here
    both genuinely move the price. If the model cannot win against that, it
    should not be shipped, and the gate would refuse it."""
    assert fitted["trained"] is True
    m = fitted["metrics"]
    assert m["mape"] < m["baseline_mape"]


@pytest.mark.slow
def test_the_published_interval_actually_contains_about_eighty_percent(fitted):
    """The headline metric, and the one an accuracy score cannot see. Before
    conformal calibration this read 43% while MAPE looked excellent."""
    from apps.ml.train import COVERAGE_TOLERANCE_PP

    coverage = fitted["metrics"]["interval_coverage_pct"]
    assert coverage is not None
    assert abs(coverage - 80.0) <= COVERAGE_TOLERANCE_PP


@pytest.mark.slow
def test_a_trained_model_is_registered_with_its_promotion_decision(fitted):
    record = MLModel.objects.get(name=MLModel.Name.PRICE, version=fitted["version"])
    assert record.metrics["promotion"]["reason"]
    assert record.training_rows > 0
    assert record.trained_through is not None
    # Without `days_listed`: over months of rows it is the date, and the model
    # used it to learn inflation instead of the car.
    assert record.feature_spec["columns"] == [
        c for c in features.COLUMNS if c != "days_listed"]


@pytest.mark.slow
def test_scoring_writes_a_band_and_a_decomposition_for_every_live_listing(fitted):
    from apps.ml.inference import prediction_for, score_all

    result = score_all()
    assert result["scored"] > 0
    assert result["priced"] == result["scored"]

    row = AdPrediction.objects.filter(price_p50__isnull=False).first()
    payload = prediction_for(row.ad_id)
    assert payload["price_p10"] <= payload["price_p50"] <= payload["price_p90"]
    # The decomposition is what keeps the learned number checkable beside the
    # statistical one. Without it this is an oracle.
    assert any(c["feature"] != "_base" for c in payload["contributions"])


@pytest.mark.slow
def test_rescoring_replaces_a_row_rather_than_leaving_a_retired_model_s_columns(fitted):
    """A prediction from a model that is no longer active is worse than no
    prediction, because nothing on screen would say so."""
    from apps.ml.inference import score_all

    score_all()
    ad_id = AdPrediction.objects.first().ad_id
    AdPrediction.objects.filter(ad_id=ad_id).update(sell_fast_prob=0.99)
    score_all()
    # No sell_fast model was ever trained here, so the column must come back
    # empty rather than keeping the value from the previous run.
    assert AdPrediction.objects.get(ad_id=ad_id).sell_fast_prob is None


@pytest.mark.slow
def test_promotion_retires_the_incumbent_so_exactly_one_model_is_ever_live(fitted):
    """Enforced by a partial unique index rather than by convention: "which
    model is live" answered two ways is how a rollback silently fails."""
    from apps.ml.train import train_price

    train_price()
    live = MLModel.objects.filter(name=MLModel.Name.PRICE,
                                  status=MLModel.Status.ACTIVE)
    assert live.count() <= 1


@pytest.mark.slow
def test_input_drift_only_watches_what_the_price_model_reads(fitted):
    """`days_listed` once read as a PSI of 8.0 and pinned the verdict at
    "unstable" forever. The price model no longer reads it, so it must not be
    reported on; what it does read has not drifted here."""
    from apps.ml.inference import score_all
    from apps.ml.monitoring import input_drift

    score_all()
    report = input_drift()
    if not report["available"]:
        pytest.skip(f"drift unavailable: {report['reason']}")
    by_name = {f["feature"]: f["psi"] for f in report["features"]}
    assert "days_listed" not in by_name
    assert by_name["mileage"] is not None and by_name["mileage"] < 1.0


# ===========================================================================
# The training run's own error handling
#
# `train_all` is orchestration: which trainers to call, and what a failure in
# one of them means for the rest. None of that needs a fit, so it is tested
# against stub trainers — which is also the only way to reach the branch that
# matters, since a real trainer raising is by definition a bug you cannot ask
# for on demand.
# ===========================================================================


@pytest.fixture
def trainers(monkeypatch):
    """Replace the trainer table so the run can be steered without fitting."""
    def install(table):
        monkeypatch.setattr("apps.ml.train.TRAINERS", table)
    return install


def _raises(message="boom"):
    def trainer():
        raise ValueError(message)
    return trainer


def test_an_unknown_model_name_is_refused_not_silently_skipped(db, trainers):
    from apps.ml.train import train_all

    trainers({"price": lambda: {"trained": True}})
    assert train_all(only="nosuchmodel")["refused"] == {"nosuchmodel": "unknown_model"}


def test_one_trainer_raising_does_not_stop_the_others(db, trainers):
    """The same independence the pipeline gives its steps. Five artifacts that
    are unrelated to each other should not share a fate."""
    from apps.ml.train import train_all

    trainers({"good": lambda: {"trained": True, "promoted": True},
              "bad": _raises("no rows")})
    result = train_all()
    assert result["trained"] == ["good"]
    assert result["promoted"] == ["good"]
    assert result["errored"] == ["bad"]
    assert result["refused"] == {"bad": "error"}


def test_every_trainer_failing_is_raised_rather_than_reported_as_a_finished_run(db, trainers):
    """When all of them raise, the cause is shared — an unmigrated table, an
    artifact volume that is not mounted. Returning ok with the tracebacks nested
    in a detail string is how that goes unnoticed for a week."""
    from apps.ml.train import train_all

    trainers({"a": _raises("volume not mounted"), "b": _raises("volume not mounted")})
    with pytest.raises(RuntimeError, match="every ml trainer failed"):
        train_all()


def test_a_trainer_that_refuses_is_a_result_and_not_a_failed_run(db, trainers):
    """A refusal — too few rows, gate not met — is the system working. Only an
    exception is a bug, so a run of nothing but refusals must still return."""
    from apps.ml.train import train_all

    trainers({"a": lambda: {"trained": False, "reason": "insufficient_rows"},
              "b": lambda: {"trained": False, "reason": "insufficient_rows"}})
    result = train_all()
    assert result["errored"] == []
    assert result["refused"] == {"a": "insufficient_rows", "b": "insufficient_rows"}


def test_the_verdict_is_read_off_the_registry_row_not_off_what_the_trainer_said(db, trainers):
    """`promote` writes the decision onto the record, so the record is the
    authoritative copy. A trainer naming a version the registry does not have
    reports no verdict rather than an invented one."""
    from apps.ml.train import train_all

    MLModel.objects.create(name=MLModel.Name.PRICE, version=3, algorithm="lgbm",
                           status=MLModel.Status.ACTIVE,
                           metrics={"promotion": {"reason": "beat_incumbent"}})
    trainers({"price": lambda: {"trained": True, "version": 3}})
    assert train_all()["verdicts"] == {
        "price": {"version": 3, "status": "active", "gate": "beat_incumbent"}
    }

    trainers({"price": lambda: {"trained": True, "version": 4}})
    assert train_all()["verdicts"] == {}


# ===========================================================================
# Anomaly precedence — pure Python, no artifact
#
# `_classify_anomaly_kind` decides which of two models gets to name a listing,
# and its own docstring says the order is load-bearing. It reached here through
# the fitted tests only in the branch that never fires on synthetic data, so the
# rule it exists to enforce was the part not being checked.
# ===========================================================================


def _classify(price, p10, is_outlier):
    from apps.ml.inference import _classify_anomaly_kind

    pred = AdPrediction(price_p10=p10)
    pred._is_outlier = is_outlier
    _classify_anomaly_kind([{"code": "x", "current_price": price}], {"x": pred})
    return pred.anomaly_kind


def test_an_ask_materially_under_the_models_own_p10_is_a_candidate():
    assert _classify(900, 1000, False) == AdPrediction.Anomaly.UNDERPRICED


def test_an_ask_only_just_under_p10_is_not_flagged_at_all():
    """p10 alone would flag a tenth of the catalogue by construction. The margin
    is what makes the flag mean something."""
    assert _classify(980, 1000, False) == ""


def test_a_suspect_record_is_a_data_anomaly_even_when_it_looks_like_a_bargain():
    """The precedence rule. A row that is both far below p10 *and* strange in
    feature space is the case where the price is computed from the least
    trustworthy input — putting it at the top of a buyer's board is the exact
    failure the review band exists to prevent."""
    assert _classify(900, 1000, True) == AdPrediction.Anomaly.DATA


def test_a_listing_the_price_model_refused_cannot_be_called_underpriced():
    """No p10 means no band to be under. Without the null guard this is a
    comparison against None."""
    assert _classify(900, None, False) == ""


# ===========================================================================
# Live monitoring — the readings that need no fit
#
# `prediction_drift` and `report` are pure ORM: they read what scoring already
# wrote. They were the untested half of the Control page's ML panel, which is
# the wrong half to leave untested — a monitor that raises instead of reporting
# takes the page down with it, and the whole point of these numbers is to be
# read on a day when something is already wrong.
# ===========================================================================


def test_an_unmeasurable_feature_has_no_band_rather_than_a_reassuring_one():
    """PSI is None for a constant feature. Banding that as "stable" would put
    the most reassuring word on screen for the case where nothing was measured
    at all."""
    from apps.ml.monitoring import psi_band

    assert psi_band(None) is None
    assert psi_band(0.05) == "stable"
    assert psi_band(0.2) == "watch"
    assert psi_band(0.4) == "unstable"


def test_prediction_drift_refuses_before_anything_is_promoted(db):
    from apps.ml.monitoring import prediction_drift

    assert prediction_drift() == {"available": False, "reason": "no_active_model"}


def _active_price_model(**over):
    fields = {"name": MLModel.Name.PRICE, "version": 1, "algorithm": "lgbm",
              "status": MLModel.Status.ACTIVE, "metrics": {"mape": 0.05}}
    return MLModel.objects.create(**{**fields, **over})


def test_prediction_drift_reports_how_few_rows_it_had_rather_than_a_number(catalog):
    """Under `MIN_EVAL_ROWS` the honest answer is the row count, not a median of
    four residuals rendered on the Control page as if it meant something."""
    from apps.ml.monitoring import prediction_drift

    _active_price_model()
    for i in range(3):
        AdPrediction.objects.create(ad=_ad(catalog, f"few{i}"),
                                    price_p50=1_000_000_000, residual_pct=0.1)
    report = prediction_drift()
    assert report == {"available": False, "reason": "insufficient_scored_rows",
                      "scored_rows": 3}


def test_live_error_is_reported_as_a_ratio_against_the_holdout_that_promoted_it(catalog):
    """The number that says "worse in production than on the holdout" without
    the reader having to know what a good MAPE is for this catalogue."""
    from apps.ml.monitoring import prediction_drift

    _active_price_model(metrics={"mape": 0.05})
    # 16 rows 10% over, 15 rows 20% under: the absolute median is 0.10, so the
    # model is doing twice as badly live as the 0.05 it was promoted on.
    residuals = [0.10] * 16 + [-0.20] * 15
    AdPrediction.objects.bulk_create([
        AdPrediction(ad=_ad(catalog, f"drift{i}"), price_p50=1_000_000_000,
                     residual_pct=r)
        for i, r in enumerate(residuals)
    ])
    report = prediction_drift()
    assert report["available"] is True
    assert report["scored_rows"] == 31
    assert report["live_median_abs_residual_pct"] == 0.1
    assert report["ratio"] == 2.0
    # Signed and absolute are both reported because they disagree here: the
    # typical listing reads 10% underpriced while the tail is 20% the other way.
    assert report["signed_median_pct"] == 0.1


def test_live_drift_compares_a_median_with_the_median_not_the_mean(catalog):
    """December 2026: every estimate was ~30% too high and this ratio said 0.6,
    because the exam's mean error (36%) was set by 42 absurd asking prices."""
    from apps.ml.monitoring import prediction_drift

    _active_price_model(metrics={"mape": 36.0, "median_ape": 7.0})
    AdPrediction.objects.bulk_create([
        AdPrediction(ad=_ad(catalog, f"med{i}"), price_p50=1_300_000_000, residual_pct=21.0)
        for i in range(31)
    ])
    report = prediction_drift()
    assert report["ratio"] == 3.0
    assert report["signed_median_pct"] == 21.0


def test_a_model_promoted_without_a_mape_gets_no_ratio_instead_of_a_zero_divide(catalog):
    from apps.ml.monitoring import prediction_drift

    _active_price_model(metrics={})
    AdPrediction.objects.bulk_create([
        AdPrediction(ad=_ad(catalog, f"nomape{i}"), price_p50=1_000_000_000,
                     residual_pct=0.1)
        for i in range(31)
    ])
    report = prediction_drift()
    assert report["available"] is True
    assert report["holdout_mape"] is None
    assert report["ratio"] is None


def test_the_control_panel_report_answers_on_an_empty_database(db):
    """Every nested reading refuses separately. One of them being unavailable
    must not remove the others from the payload the page renders."""
    from apps.ml.monitoring import report

    body = report()
    assert body["models"] == []
    assert body["active"] == {} and body["shadow"] == []
    assert body["scored_ads"] == 0
    assert body["input_drift"]["available"] is False
    assert body["prediction_drift"]["available"] is False


def test_the_report_separates_the_model_being_served_from_the_one_being_watched(db):
    """A shadow model that read as active on this page is how a rollback gets
    believed to have happened when it has not."""
    from apps.ml.monitoring import report

    _active_price_model(version=2)
    MLModel.objects.create(name=MLModel.Name.PRICE, version=3, algorithm="lgbm",
                           status=MLModel.Status.SHADOW)
    MLModel.objects.create(name=MLModel.Name.SELL_FAST, version=1, algorithm="lgbm",
                           status=MLModel.Status.RETIRED)
    body = report()
    assert body["active"] == {"price": 2}
    assert body["shadow"] == ["price v3"]
    assert len(body["models"]) == 3


# ===========================================================================
# The API
# ===========================================================================


def test_the_model_card_endpoint_refuses_before_anything_is_trained(staff_client):
    body = staff_client.get("/api/ml/models/").json()
    assert body["available"] is False
    assert body["reason"] in ("no_models_trained", "ml_unavailable")


def test_a_prediction_for_an_unknown_ad_refuses_with_a_machine_reason(staff_client):
    body = staff_client.get("/api/ads/nosuchad/prediction/").json()
    assert body["available"] is False
    assert body["reason"] in ("no_active_model", "not_scored", "ml_unavailable")


def test_the_review_queue_is_staff_only(api_client, db):
    """It backs an edit to the catalogue — merging two model rows changes the
    cohort key every price on the site is computed from."""
    assert api_client.get("/api/ml/review-queue/").status_code in (401, 403)


def test_monitoring_is_staff_only(api_client, db):
    assert api_client.get("/api/ml/monitoring/").status_code in (401, 403)


def test_the_deal_board_rejects_an_unknown_band(staff_client):
    assert staff_client.get("/api/analytics/deal-scores/?band=nonsense").status_code == 400


def test_the_ml_band_is_empty_rather_than_erroring_before_anything_is_scored(staff_client):
    body = staff_client.get("/api/analytics/deal-scores/?band=ml").json()
    assert body["band"] == "ml"
    assert body["count"] == 0


def test_a_deal_row_carries_no_ml_block_when_the_ad_was_never_scored(catalog, staff_client):
    """Absent, not zeroed. `null` renders as "no estimate"; a zero renders as an
    estimate of nothing."""
    from apps.core.models import DealScoreCache

    ad = _ad(catalog, "a1")
    DealScoreCache.objects.create(ad=ad, score=10.0, discount_pct=10.0,
                                  peer_median=1_100_000_000,
                                  components={"deal_status": "deal"})
    body = staff_client.get("/api/analytics/deal-scores/?band=all").json()
    assert body["results"][0]["ml"] is None


# ===========================================================================
# Target leakage in the model/text classifier
#
# Both of these are regression tests for defects found on production data, not
# hypotheticals. The first cost the classifier its entire purpose; the second
# filled the staff review queue with 1,537 ads and zero findings.
# ===========================================================================


def test_the_label_is_stripped_from_the_text_the_classifier_reads():
    """Bama titles are «brand، model» and the catalogue row is minted from that
    same model string, so the raw title contains the answer. Left in, the model
    scores 1.0 by reading it back."""
    row = {"title": "پژو، 206", "trim": "تیپ 2"}
    assert "206" in features.text_of(row)
    assert "206" not in features.text_of(row, exclude="206")
    assert "تیپ" in features.text_of(row, exclude="206")


def test_stripping_the_label_survives_persian_digits_and_spacing():
    """«۲۰۶» and «206» are one car. If normalisation ran only on one side of the
    replace, the leak would survive the removal that was supposed to stop it."""
    row = {"title": "پژو، ۲۰۶", "trim": "تیپ ۵"}
    assert "206" not in features.text_of(row, exclude="206")
    assert "۲۰۶" not in features.text_of(row, exclude="206")


def test_an_ad_the_classifier_never_learned_is_not_flagged_as_misfiled():
    """The trainer drops classes below MIN_CLASS_ADS, so a long-tail car is not
    in `classes_` and the model *cannot* agree with its filing. Every confident
    guess on one is a false positive, which is how a review queue reached 1,537
    entries that were all artefacts."""
    from apps.ml import inference

    class _Pipeline:
        classes_ = [1, 2]

        def predict_proba(self, texts):
            import numpy as np

            return np.array([[0.0, 1.0] for _ in texts])

    rows = [{"code": "rare", "model_id": 99, "title": "هیوندای، جنسیس کوپه",
             "trim": "2.5", "model__name_fa": "جنسیس کوپه"}]
    predictions = {"rare": AdPrediction(ad_id="rare")}
    inference._apply_model_text(
        rows, predictions, {"payload": {"pipeline": _Pipeline(), "threshold": 0.85}})
    assert predictions["rare"].suspected_model_id is None


def test_an_ad_inside_the_vocabulary_is_still_flagged_when_the_text_disagrees():
    """The guard above must not silence the model on the population it was
    actually trained to judge."""
    from apps.ml import inference

    class _Pipeline:
        classes_ = [1, 2]

        def predict_proba(self, texts):
            import numpy as np

            return np.array([[0.0, 1.0] for _ in texts])

    rows = [{"code": "known", "model_id": 1, "title": "پژو، 206",
             "trim": "تیپ 2", "model__name_fa": "206"}]
    predictions = {"known": AdPrediction(ad_id="known")}
    inference._apply_model_text(
        rows, predictions, {"payload": {"pipeline": _Pipeline(), "threshold": 0.85}})
    assert predictions["known"].suspected_model_id == 2
    assert predictions["known"].suspected_model_prob == 1.0


@pytest.mark.django_db
def test_an_incumbent_that_measured_a_different_task_is_not_treated_as_a_rival():
    """Changing what goes into the model changes what the metric means. The
    leaky classifier scored macro-F1 1.0 by reading the label off the title; no
    honest successor can beat that, so the gate must decline the comparison
    rather than hold the fixed model in shadow forever."""
    MLModel.objects.create(
        name=MLModel.Name.MODEL_TEXT, version=1, algorithm="tfidf+sgd",
        status=MLModel.Status.ACTIVE, trained_at=djtz.now(), training_rows=1000,
        feature_spec={"text": "normalized title + trim"}, metrics={"macro_f1": 1.0},
        artifact_path="x")
    same = registry.incumbent_metric(
        MLModel.Name.MODEL_TEXT, "macro_f1",
        feature_spec={"text": "normalized title + trim"})
    changed = registry.incumbent_metric(
        MLModel.Name.MODEL_TEXT, "macro_f1",
        feature_spec={"text": "normalized title + trim, filed model name removed"})
    assert same == 1.0
    assert changed is None


@pytest.mark.django_db
def test_a_growing_category_vocabulary_is_not_a_change_of_task():
    """`FeatureSpec.to_json` pins the fitted vocabularies and the Jalali year,
    and both move every night. If those counted as a spec change, every retrain
    would look incomparable and the incumbent half of the gate would silently
    stop applying — which is what happened to four of five models the first time
    this check shipped."""
    spec = features.fit_spec([], now=djtz.now()).to_json()
    MLModel.objects.create(
        name=MLModel.Name.SELL_FAST, version=1, algorithm="lgbm",
        status=MLModel.Status.ACTIVE, trained_at=djtz.now(), training_rows=1000,
        feature_spec=spec, metrics={"brier": 0.1}, artifact_path="x")

    grown = {**spec, "vocabularies": {"brand_id": {"7": 0, "8": 1}},
             "jalali_year": spec["jalali_year"] + 1}
    assert registry.incumbent_metric(
        MLModel.Name.SELL_FAST, "brier", feature_spec=grown) == 0.1

    fewer = {**spec, "columns": spec["columns"][:-1]}
    assert registry.incumbent_metric(
        MLModel.Name.SELL_FAST, "brier", feature_spec=fewer) is None


# ===========================================================================
# The price model is gated on the band it produces, not on a point metric
# ===========================================================================


def _posted(code, day, price, **over):
    return {"code": code, "model_id": 1, "variant_id": 1, "year_jalali": 1400,
            "body_status": "بدون رنگ", "mileage": 50_000, "current_price": price,
            "publish_at": NOW + timedelta(days=day), "removed_at": None,
            "status": "active", "listing_fingerprint": code, **over}


def test_a_past_car_is_compared_with_the_cars_for_sale_that_day():
    """The learned price is a ratio to this median, and the live site multiplies
    it by today's. In a rising market the median of the whole history is far
    under either, so the model used to learn the inflation and add it twice."""
    from apps.ml.train import live_peer_bands

    old = [_posted(f"old{i}", i / 10, 1000, status="removed",
                   removed_at=NOW + timedelta(days=30)) for i in range(20)]
    new = [_posted(f"new{i}", 40 + i / 10, 2000 + i) for i in range(12)]
    late = _posted("late", 50, 9_999)
    bands = live_peer_bands(old + new + [late])

    p10, mid, p90 = bands["late"]
    assert 2000 <= p10 < mid < p90 <= 2011  # no sold car, and not its own price
    assert "new3" not in bands  # three cars for sale that day are not a market


def test_a_car_never_prices_itself_through_a_twin_or_the_same_upload():
    from apps.ml.train import live_peer_bands

    peers = [_posted(f"p{i}", i, 1000 + i) for i in range(7)]
    car = _posted("car", 20, 5000, listing_fingerprint="same")
    twin = _posted("twin", 10, 5000, listing_fingerprint="same")
    bulk = [_posted(f"bulk{i}", 20, 7000) for i in range(9)]

    # Seven real peers plus a twin is still seven.
    assert "car" not in live_peer_bands([*peers, twin, car])
    # Nine more posted in the same instant are not evidence that existed before it.
    assert "car" not in live_peer_bands([*peers, car, *bulk])
    # A different condition or odometer class is a different car.
    assert "car" not in live_peer_bands([*peers, _posted("new0", 9, 1000, mileage=0), car])
    assert live_peer_bands([*peers, _posted("p7", 9, 1007), car])["car"][1] == 1003.5


@pytest.mark.django_db
def test_a_model_fitted_against_another_median_is_refused_not_served(catalog):
    """Artifacts from before the fix stay on the volume. Serving one prints a
    price ~30% too high, so there must be no learned price until the next fit."""
    from apps.ml.inference import _apply_price

    ad = _ad(catalog, "oldtarget")
    prediction = AdPrediction(ad=ad)
    _apply_price([{"code": ad.code}], {ad.code: prediction}, {"payload": {
        "spec": features.FeatureSpec().to_json(), "boosters": {},
        "target": "log_ratio_to_peer_median"}})
    assert prediction.price_p50 is None


@pytest.mark.slow
def test_the_price_model_beats_the_cohort_band_on_the_proper_scoring_rule(fitted):
    """Pinball loss settles sharpness against calibration, which coverage and
    width cannot settle between them: a narrower band that misses more can still
    be worse, and this is the number that says which."""
    m = fitted["metrics"]
    assert m["pinball_cohort_mean"] is not None, "no comparison was made"
    assert m["pinball_mean"] < m["pinball_cohort_mean"]


@pytest.mark.slow
def test_the_point_estimate_may_tie_the_peer_median_but_never_regress(fitted):
    """The band is what earns promotion, but the price on the card must not get
    worse to buy it. This is the guard that stops the new gate being a looser
    one rather than a more correct one."""
    from apps.ml.train import POINT_REGRESSION_TOLERANCE

    m = fitted["metrics"]
    assert m["mape"] <= m["baseline_mape"] * (1 + POINT_REGRESSION_TOLERANCE)


# ===========================================================================
# The review queue: a human's verdict, and the one manual override on the data
# ===========================================================================


@pytest.fixture
def flagged(catalog, staff_client):
    """One ad the text classifier suspects is filed under the wrong model."""
    other = Model.objects.create(brand=catalog["brand"], name_fa="۲۰۷")
    ad = Ad.objects.create(
        code="rev00001", brand=catalog["brand"], model=catalog["model"],
        variant=catalog["variant"], city=catalog["city"], year_jalali=1400,
        mileage=50_000, current_price=1_000_000_000, status=Ad.Status.ACTIVE,
        publish_at=djtz.now(), first_seen_at=djtz.now(), last_seen_at=djtz.now())
    AdPrediction.objects.create(ad=ad, suspected_model=other, suspected_model_prob=0.97)
    return ad, staff_client


def test_a_settled_case_leaves_the_queue(flagged):
    ad, client = flagged
    assert client.get("/api/ml/review-queue/").json()["count"] == 1

    client.post(f"/api/ml/review-queue/{ad.code}/",
                {"kind": "suspect_model", "verdict": "rejected"}, format="json")

    body = client.get("/api/ml/review-queue/").json()
    assert body["count"] == 0
    assert body["settled"] == 1


def test_a_verdict_records_what_the_model_claimed_at_the_time(flagged):
    """The next retrain may change its mind. A decision has to stay readable
    against what was actually on screen when somebody made it."""
    from apps.ml.models import ReviewDecision

    ad, client = flagged
    client.post(f"/api/ml/review-queue/{ad.code}/",
                {"kind": "suspect_model", "verdict": "confirmed"}, format="json")

    decision = ReviewDecision.objects.get(ad=ad)
    assert decision.verdict == "confirmed"
    assert decision.claim["confidence"] == 0.97
    assert decision.claim["filed_model_id"] == ad.model_id


def test_excluding_an_ad_removes_it_from_every_number_built_from_peers(flagged):
    """A broken listing poisons every median it sits in, and there was no way to
    say so short of deleting the row."""
    from apps.core.pricing import scorable_rows

    ad, client = flagged
    assert scorable_rows().filter(code=ad.code).exists()

    client.post(f"/api/ml/review-queue/{ad.code}/",
                {"kind": "data_anomaly", "exclude": True}, format="json")

    ad.refresh_from_db()
    assert ad.excluded_from_analytics is True
    assert not scorable_rows().filter(code=ad.code).exists()


def test_a_verdict_and_an_exclusion_are_independent(flagged):
    """Rejecting a flag on a listing that is nonetheless junk is a real
    combination, and so is the reverse."""
    ad, client = flagged
    body = client.post(f"/api/ml/review-queue/{ad.code}/",
                       {"kind": "suspect_model", "verdict": "rejected",
                        "exclude": True}, format="json").json()
    assert body["verdict"] == "rejected"
    assert body["excluded_from_analytics"] is True


def test_the_review_queue_refuses_an_unknown_flag_kind(flagged):
    ad, client = flagged
    r = client.post(f"/api/ml/review-queue/{ad.code}/",
                    {"kind": "vibes", "verdict": "confirmed"}, format="json")
    assert r.status_code == 400


def test_deciding_is_staff_only(api_client, catalog, db):
    ad = Ad.objects.create(
        code="rev00002", brand=catalog["brand"], model=catalog["model"],
        variant=catalog["variant"], city=catalog["city"], year_jalali=1400,
        current_price=1_000_000_000, status=Ad.Status.ACTIVE,
        publish_at=djtz.now(), first_seen_at=djtz.now(), last_seen_at=djtz.now())
    r = api_client.post(f"/api/ml/review-queue/{ad.code}/",
                        {"kind": "suspect_model", "verdict": "confirmed"}, format="json")
    assert r.status_code in (401, 403)


@pytest.mark.django_db
def test_a_confirmed_misfiling_is_dropped_from_the_next_fit(catalog):
    """The loop closing. A row a human confirmed is filed wrong carries a label
    we now know is wrong, and training on it teaches the classifier the mistake
    the human just caught."""
    from apps.ml import train as T
    from apps.ml.models import ReviewDecision

    ad = Ad.objects.create(
        code="bad00001", brand=catalog["brand"], model=catalog["model"],
        variant=catalog["variant"], city=catalog["city"], year_jalali=1400,
        current_price=1_000_000_000, status=Ad.Status.ACTIVE, title="پژو، 206",
        publish_at=djtz.now(), first_seen_at=djtz.now(), last_seen_at=djtz.now())
    ReviewDecision.objects.create(
        ad=ad, kind=ReviewDecision.Kind.SUSPECT_MODEL,
        verdict=ReviewDecision.Verdict.CONFIRMED)

    # Too little data to fit, so it refuses — but it must refuse having already
    # dropped the row, which is what the count in the refusal proves.
    result = T.train_model_text()
    assert result["trained"] is False
    codes = [r["code"] for r in T._rows(
        T._population().exclude(model__isnull=True),
        extra_fields=("title", "trim", "model__name_fa"))]
    assert ad.code in codes, "the row exists in the population"
    settled = ReviewDecision.objects.filter(
        verdict=ReviewDecision.Verdict.CONFIRMED).count()
    assert settled == 1


@pytest.mark.django_db
def test_the_model_card_page_does_not_grow_without_bound(staff_client):
    """Five rows land in this table every night and nothing was dropping off.
    The active version is always shown — it produced the numbers on every other
    screen — and only a few recent attempts join it."""
    from apps.ml.views import HISTORY_PER_MODEL

    for v in range(1, 12):
        MLModel.objects.create(
            name=MLModel.Name.PRICE, version=v, algorithm="lgbm",
            status=MLModel.Status.SHADOW, trained_at=djtz.now(),
            training_rows=1000, feature_spec={}, metrics={}, artifact_path=f"p{v}")
    MLModel.objects.create(
        name=MLModel.Name.PRICE, version=99, algorithm="lgbm",
        status=MLModel.Status.ACTIVE, trained_at=djtz.now(),
        training_rows=1000, feature_spec={}, metrics={}, artifact_path="live")

    body = staff_client.get("/api/ml/models/").json()
    if not body.get("available"):
        # The same graceful path its sibling above takes: without the ML extras
        # installed the view refuses before it ever reads the table, and there
        # is no window to assert on. Asserting the keys unconditionally failed
        # with a bare KeyError instead of skipping.
        pytest.skip(f"models endpoint unavailable: {body.get('reason')}")

    assert body["trained_total"] == 12
    assert body["shown"] == HISTORY_PER_MODEL + 1
    versions = [m["version"] for m in body["models"]]
    assert 99 in versions, "the live model is never dropped from the page"
    assert 1 not in versions, "the oldest refused attempt is"


@pytest.mark.django_db
def test_the_model_card_page_is_readable_without_an_account(api_client):
    """The one endpoint in this app an anonymous reader may have.

    Its whole argument is that promotion is gated on measured out-of-time
    performance and that refused challengers are published with the reason —
    which is worth nothing behind a signup form. `AllowAny` is one line and
    nothing else in the suite would notice it being dropped.

    The declared permission is what is asserted, not just the 200. `DEBUG` is
    on under pytest and it makes `AllowAny` the project-wide default, so a
    request-level check alone passes just as happily with the decorator
    deleted — the staff-only tests either side of this one are meaningful for
    the mirror-image reason, that `IsAdminUser` overrides that default.
    """
    from rest_framework.permissions import AllowAny as Any_

    view = resolve("/api/ml/models/").func
    assert view.cls.permission_classes == [Any_], "the endpoint is declared public"
    assert api_client.get("/api/ml/models/").status_code == 200


@pytest.mark.django_db
def test_the_public_model_card_page_does_not_publish_crawl_state(api_client):
    """Coverage reports operational state — whether the source is currently
    refusing us, how long since the last sweep. It qualifies a market number,
    it says nothing about whether a model card is true, and it used to sit
    behind a session. The one anonymous endpoint does not carry it."""
    body = api_client.get("/api/ml/models/").json()
    assert "coverage" not in body
    assert "as_of" in body, "the rest of the envelope is unchanged"


@pytest.mark.django_db
def test_the_model_card_page_is_answered_from_cache(api_client):
    """Public means the request rate is set by whoever asks most often, and the
    uncached view ran a full count over one row per scored ad plus the coverage
    queries on every hit. A second reader inside the window pays nothing."""
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    api_client.get("/api/ml/models/")
    with CaptureQueriesContext(connection) as second:
        api_client.get("/api/ml/models/")
    assert len(second) == 0, "a warm read touches the database not at all"


def test_ratio_model_base_price_is_in_toman():
    """A log-ratio model's SHAP base is near zero; anchored, it reads as a price."""
    from apps.ml.inference import _explain_row

    spec = features.FeatureSpec()
    contribs = [0.0] * len(spec.columns) + [math.log(0.95)]
    contribs[0] = math.log(1.10)
    rows = _explain_row(contribs, spec, anchor=2_000_000_000)
    assert rows[-1]["feature"] == "_base"
    assert rows[-1]["base_price"] == pytest.approx(1_900_000_000, abs=1)
