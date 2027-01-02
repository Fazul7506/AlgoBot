from django.core.management import call_command
from django.db import migrations


CACHE_TABLE = "algobot_cache"


def create_database_cache_table(apps, schema_editor):
    call_command(
        "createcachetable",
        CACHE_TABLE,
        database=schema_editor.connection.alias,
        verbosity=0,
    )


def drop_database_cache_table(apps, schema_editor):
    schema_editor.execute(
        f"DROP TABLE IF EXISTS {schema_editor.connection.ops.quote_name(CACHE_TABLE)}"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0020_durable_job"),
    ]

    operations = [
        migrations.RunPython(
            create_database_cache_table,
            reverse_code=drop_database_cache_table,
        ),
    ]
