from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("core", "0019_consolidate_activity_events")]
    operations = [
        migrations.CreateModel(
            name="DurableJob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("task_name", models.CharField(db_index=True, max_length=255)),
                ("payload", models.JSONField(default=dict)),
                ("status", models.CharField(choices=[("pending", "Pending"), ("running", "Running"), ("succeeded", "Succeeded"), ("failed", "Failed"), ("expired", "Expired")], db_index=True, default="pending", max_length=16)),
                ("priority", models.PositiveSmallIntegerField(db_index=True, default=5)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("scheduled_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("expires_at", models.DateTimeField(blank=True, null=True)),
                ("locked_at", models.DateTimeField(blank=True, db_index=True, null=True)),
                ("worker_id", models.CharField(blank=True, max_length=128)),
                ("result", models.JSONField(blank=True, null=True)),
                ("error", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={"ordering": ["priority", "scheduled_at", "id"]},
        ),
        migrations.AddIndex(model_name="durablejob", index=models.Index(fields=["status", "scheduled_at", "priority"], name="core_job_claim_idx")),
    ]
