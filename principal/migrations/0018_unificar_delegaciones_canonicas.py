from django.db import migrations

from principal.delegaciones_canonicas import unificar_delegaciones_canonicas


def migrar_delegaciones_canonicas(apps, schema_editor):
    unificar_delegaciones_canonicas(apps=apps)


class Migration(migrations.Migration):

    dependencies = [
        ("principal", "0017_compromiso_en_tubo_perfilusuario_territorio"),
    ]

    operations = [
        migrations.RunPython(migrar_delegaciones_canonicas, migrations.RunPython.noop),
    ]
