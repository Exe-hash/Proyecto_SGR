from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from .models import AsignacionMeta, Dirigencia, Evidencia, GestionSocial, JuntaVecinos, Trimestre, Vecino

LIMITE_DIARIO_ACTIVIDADES = 7

AREA_TAREA_AUTOGESTIONADA = "Tarea autogestionada"

ESTADOS_APROBADOS = {"Aprobada", "Aprobado"}

ESTADOS_VERIFICACION_OFICIALES = (
    "Pendiente",
    "Aprobada",
    "Rechazada",
    "Solicitud de más antecedentes",
)

ESTADOS_PENDIENTES_REVISION = {
    "Pendiente",
    "En revisión",
    "Solicitud de más antecedentes",
}


def es_registro_aprobado(estado: str | None) -> bool:
    """Indica si un registro ya fue aprobado y, por regla de negocio, es inmutable."""
    return (estado or "").strip() in ESTADOS_APROBADOS


def validar_registro_editable(estado: str | None, etiqueta: str = "El registro") -> None:
    """Impide cualquier modificación o re-dictamen sobre un registro aprobado."""
    if es_registro_aprobado(estado):
        raise ValidationError(
            f"{etiqueta} ya se encuentra en estado Aprobada y no permite modificaciones."
        )


def validar_estado_verificacion(estado: str | None) -> str:
    """Garantiza que el dictamen pertenezca a los 4 estados oficiales del flujo."""
    estado_limpio = (estado or "").strip()
    if estado_limpio not in ESTADOS_VERIFICACION_OFICIALES:
        raise ValidationError(
            "Estado de verificación inválido. Use: Pendiente, Aprobada, Rechazada o Solicitud de más antecedentes."
        )
    return estado_limpio


def inicio_semana_actual(hoy: date | None = None) -> date:
    """Devuelve el lunes de la semana calendario vigente."""
    referencia = hoy or timezone.localdate()
    return referencia - timedelta(days=referencia.weekday())

def fecha_minima_semana_abierta(hoy: date | None = None) -> date:
    """
    Regla 4: las gestiones de lunes a viernes cierran al terminar el lunes siguiente.
    - Si hoy es lunes: todavía se permiten fechas desde el lunes de la semana pasada.
    - Desde el martes en adelante: la semana anterior queda cerrada y rige el lunes actual.
    """
    referencia = hoy or timezone.localdate()
    lunes_actual = inicio_semana_actual(referencia)
    if referencia.weekday() == 0:  # Lunes
        return lunes_actual - timedelta(days=7)
    return lunes_actual

def validar_trimestre_abierto(
    trimestre: Trimestre | None = None,
    fecha_objetivo: date | None = None,
    contexto: str = "esta operación",
) -> None:
    """
    Bloquea creación o edición de registros operativos, validaciones, ausencias,
    ajustes y asignaciones de metas en un trimestre con cerrado=True (HU-28, RN-013, CA-10).
    """
    if trimestre is not None and trimestre.cerrado:
        raise ValidationError(
            f"El trimestre '{trimestre.codigo}' está cerrado y no admite modificaciones en {contexto}."
        )

    if fecha_objetivo is not None:
        trimestre_cerrado = (
            Trimestre.objects.filter(
                fecha_inicio__lte=fecha_objetivo,
                fecha_termino__gte=fecha_objetivo,
                cerrado=True,
            )
            .order_by("-fecha_inicio")
            .first()
        )
        if trimestre_cerrado is not None:
            raise ValidationError(
                f"La fecha seleccionada corresponde al trimestre cerrado '{trimestre_cerrado.codigo}' "
                f"y no admite modificaciones en {contexto}."
            )


def validar_semana_abierta(fecha_objetivo: date, hoy: date | None = None) -> None:
    """Impide el ingreso tardío de gestiones de una semana o trimestre cerrado."""
    referencia = hoy or timezone.localdate()
    fecha_minima = fecha_minima_semana_abierta(referencia)

    if fecha_objetivo < fecha_minima:
        raise ValidationError(
            f"No se permite el ingreso tardío de gestiones de una semana cerrada "
            f"(solo se aceptan fechas desde el {fecha_minima.strftime('%d/%m/%Y')})."
        )

    validar_trimestre_abierto(fecha_objetivo=fecha_objetivo, contexto="el registro de actividades")

def vincular_vecino_a_organizacion(vecino: Vecino | None, junta_id_raw: str | int | None):
    """
    Asocia al vecino a la organización elegida (como Socio vigente si aún no pertenece).
    Si junta_id_raw viene vacío o '0', equivale a 'No pertenece a ninguna organización'.
    """
    if not vecino or not junta_id_raw:
        return None
    junta_str = str(junta_id_raw).strip()
    if not junta_str.isdigit() or int(junta_str) <= 0:
        return None

    junta = JuntaVecinos.objects.filter(pk=int(junta_str), activa=True).first()
    if not junta:
        return None

    ya_pertenece = Dirigencia.objects.filter(
        vecino=vecino,
        junta_vecinos=junta,
        vigente=True,
    ).exists()
    if not ya_pertenece:
        Dirigencia.objects.create(
            vecino=vecino,
            junta_vecinos=junta,
            cargo_dirigencia="Socio",
            fecha_inicio=timezone.localdate(),
            vigente=True,
        )
    return junta

def contar_actividades_del_dia(
    usuario,
    fecha_objetivo: date,
    excluir_evidencia_id: int | None = None,
    excluir_gestion_id: int | None = None,
) -> int:
    """Cuenta actividades (Evidencias + Gestiones Sociales) registradas por un funcionario en un día."""
    evidencias_qs = Evidencia.objects.filter(
        funcionario=usuario,
        fecha_registro=fecha_objetivo,
    )
    if excluir_evidencia_id:
        evidencias_qs = evidencias_qs.exclude(pk=excluir_evidencia_id)

    gestiones_qs = GestionSocial.objects.filter(
        caso__funcionario=usuario,
    ).filter(
        Q(fecha_ejecucion=fecha_objetivo)
        | Q(fecha_ejecucion__isnull=True, fecha_registro__date=fecha_objetivo)
    )
    if excluir_gestion_id:
        gestiones_qs = gestiones_qs.exclude(pk=excluir_gestion_id)

    return evidencias_qs.count() + gestiones_qs.count()


def validar_limite_diario(
    usuario,
    fecha_objetivo: date,
    excluir_evidencia_id: int | None = None,
    excluir_gestion_id: int | None = None,
) -> None:
    """Aplica el tope máximo de 7 actividades diarias por funcionario."""
    total_actual = contar_actividades_del_dia(
        usuario=usuario,
        fecha_objetivo=fecha_objetivo,
        excluir_evidencia_id=excluir_evidencia_id,
        excluir_gestion_id=excluir_gestion_id,
    )
    if total_actual >= LIMITE_DIARIO_ACTIVIDADES:
        raise ValidationError(
            f"Límite diario alcanzado: no se pueden registrar más de {LIMITE_DIARIO_ACTIVIDADES} "
            f"actividades para el día {fecha_objetivo.strftime('%d/%m/%Y')}."
        )


def obtener_trimestre_para_fecha(fecha_objetivo: date) -> Trimestre | None:
    """Resuelve el trimestre registrado en BD al que pertenece la fecha indicada."""
    return (
        Trimestre.objects.filter(
            fecha_inicio__lte=fecha_objetivo,
            fecha_termino__gte=fecha_objetivo,
        )
        .order_by("-fecha_inicio")
        .first()
    )


def obtener_trimestre_activo(hoy: date | None = None) -> Trimestre | None:
    """
    Resuelve el trimestre abierto activo para la fecha actual.
    - Si la fecha actual pertenece a un trimestre: lo devuelve solo si está abierto (si está cerrado, None).
    - Si ningún trimestre cubre la fecha actual, retorna el trimestre abierto más reciente.
    """
    referencia = hoy or timezone.localdate()
    trimestre_fecha = obtener_trimestre_para_fecha(referencia)
    if trimestre_fecha is not None:
        return trimestre_fecha if not trimestre_fecha.cerrado else None
    return Trimestre.objects.filter(cerrado=False).order_by("-fecha_inicio").first()


def meta_compatible_con_funcionario(catalogo_meta, funcionario) -> bool:
    """
    Valida coherencia por área/cargo (Territorial vs. Área Social) entre una meta de catálogo
    y un funcionario:
    - Si `catalogo_meta.cargo_sugerido` es None -> meta transversal (compatible con cualquier área).
    - Si el funcionario tiene cargo asignado: no permite mezclar metas territoriales
      (`es_area_social=False`) con funcionarios de Área Social (`es_area_social=True`), ni viceversa.
    """
    if catalogo_meta is None:
        return False
    cargo_meta = getattr(catalogo_meta, "cargo_sugerido", None)
    if cargo_meta is None:
        return True
    perfil = getattr(funcionario, "perfil", None)
    cargo_func = getattr(perfil, "cargo", None) if perfil else None
    if cargo_func is None:
        return True
    return bool(cargo_meta.es_area_social) == bool(cargo_func.es_area_social)


def obtener_asignaciones_meta_activas(
    usuario,
    trimestre: Trimestre | None = None,
    hoy: date | None = None,
):
    """
    Retorna estrictamente las AsignacionMeta activas asignadas a `usuario` en el trimestre activo
    (abierto) y coherentes con su área (Territorial vs. Área Social o transversales).
    Sin fallbacks a metas legacy, catálogo general, otros usuarios ni otros trimestres.
    """
    trimestre_activo = trimestre if trimestre is not None else obtener_trimestre_activo(hoy=hoy)
    if trimestre_activo is None or trimestre_activo.cerrado:
        return AsignacionMeta.objects.none()

    qs = (
        AsignacionMeta.objects.filter(
            funcionario=usuario,
            trimestre=trimestre_activo,
            trimestre__cerrado=False,
            catalogo_meta__activa=True,
        )
        .select_related("catalogo_meta", "catalogo_meta__cargo_sugerido", "trimestre")
        .order_by("catalogo_meta__codigo")
    )
    perfil = getattr(usuario, "perfil", None)
    cargo_func = getattr(perfil, "cargo", None) if perfil else None
    if cargo_func is not None:
        qs = qs.filter(
            Q(catalogo_meta__cargo_sugerido__isnull=True)
            | Q(catalogo_meta__cargo_sugerido__es_area_social=cargo_func.es_area_social)
        )
    return qs


def normalizar_rut(rut: str | None) -> str:
    """Formatea un RUT chileno a XX.XXX.XXX-Y (compatible con el formateo del frontend)."""
    limpio = "".join(c for c in (rut or "").upper() if c.isdigit() or c == "K")
    if len(limpio) < 2:
        return (rut or "").strip().upper()
    cuerpo, dv = limpio[:-1], limpio[-1]
    cuerpo_formateado = f"{int(cuerpo):,}".replace(",", ".") if cuerpo.isdigit() else cuerpo
    return f"{cuerpo_formateado}-{dv}"


def obtener_o_actualizar_vecino(
    rut: str | None,
    nombre: str | None,
    telefono: str | None,
    territorio=None,
) -> Vecino | None:
    """
    Si se entrega RUT, busca o registra el Vecino en BD para habilitar
    el autocompletado futuro sin duplicar registros.
    """
    rut_texto = (rut or "").strip()
    if not rut_texto:
        return None

    rut_norm = normalizar_rut(rut_texto)
    rut_sin_puntos = rut_norm.replace(".", "")
    nombre_limpio = (nombre or "").strip()
    telefono_limpio = (telefono or "").strip()

    vecino = Vecino.objects.filter(
        Q(rut__iexact=rut_norm) | Q(rut__iexact=rut_sin_puntos)
    ).first()

    if vecino:
        actualizados = []
        if nombre_limpio and not vecino.nombre_completo.strip():
            vecino.nombre_completo = nombre_limpio
            actualizados.append("nombre_completo")
        if telefono_limpio and not vecino.telefono.strip():
            vecino.telefono = telefono_limpio
            actualizados.append("telefono")
        if territorio and not vecino.territorio_id:
            vecino.territorio = territorio
            actualizados.append("territorio")
        if actualizados:
            vecino.save(update_fields=actualizados)
        return vecino

    return Vecino.objects.create(
        rut=rut_norm,
        nombre_completo=nombre_limpio or "Sin nombre informado",
        telefono=telefono_limpio,
        territorio=territorio,
    )


def es_tarea_autogestionada(compromiso) -> bool:
    """Indica si un Compromiso corresponde a una tarea autogestionada/autoasignada por el propio funcionario (sin puntaje)."""
    if not compromiso:
        return False
    area_limpia = (getattr(compromiso, "area", "") or "").strip()
    codigo_limpio = (getattr(compromiso, "codigo", "") or "").strip().upper()
    if area_limpia == AREA_TAREA_AUTOGESTIONADA or codigo_limpio.startswith("AUTO-"):
        return True
    creado_por_id = getattr(compromiso, "creado_por_id", None)
    responsable_id = getattr(compromiso, "responsable_id", None)
    if (
        creado_por_id
        and responsable_id
        and creado_por_id == responsable_id
        and (
            codigo_limpio.startswith("TAR-")
            or area_limpia in ("Asignación directa", "Tubo de trabajo")
        )
    ):
        return True
    return False


def motivos_sin_puntaje_evidencia(evidencia: Evidencia) -> list[str]:
    """Devuelve las razones de negocio por las cuales una evidencia no suma puntaje."""
    motivos = []
    if es_tarea_autogestionada(evidencia.compromiso_vinculado):
        motivos.append("Autogestionada · Sin puntaje")
    if evidencia.subtipo_atencion and evidencia.subtipo_atencion.es_coordinacion:
        motivos.append("Coordinación preparatoria (no pondera)")

    nombre_ok = bool((evidencia.contacto_nombre or "").strip()) or bool(
        evidencia.vecino and evidencia.vecino.nombre_completo.strip()
    )
    fono_ok = bool((evidencia.contacto_telefono or "").strip()) or bool(
        evidencia.vecino and evidencia.vecino.telefono.strip()
    )
    if not (nombre_ok and fono_ok):
        motivos.append("Falta nombre o teléfono del ciudadano (0 puntos)")

    return motivos


def motivos_sin_puntaje_gestion(gestion: GestionSocial) -> list[str]:
    """Devuelve las razones de negocio por las cuales una gestión social no suma puntaje."""
    motivos = []
    if es_tarea_autogestionada(gestion.compromiso_derivado):
        motivos.append("Autogestionada · Sin puntaje")
    if gestion.subtipo_atencion and gestion.subtipo_atencion.es_coordinacion:
        motivos.append("Coordinación preparatoria (no pondera)")
    nombre_ok = bool((gestion.caso.usuario_nombre or "").strip())
    fono_ok = bool((gestion.caso.telefono or "").strip())
    if not (nombre_ok and fono_ok):
        motivos.append("Falta nombre o teléfono del ciudadano (0 puntos)")
    return motivos