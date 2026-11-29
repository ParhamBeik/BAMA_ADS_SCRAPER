# Generated manually for ArchivedImage.dhash

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0040_performance_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="archivedimage",
            name="dhash",
            field=models.CharField(blank=True, db_index=True, default="", max_length=16),
        ),
    ]
