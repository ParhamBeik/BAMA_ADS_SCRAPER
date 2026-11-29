"""Add partial scorable-clean Ad index and DailyInventorySnapshot(model, date) index."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0039_refresh_price_basis_unclear"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="ad",
            index=models.Index(
                condition=models.Q(
                    current_price__gt=10000000,
                    has_high_outlier=False,
                    image_dead_at__isnull=True,
                    is_verified=True,
                    price_basis_unclear=False,
                    status="active",
                ),
                fields=["status", "publish_at"],
                name="ad_scorable_clean_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="dailyinventorysnapshot",
            index=models.Index(
                fields=["model", "date"],
                name="snap_model_date_idx",
            ),
        ),
    ]
