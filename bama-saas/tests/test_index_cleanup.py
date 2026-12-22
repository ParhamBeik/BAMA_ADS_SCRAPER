"""Migration 0045: the names it drops are the names PostgreSQL really has."""

from __future__ import annotations

import importlib

import pytest
from django.db import connection

DROPPED = importlib.import_module("apps.core.migrations.0045_drop_unused_indexes").DROPPED


@pytest.mark.django_db
def test_unused_indexes_are_gone_and_the_photo_lookup_has_one():
    """`DROP INDEX IF EXISTS` is silent about a wrong name, so look."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT tablename, indexname, indexdef FROM pg_indexes "
                       "WHERE schemaname = 'public'")
        rows = cursor.fetchall()
    definitions = {name: definition for _, name, definition in rows}
    assert not DROPPED.keys() & definitions.keys()
    assert "USING hash (source_url)" in definitions["photo_source_url_hash"]

    on_ads = [d for table, _, d in rows if table == "catalog_ad"]
    for column in ("listing_fingerprint", "likely_reason", "source_family",
                   "transmission", "image_checked_at"):
        assert not [d for d in on_ads if f"({column}" in d], column
