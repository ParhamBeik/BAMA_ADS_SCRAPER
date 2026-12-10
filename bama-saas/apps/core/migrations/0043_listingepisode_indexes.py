# Generated manually for ListingEpisode composite indexes used by survival & turnover queries

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0042_catalog_filter_index"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="listingepisode",
            index=models.Index(fields=("ad", "started_at"), name="ep_ad_started_idx"),
        ),
        migrations.AddIndex(
            model_name="listingepisode",
            index=models.Index(fields=("started_at", "ad"), name="ep_started_ad_idx"),
        ),
    ]
