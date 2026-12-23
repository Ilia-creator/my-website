from django.core.management import call_command
from django.db import migrations


def create_cache_table(apps, schema_editor):
    # Таблица для кэша в базе (CACHES в settings.py): на ней держатся лимиты сообщений PrinceAI,
    # заказов и попыток входа — общие для всех процессов gunicorn. Команда ничего не делает,
    # если таблица уже есть.
    call_command('createcachetable', database=schema_editor.connection.alias, verbosity=0)


class Migration(migrations.Migration):

    dependencies = [
        ('princeai', '0006_ai_providers'),
    ]

    operations = [
        migrations.RunPython(create_cache_table, migrations.RunPython.noop),
    ]
