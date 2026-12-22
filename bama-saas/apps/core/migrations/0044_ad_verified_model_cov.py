"""Covering index for the turnover join.

`research._turnover_tally` joins every recent `ListingEpisode` to `catalog_ad`
and reads only `code`, `is_verified` and `model_id` from the ad. Without this
index Postgres reads the whole 426 MB heap for those three columns: 2.0 s a call,
27.8k calls and 2.4 TB read from 2026-09-25 to 2026-12-22 (`pg_stat_statements`).

`CONCURRENTLY` so the worker keeps writing ads while it builds (~10 MB, seconds).
That needs `atomic = False`. If a build fails it leaves an INVALID index; drop it
with `DROP INDEX CONCURRENTLY ad_verified_model_cov;` and re-run `migrate`.

Rollback: `manage.py migrate core 0043` (drops the index concurrently). Nothing
reads the index by name, so dropping it only restores the old plan.
"""

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("core", "0043_listingepisode_indexes"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="ad",
            index=models.Index(
                fields=("code",),
                include=("model",),
                condition=models.Q(is_verified=True),
                name="ad_verified_model_cov",
            ),
        ),
    ]
