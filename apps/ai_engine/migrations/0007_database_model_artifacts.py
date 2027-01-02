from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("ai_engine", "0006_signal_decision_tape"),
    ]

    operations = [
        migrations.CreateModel(
            name="AIModelArtifact",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("artifact_key", models.CharField(max_length=512, unique=True)),
                ("content", models.BinaryField()),
                ("manifest", models.JSONField(blank=True, default=dict)),
                ("sha256", models.CharField(db_index=True, max_length=64)),
                ("content_size", models.PositiveBigIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "ordering": ["-updated_at"],
                "indexes": [models.Index(fields=["sha256", "updated_at"], name="ai_artifact_sha_updated_idx")],
            },
        ),
    ]
