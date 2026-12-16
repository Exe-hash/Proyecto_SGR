from django.core.management.base import BaseCommand

from principal.delegaciones_canonicas import unificar_delegaciones_canonicas
from principal.models import Delegacion


class Command(BaseCommand):
    help = (
        "Fusiona de forma idempotente cualquier Delegación duplicada hacia el catálogo canónico "
        "oficial de La Serena, reasignando perfiles, territorios, compromisos, casos sociales, "
        "cartas y organizaciones sin pérdida de datos."
    )

    def handle(self, *args, **options):
        resumen = unificar_delegaciones_canonicas()

        if resumen["delegaciones_fusionadas"]:
            self.stdout.write(self.style.SUCCESS("Delegaciones fusionadas:"))
            for item in resumen["delegaciones_fusionadas"]:
                self.stdout.write(f"  - {item}")
        else:
            self.stdout.write(self.style.SUCCESS("No se detectaron delegaciones duplicadas."))

        if resumen["territorios_fusionados"]:
            self.stdout.write("Territorios fusionados:")
            for item in resumen["territorios_fusionados"]:
                self.stdout.write(f"  - {item}")

        self.stdout.write(
            f"Resumen reasignaciones -> perfiles: {resumen['perfiles_reasignados']}, "
            f"territorios movidos: {resumen['territorios_reasignados']}, "
            f"compromisos: {resumen['compromisos_reasignados']}, "
            f"casos sociales: {resumen['casos_sociales_reasignados']}, "
            f"cartas: {resumen['cartas_reasignadas']}."
        )
        self.stdout.write("Delegaciones vigentes:")
        for d in Delegacion.objects.all().order_by("nombre"):
            self.stdout.write(f"  - [{d.id}] {d.nombre} (activa={d.activa})")
