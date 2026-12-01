# Generated manually for catalog_ad filter composite index

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0041_archivedimage_dhash"),
    ]

    operations = [
        migrations.AddIndex(
            model_name="ad",
            index=models.Index(
                condition=models.Q(("current_price__gt", 0)),
                fields=("status", "model", "year", "current_price"),
                name="ad_filter_model_yr_price_idx",
            ),
        ),
    ]
