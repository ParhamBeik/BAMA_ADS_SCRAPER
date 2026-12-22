"""`sync_rows`: rebuilds write only the difference, with the same end state."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.db.models import QuerySet
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.core.models import Ad, Brand, DealScoreCache, MarketIndex, Model
from apps.core.pricing import _stored_scores
from apps.core.sync import sync_rows

D0, D1, D2 = date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)


def _sync(rows):
    return sync_rows(
        MarketIndex, rows, key=("scope", "scope_id", "date"),
        existing=MarketIndex.objects.filter(scope="market", scope_id=None),
    )


@pytest.mark.django_db
def test_inserts_updates_and_deletes_only_the_difference():
    rows = [MarketIndex(scope="market", scope_id=None, date=D0, index_value=100.0),
            MarketIndex(scope="market", scope_id=None, date=D1, index_value=101.0)]
    assert _sync(rows) == {"created": 2, "updated": 0, "deleted": 0, "unchanged": 0}
    before = {m.date: (m.pk, m.calculated_at) for m in MarketIndex.objects.all()}

    # Same D0, changed D1, new D2.
    rows = [MarketIndex(scope="market", scope_id=None, date=D0, index_value=100.0),
            MarketIndex(scope="market", scope_id=None, date=D1, index_value=102.0),
            MarketIndex(scope="market", scope_id=None, date=D2, index_value=103.0)]
    assert _sync(rows) == {"created": 1, "updated": 1, "deleted": 0, "unchanged": 1}
    after = {m.date: m for m in MarketIndex.objects.all()}
    assert (after[D0].pk, after[D0].calculated_at) == before[D0]  # not rewritten
    assert after[D1].pk == before[D1][0]
    assert after[D1].index_value == 102.0
    assert after[D1].calculated_at > before[D1][1]  # auto_now set on update

    # D0 is gone from the new series.
    rows = [MarketIndex(scope="market", scope_id=None, date=D1, index_value=102.0),
            MarketIndex(scope="market", scope_id=None, date=D2, index_value=103.0)]
    assert _sync(rows) == {"created": 0, "updated": 0, "deleted": 1, "unchanged": 2}
    assert set(MarketIndex.objects.values_list("date", flat=True)) == {D1, D2}


@pytest.mark.django_db
def test_an_unchanged_rebuild_writes_nothing():
    rows = lambda: [MarketIndex(scope="market", scope_id=None, date=D0,  # noqa: E731
                                index_value=100.0, return_pct=float("nan"))]
    _sync(rows())
    with CaptureQueriesContext(connection) as ctx:
        assert _sync(rows())["unchanged"] == 1
    # One SELECT for the existing rows; NaN must not read as "changed".
    assert len(ctx.captured_queries) == 1


@pytest.mark.django_db
def test_a_second_row_for_a_null_key_is_removed():
    """A unique constraint does not stop two rows whose key holds a NULL."""
    MarketIndex.objects.bulk_create([
        MarketIndex(scope="market", scope_id=None, date=D0, index_value=100.0),
        MarketIndex(scope="market", scope_id=None, date=D0, index_value=100.0),
    ])
    _sync([MarketIndex(scope="market", scope_id=None, date=D0, index_value=100.0)])
    assert MarketIndex.objects.count() == 1


@pytest.mark.django_db
def test_json_tuples_compare_equal_to_the_lists_they_come_back_as():
    now = timezone.now()
    Ad.objects.create(code="sync1", current_price=1, publish_at=now, last_seen_at=now)

    def rows():
        return [DealScoreCache(ad_id="sync1", score=10.0, components={"band": (1, 2)})]

    sync_rows(DealScoreCache, rows(), key=("ad_id",), existing=DealScoreCache.objects.all())
    result = sync_rows(DealScoreCache, rows(), key=("ad_id",),
                       existing=DealScoreCache.objects.all())
    assert result["unchanged"] == 1


def _points(n, value):
    return [MarketIndex(scope="market", scope_id=None, date=D0 + timedelta(days=i),
                        index_value=value) for i in range(n)]


@pytest.mark.django_db
def test_updates_go_out_in_chunks_and_a_failure_undoes_all_of_them():
    """`bulk_update` prepares every batch it is given in memory before writing."""
    _sync(_points(5, 100.0))
    real, sizes = QuerySet.bulk_update, []

    def fail_on_the_last(self, objs, *args, **kwargs):
        sizes.append(len(objs))
        if len(sizes) == 3:
            raise RuntimeError("connection lost")
        return real(self, objs, *args, **kwargs)

    existing = MarketIndex.objects.order_by("date")
    rows = _points(5, 200.0)
    with patch.object(QuerySet, "bulk_update", fail_on_the_last), \
            pytest.raises(RuntimeError):
        sync_rows(MarketIndex, rows, key=("scope", "scope_id", "date"),
                  existing=existing, batch_size=2)
    assert sizes == [2, 2, 1]
    assert set(MarketIndex.objects.values_list("index_value", flat=True)) == {100.0}


@pytest.mark.django_db
def test_stored_scores_finds_moved_ads_once_and_skips_the_second_query():
    now = timezone.now()
    brand = Brand.objects.create(slug="syncbrand", name_fa="برند")
    here, there = (Model.objects.create(brand=brand, name_fa=n) for n in ("یک", "دو"))
    for code, model in (("here", here), ("moved", there), ("other", there)):
        Ad.objects.create(code=code, brand=brand, model=model, current_price=1,
                          publish_at=now, last_seen_at=now)
        DealScoreCache.objects.create(ad_id=code, score=1.0, components={})

    with CaptureQueriesContext(connection) as ctx:
        assert [r.ad_id for r in _stored_scores(here.pk, ["here"])] == ["here"]
    assert len(ctx.captured_queries) == 1
    rows = _stored_scores(here.pk, ["here", "moved", "never-scored"])
    assert sorted(r.ad_id for r in rows) == ["here", "moved"]
    assert len(_stored_scores(None, [])) == 3
