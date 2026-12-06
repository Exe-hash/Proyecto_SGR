from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from principal.models import Compromiso, Evidencia, Observacion
from principal.reglas import ESTADOS_APROBADOS, es_registro_aprobado


class Command(BaseCommand):
    help = (
        "Sincroniza a 'Completado' los Compromisos cuya Evidencia o GestionSocial vinculada "
        "ya fue aprobada pero quedaron en otro estado (idempotente)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Muestra los compromisos que serían actualizados sin modificar la base de datos.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        qs = (
            Compromiso.objects.exclude(estado="Completado")
            .filter(
                Q(evidencia_origen__estado__in=ESTADOS_APROBADOS)
                | Q(gestiones_sociales_origen__validacion__in=ESTADOS_APROBADOS)
            )
            .select_related("evidencia_origen__revisor", "responsable")
            .prefetch_related("gestiones_sociales_origen__revisor")
            .distinct()
            .order_by("id")
        )

        compromisos = list(qs)
        if not compromisos:
            self.stdout.write(self.style.SUCCESS("No hay compromisos desincronizados por corregir."))
            return

        actualizados = 0
        for comp in compromisos:
            origen_label = None
            revisor = None
            fecha_rev = None

            try:
                ev = comp.evidencia_origen
            except Evidencia.DoesNotExist:
                ev = None

            if ev and es_registro_aprobado(ev.estado):
                origen_label = f"Evidencia {ev.codigo}"
                revisor = ev.revisor
                fecha_rev = ev.fecha_revision
            else:
                gestion_aprobada = next(
                    (g for g in comp.gestiones_sociales_origen.all() if es_registro_aprobado(g.validacion)),
                    None,
                )
                if gestion_aprobada:
                    origen_label = f"Gestión Social {gestion_aprobada.evidencia_codigo or f'#{gestion_aprobada.id}'}"
                    revisor = gestion_aprobada.revisor
                    fecha_rev = gestion_aprobada.fecha_revision

            if not origen_label:
                continue

            estado_anterior = comp.estado
            if dry_run:
                self.stdout.write(
                    f"[DRY-RUN] {comp.codigo}: '{estado_anterior}' -> 'Completado' (por {origen_label})"
                )
                actualizados += 1
                continue

            with transaction.atomic():
                comp.estado = "Completado"
                comp.save(update_fields=["estado", "actualizado_en"])
                Observacion.objects.create(
                    compromiso=comp,
                    autor=revisor or comp.responsable,
                    revisor=revisor,
                    fecha_revision=fecha_rev or timezone.now(),
                    texto=(
                        f"Cambio de estado: {estado_anterior} → Completado "
                        f"(saneamiento automático por aprobación previa de {origen_label})."
                    ),
                )
                actualizados += 1
                self.stdout.write(
                    f"[OK] {comp.codigo}: '{estado_anterior}' -> 'Completado' (por {origen_label})"
                )

        if dry_run:
            self.stdout.write(
                self.style.WARNING(f"Simulación completada: {actualizados} compromiso(s) serían sincronizados.")
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Sincronización completada: {actualizados} compromiso(s) actualizados.")
            )
