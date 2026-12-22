"""Add the one missing index, drop thirteen that cost writes and serve nothing.

Added: a hash index on `history_adversionphoto.source_url`. The photo archive
looks up "have we stored this URL already?" for every new photo, and each lookup
read the whole table: 160k lookups, 29 billion rows from 2026-09-25 to 2026-12-22.

Dropped (about 125 MB; scan counts over the same 88 days):

* `catalog_ad`: `listing_fingerprint`, `likely_reason`, `source_family`,
  `category`, `transmission` and their `_like` twins, 0 or 1 scans each.
  `image_checked_at`, 32 scans, the photo sweep's own column: as long as it is
  indexed, every sweep write also has to touch all ~45 indexes of the table.
* `snap_cohort_date_idx` and `idx_scope_date`: the same columns in the same
  order as the unique constraints `uq_snapshot_market_date` and
  `uq_index_scope_date`, which take over their reads.

No column and no row is touched. Everything runs CONCURRENTLY, so the worker
keeps writing; that needs `atomic = False`. A failed build leaves an INVALID
`photo_source_url_hash`: drop it with `DROP INDEX CONCURRENTLY` and re-run.

Rollback: `manage.py migrate core 0044` builds every dropped index again.
"""

from django.contrib.postgres.indexes import HashIndex
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models

# name -> (table, definition), exactly as PostgreSQL reports them.
DROPPED = {
    "snap_cohort_date_idx": (
        "analytics_dailyinventorysnapshot", "(model_id, variant_id, year_jalali, date)"),
    "idx_scope_date": ("analytics_marketindex", "(scope, scope_id, date)"),
    "catalog_ad_image_checked_at_f257edd1": ("catalog_ad", "(image_checked_at)"),
}
for column, suffix in (
    ("listing_fingerprint", "d3756b80"), ("likely_reason", "de95c04b"),
    ("source_family", "2b4964c4"), ("category", "a7240a53"), ("transmission", "4cd6dbfa"),
):
    index = f"catalog_ad_{column}_{suffix}"
    DROPPED[index] = ("catalog_ad", f"({column})")
    DROPPED[f"{index}_like"] = ("catalog_ad", f"({column} varchar_pattern_ops)")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("core", "0044_ad_verified_model_cov"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="adversionphoto",
            index=HashIndex(fields=["source_url"], name="photo_source_url_hash"),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    [f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"'],
                    [f'CREATE INDEX CONCURRENTLY IF NOT EXISTS "{name}" ON "{table}" {columns}'],
                )
                for name, (table, columns) in DROPPED.items()
            ],
            state_operations=[
                migrations.RemoveIndex(model_name="dailyinventorysnapshot",
                                       name="snap_cohort_date_idx"),
                migrations.RemoveIndex(model_name="marketindex", name="idx_scope_date"),
                migrations.AlterField("ad", "image_checked_at",
                                      models.DateTimeField(blank=True, null=True)),
                migrations.AlterField("ad", "listing_fingerprint",
                                      models.CharField(blank=True, max_length=64)),
                migrations.AlterField("ad", "source_family",
                                      models.CharField(blank=True, max_length=160)),
                migrations.AlterField("ad", "category",
                                      models.CharField(blank=True, max_length=120)),
                migrations.AlterField("ad", "transmission",
                                      models.CharField(blank=True, max_length=64)),
                migrations.AlterField("ad", "likely_reason", models.CharField(
                    blank=True, max_length=24, choices=[
                        ("likely_sold", "Likely sold"), ("likely_expired", "Likely expired"),
                        ("reposted", "Relisted under a new code"), ("unknown", "Unknown")])),
            ],
        ),
    ]
