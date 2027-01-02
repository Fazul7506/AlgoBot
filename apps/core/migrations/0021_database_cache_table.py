from django.core.cache.backends.db import DatabaseCache
from django.db import migrations


CACHE_TABLE = "algobot_cache"


def create_database_cache_table(apps, schema_editor):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        existing = connection.introspection.table_names(cursor)
        if CACHE_TABLE not in existing:
            DatabaseCache(CACHE_TABLE, {}).create_table(cursor)


def drop_database_cache_table(apps, schema_editor):
    schema_editor.execute(f'DROP TABLE IF EXISTS "{CACHE_TABLE}"')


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
