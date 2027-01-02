from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("ai_engine", "0007_database_model_artifacts"),
    ]

    operations = [
        migrations.AddField(
            model_name="aimodelartifact",
            name="legacy_source_uri",
            field=models.CharField(blank=True, default="", max_length=1024),
        ),
    ]
