import csv
from functools import wraps
from urllib.parse import urlencode
import uuid

from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q, Sum
from django.shortcuts import redirect, render
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.html import format_html

from .forms import UsuarioCRUDForm
from .models import (
    CasoSocial,
    Compromiso,
    Delegacion,
    Evidencia,
    GestionSocial,
    Meta,
    Observacion,
    Dirigencia,
    JuntaVecinos,
)
from .models import Cargo, CatalogoMeta, TipoOrganizacion
from .periodos import contexto_periodo_actual

from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from .models import AjusteDesempeno, Territorio, Vecino

from datetime import date

import os
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from .auditoria import registrar_auditoria
from .models import AsignacionMeta, Hito, RegistroAuditoria, SubtipoAtencion, TipoAtencion
from .reglas import (
    AREA_TAREA_AUTOGESTIONADA,
    ESTADOS_APROBADOS,
    LIMITE_DIARIO_ACTIVIDADES,
    contar_actividades_del_dia,
    es_registro_aprobado,
    es_tarea_autogestionada,
    inicio_semana_actual,
    meta_compatible_con_funcionario,
    motivos_sin_puntaje_evidencia,
    motivos_sin_puntaje_gestion,
    normalizar_rut,
    obtener_asignaciones_meta_activas,
    obtener_o_actualizar_vecino,
    obtener_trimestre_activo,
    obtener_trimestre_para_fecha,
    validar_estado_verificacion,
    validar_limite_diario,
    validar_registro_editable,
    validar_semana_abierta,
    validar_trimestre_abierto,
    fecha_minima_semana_abierta,
    vincular_vecino_a_organizacion,
)

from django.urls import reverse, reverse_lazy
from .models import CartaOficinaPartes

from decimal import Decimal, InvalidOperation
from .metricas import (
    calcular_resumen_equipo,
    calcular_resumen_funcionario,
    contar_dias_habiles,
    enviar_notificacion_ajuste,
    resolver_trimestre_periodo,
)
from .models import Ausencia, Trimestre

def usuario_tiene_rol(usuario, *roles):
    """Indica si un usuario posee al menos uno de los roles solicitados."""
    return (
        usuario.is_authenticated
        and (
            usuario.is_superuser
            or usuario.groups.filter(name__in=roles).exists()
        )
    )


def usuario_es_area_social(usuario) -> bool:
    """
    Indica si el usuario pertenece al rol Funcionario y su cargo tiene
    es_area_social=True (único perfil autorizado para crear/editar/derivar Casos Sociales).
    """
    if not usuario or not usuario.is_authenticated:
        return False
    if not usuario.groups.filter(name="Funcionario").exists():
        return False
    if usuario.groups.filter(name="Delegado").exists():
        return False
    perfil = getattr(usuario, "perfil", None)
    return bool(perfil and perfil.cargo and perfil.cargo.es_area_social)


def requiere_roles(*roles):
    """Protege una vista y devuelve error 403 si el rol no está autorizado."""

    def decorador(vista):
        @login_required(login_url="principal:inicio")
        @wraps(vista)
        def vista_protegida(request, *args, **kwargs):
            if not usuario_tiene_rol(request.user, *roles):
                raise PermissionDenied
            return vista(request, *args, **kwargs)

        return vista_protegida

    return decorador


def requiere_area_social(vista):
    """Restringe una vista exclusivamente a Funcionarios cuyo cargo tenga es_area_social=True."""

    @login_required(login_url="principal:inicio")
    @wraps(vista)
    def vista_protegida(request, *args, **kwargs):
        if not usuario_es_area_social(request.user):
            raise PermissionDenied(
                "Solo usuarios con rol Funcionario y cargo de Área Social pueden realizar esta acción."
            )
        return vista(request, *args, **kwargs)

    return vista_protegida


def _contar_pendientes_trimestre(trimestre: Trimestre) -> tuple[int, int]:
    """Cuenta (evidencias_pendientes, gestiones_sociales_pendientes) en estado Pendiente en un trimestre."""
    ev_pend = (
        Evidencia.objects.filter(estado="Pendiente")
        .filter(
            Q(trimestre=trimestre)
            | Q(
                trimestre__isnull=True,
                fecha_registro__range=(trimestre.fecha_inicio, trimestre.fecha_termino),
            )
        )
        .count()
    )
    gest_pend = (
        GestionSocial.objects.filter(validacion="Pendiente")
        .filter(
            Q(fecha_ejecucion__range=(trimestre.fecha_inicio, trimestre.fecha_termino))
            | Q(
                fecha_ejecucion__isnull=True,
                fecha_registro__date__range=(trimestre.fecha_inicio, trimestre.fecha_termino),
            )
        )
        .count()
    )
    return ev_pend, gest_pend


def contexto_usuario(request, **contexto):
    """
    Agrega al template los permisos visuales, contadores discretos de la barra lateral,
    estado del trimestre seleccionado y datos reales del perfil del usuario que inició sesión.
    """
    perfil = getattr(request.user, "perfil", None)
    puede_ver_panel = usuario_tiene_rol(
        request.user, "Funcionario", "Delegado", "Coordinador", "Administrador"
    )
    puede_registrar_actividades = usuario_tiene_rol(request.user, "Funcionario")
    puede_ver_agenda = usuario_tiene_rol(
        request.user, "Funcionario", "Delegado", "Coordinador", "Administrador"
    )
    puede_ver_equipo = usuario_tiene_rol(request.user, "Delegado")
    puede_ver_coordinacion = usuario_tiene_rol(request.user, "Coordinador")
    puede_verificar_evidencias = usuario_tiene_rol(request.user, "Delegado")
    puede_administrar = usuario_tiene_rol(request.user, "Administrador")

    badge_verificacion_pendientes = 0
    badge_agenda_vencidos = 0
    if request.user.is_authenticated:
        if puede_verificar_evidencias:
            ev_pend_qs = Evidencia.objects.filter(
                estado__in=["Pendiente", "En revisión", "Solicitud de más antecedentes"]
            )
            gest_pend_qs = GestionSocial.objects.filter(
                validacion__in=["Pendiente", "Solicitud de más antecedentes"]
            )
            if request.user.is_superuser:
                badge_verificacion_pendientes = ev_pend_qs.count() + gest_pend_qs.count()
            elif perfil and perfil.delegacion_id:
                ev_pend_qs = ev_pend_qs.filter(funcionario__perfil__delegacion_id=perfil.delegacion_id)
                gest_pend_qs = gest_pend_qs.filter(
                    Q(caso__delegacion_id=perfil.delegacion_id)
                    | Q(caso__funcionario__perfil__delegacion_id=perfil.delegacion_id)
                )
                badge_verificacion_pendientes = ev_pend_qs.count() + gest_pend_qs.count()

        if puede_ver_agenda:
            hoy = timezone.localdate()
            comp_venc_qs = Compromiso.objects.exclude(
                estado__in=["Completado", "Rechazado"]
            ).filter(Q(estado="Vencido") | Q(fecha_limite__lt=hoy))
            if request.user.is_superuser or puede_administrar or puede_ver_coordinacion:
                badge_agenda_vencidos = comp_venc_qs.count()
            elif puede_ver_equipo:
                if perfil and perfil.delegacion_id:
                    badge_agenda_vencidos = comp_venc_qs.filter(
                        territorio_id=perfil.delegacion_id
                    ).count()
            else:
                badge_agenda_vencidos = comp_venc_qs.filter(responsable=request.user).count()

    ctx_periodo = contexto_periodo_actual(request)
    periodo_activo = ctx_periodo["periodo_activo"]
    trimestre_seleccionado = resolver_trimestre_periodo(
        periodo_activo["fecha_inicio"],
        periodo_activo["fecha_fin"],
    )
    trimestre_cerrado = bool(trimestre_seleccionado and trimestre_seleccionado.cerrado)

    contexto.update(
        {
            "puede_ver_panel": puede_ver_panel,
            "puede_registrar_actividades": puede_registrar_actividades,
            "puede_ver_agenda": puede_ver_agenda,
            "es_area_social": usuario_es_area_social(request.user),
            "puede_ver_equipo": puede_ver_equipo,
            "puede_ver_coordinacion": puede_ver_coordinacion,
            "puede_verificar_evidencias": puede_verificar_evidencias,
            "puede_administrar": puede_administrar,
            "nombre_usuario": (request.user.get_full_name().strip() or request.user.get_username()),
            "cargo_usuario": perfil.cargo.nombre if (perfil and perfil.cargo) else "Sin cargo asignado",
            "delegacion_usuario": perfil.delegacion.nombre if (perfil and perfil.delegacion) else "Sin delegación asignada",
            "badge_verificacion_pendientes": badge_verificacion_pendientes,
            "badge_agenda_vencidos": badge_agenda_vencidos,
            "trimestre_seleccionado": trimestre_seleccionado,
            "trimestre_cerrado": trimestre_cerrado,
        }
    )
    contexto.update(ctx_periodo)

    return contexto

def _rango_periodo_activo(request):
    """Devuelve (fecha_inicio, fecha_fin) del trimestre seleccionado en la barra superior."""
    periodo = contexto_periodo_actual(request)["periodo_activo"]
    return periodo["fecha_inicio"], periodo["fecha_fin"]


def _funcionarios_activos_queryset(delegacion=None):
    """
    Devuelve los usuarios activos con rol 'Funcionario', sin excluir a quienes
    aún no tengan actividades o metas cargadas en el trimestre. Si se indica una
    delegación, filtra estrictamente por perfil.delegacion.
    """
    qs = (
        User.objects.filter(is_active=True, groups__name="Funcionario")
        .select_related("perfil__cargo", "perfil__delegacion", "perfil__territorio")
        .order_by("first_name", "last_name", "username")
        .distinct()
    )
    if delegacion is not None:
        qs = qs.filter(perfil__delegacion=delegacion)
    return qs


def _resolver_usuario_objetivo(request):
    """
    Permite a Administrador y Coordinador inspeccionar cualquier funcionario y a Delegado
    inspeccionar funcionarios de su propia delegación desde Mi Panel / Mis Evidencias.
    """
    es_admin = request.user.is_superuser or usuario_tiene_rol(request.user, "Administrador")
    es_coordinador = usuario_tiene_rol(request.user, "Coordinador")
    es_delegado = usuario_tiene_rol(request.user, "Delegado")

    if not (es_admin or es_coordinador or es_delegado):
        return request.user, {
            "puede_inspeccionar_funcionarios": False,
            "funcionarios_buscador": [],
            "usuario_objetivo": request.user,
            "viendo_otro_usuario": False,
        }

    if es_delegado and not (es_admin or es_coordinador):
        perfil_del = getattr(request.user, "perfil", None)
        if perfil_del and perfil_del.delegacion_id:
            funcionarios_qs = _funcionarios_activos_queryset(perfil_del.delegacion)
        else:
            funcionarios_qs = User.objects.none()
    else:
        funcionarios_qs = _funcionarios_activos_queryset()

    param = request.GET.get("funcionario")
    if param == "propio":
        request.session.pop("funcionario_inspeccionado_id", None)
        objetivo_id = None
    elif param and param.isdigit():
        objetivo_id = int(param)
        request.session["funcionario_inspeccionado_id"] = objetivo_id
    else:
        objetivo_id = request.session.get("funcionario_inspeccionado_id")

    usuario_objetivo = request.user
    if objetivo_id:
        encontrado = funcionarios_qs.filter(pk=objetivo_id).first()
        if encontrado:
            usuario_objetivo = encontrado
        else:
            request.session.pop("funcionario_inspeccionado_id", None)

    return usuario_objetivo, {
        "puede_inspeccionar_funcionarios": True,
        "funcionarios_buscador": funcionarios_qs,
        "usuario_objetivo": usuario_objetivo,
        "viendo_otro_usuario": usuario_objetivo.pk != request.user.pk,
    }

def renderizar(request, plantilla, contexto=None):
    """Renderiza una plantilla incluyendo el contexto del usuario conectado."""
    return render(
        request,
        plantilla,
        contexto_usuario(request, **(contexto or {})),
    )

def destino_por_rol(usuario):
    """Devuelve la ruta de la página principal según el rol y cargo del usuario."""
    if usuario_tiene_rol(usuario, "Administrador"):
        return "principal:administracion"
    if usuario_tiene_rol(usuario, "Coordinador"):
        return "principal:coordinacion"
    if usuario_tiene_rol(usuario, "Delegado"):
        return "principal:equipo"
    if usuario_es_area_social(usuario):
        return "principal:area_social"
    return "principal:panel"


def landing(request):
    """Página pública de bienvenida del SGR."""
    return render(request, "principal/landing.html")

def inicio(request):
    if request.method == "POST":
        nombre_usuario = request.POST.get("username", "").strip()
        contrasena = request.POST.get("password", "")

        usuario = authenticate(
            request,
            username=nombre_usuario,
            password=contrasena,
        )

        if usuario is not None:
            login(request, usuario)
            perfil = getattr(usuario, "perfil", None)
            if perfil and perfil.debe_cambiar_clave:
                messages.warning(
                    request,
                    "Ingresaste con una contraseña temporal. Debes actualizarla para continuar.",
                )
                return redirect("principal:cambiar_password_inicial")
            return redirect(destino_por_rol(usuario))

        return render(
            request,
            "principal/inicio.html",
            {"error_inicio": "Usuario o contraseña incorrectos."},
        )

    return render(request, "principal/inicio.html")

MAX_ARCHIVO_BYTES = 5 * 1024 * 1024  # 5 MB


def _validar_archivo_subido(archivo, extensiones_permitidas):
    """Valida extensión y tamaño máximo de archivos en servidor."""
    if not archivo:
        return
    ext = os.path.splitext(archivo.name)[1].lower()
    if ext not in extensiones_permitidas:
        permitidas_txt = ", ".join(sorted(extensiones_permitidas))
        raise ValidationError(f"Formato de archivo no permitido ({ext}). Use: {permitidas_txt}.")
    if archivo.size > MAX_ARCHIVO_BYTES:
        raise ValidationError("El archivo supera el tamaño máximo permitido de 5 MB.")
    
@requiere_roles("Funcionario")
@transaction.atomic
def actividades(request):
    hoy = timezone.localdate()
    lunes_semana = fecha_minima_semana_abierta(hoy)
    perfil = getattr(request.user, "perfil", None)
    trimestre_activo = obtener_trimestre_activo(hoy=hoy)

    if request.method == "POST":
        fecha_str = (request.POST.get("fecha") or "").strip()
        actividad_txt = (request.POST.get("actividad") or "").strip()
        accion_txt = (request.POST.get("accion") or "").strip()
        rut_vecino = (request.POST.get("rut_vecino") or "").strip()
        contacto = (request.POST.get("contacto") or "").strip()
        telefono = (request.POST.get("telefono") or "").strip()
        fotografia = request.FILES.get("fotografia")
        meta_id_legacy = (request.POST.get("meta_id") or "").strip() or None
        asignacion_meta_id = (request.POST.get("asignacion_meta_id") or "").strip() or None
        subtipo_id = (request.POST.get("subtipo_atencion_id") or "").strip() or None
        hito_id = (request.POST.get("hito_id") or "").strip() or None

        try:
            fecha_reg = date.fromisoformat(fecha_str) if fecha_str else hoy
        except ValueError:
            messages.error(request, "La fecha de registro no tiene un formato válido.")
            return redirect("principal:actividades")

        if not (actividad_txt and accion_txt):
            messages.error(request, "Debes completar la actividad/solicitud y la acción realizada.")
            return redirect("principal:actividades")

        if not fotografia:
            messages.error(request, "Debes adjuntar una fotografía de evidencia.")
            return redirect("principal:actividades")

        try:
            validar_semana_abierta(fecha_reg, hoy=hoy)
            validar_limite_diario(request.user, fecha_reg)
            _validar_archivo_subido(fotografia, {".jpg", ".jpeg", ".png"})
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("principal:actividades")

        sector_id = (request.POST.get("sector_id") or "").strip() or None
        sector_obj = Territorio.objects.filter(pk=sector_id).first() if sector_id else None
        subtipo_obj = SubtipoAtencion.objects.filter(pk=subtipo_id, activo=True).first() if subtipo_id else None
        hito_obj = Hito.objects.filter(pk=hito_id).first() if hito_id else None
        trimestre_obj = obtener_trimestre_para_fecha(fecha_reg)
        trimestre_esperado = trimestre_obj or trimestre_activo

        if meta_id_legacy and not asignacion_meta_id:
            messages.error(
                request,
                "La meta enviada no es válida. Debes seleccionar una meta asignada a tu usuario en el trimestre activo.",
            )
            return redirect("principal:actividades")

        asig_obj = None
        if asignacion_meta_id:
            if not asignacion_meta_id.isdigit():
                messages.error(request, "La meta seleccionada no es válida.")
                return redirect("principal:actividades")
            asig_obj = (
                obtener_asignaciones_meta_activas(
                    request.user,
                    trimestre=trimestre_esperado,
                    hoy=hoy,
                )
                .filter(pk=int(asignacion_meta_id))
                .first()
            )
            if asig_obj is None:
                messages.error(
                    request,
                    "La meta seleccionada no pertenece a tus asignaciones activas en el trimestre vigente.",
                )
                return redirect("principal:actividades")

        vecino_obj = obtener_o_actualizar_vecino(
            rut=rut_vecino,
            nombre=contacto,
            telefono=telefono,
            territorio=sector_obj,
        )
        vincular_vecino_a_organizacion(vecino_obj, request.POST.get("junta_vecinos_id"))
        if vecino_obj:
            if not contacto:
                contacto = vecino_obj.nombre_completo
            if not telefono:
                telefono = vecino_obj.telefono

        etiqueta_defecto = "Actividad social" if usuario_es_area_social(request.user) else "Actividad territorial"
        item_medir_txt = (
            asig_obj.catalogo_meta.nombre
            if asig_obj
            else (subtipo_obj.nombre if subtipo_obj else etiqueta_defecto)
        )[:150]

        codigo_evi = f"EVI-{uuid.uuid4().hex[:5].upper()}"
        nueva_evidencia = Evidencia(
            codigo=codigo_evi,
            funcionario=request.user,
            estado="Pendiente",
            fecha_registro=fecha_reg,
            item_medir=item_medir_txt,
            solicitud=actividad_txt,
            accion=accion_txt,
            vecino=vecino_obj,
            contacto_nombre=contacto or None,
            contacto_telefono=telefono or None,
            subtipo_atencion=subtipo_obj,
            hito=hito_obj,
            trimestre=trimestre_obj or (asig_obj.trimestre if asig_obj else None),
            es_usuario_delegado=False,
            fotografia=fotografia,
            meta_relacionada=None,
            asignacion_meta=asig_obj,
        )

        compromiso_existente_id = (request.POST.get("compromiso_existente_id") or "").strip()
        compromiso_seguimiento_extra = None
        comp_existente = None

        if compromiso_existente_id.isdigit():
            comp_existente = (
                Compromiso.objects.filter(
                    pk=int(compromiso_existente_id),
                    responsable=request.user,
                )
                .exclude(estado__in=["Completado", "Rechazado"])
                .first()
            )

        if comp_existente and not _compromiso_esta_bloqueado(comp_existente):
            ev_previa = Evidencia.objects.filter(compromiso_vinculado=comp_existente).first()
            if ev_previa is None:
                nueva_evidencia.compromiso_vinculado = comp_existente
            elif ev_previa.estado == "Rechazada":
                ev_previa.compromiso_vinculado = None
                ev_previa.save(update_fields=["compromiso_vinculado"])
                nueva_evidencia.compromiso_vinculado = comp_existente
            elif es_tarea_autogestionada(comp_existente):
                messages.warning(
                    request,
                    f"La tarea autoasignada {comp_existente.codigo} ya tiene una evidencia pendiente en verificación "
                    f"({ev_previa.codigo}). Puedes editarla desde Mis Evidencias.",
                )
                return redirect("principal:evidencias")
            else:
                compromiso_seguimiento_extra = comp_existente
        elif request.POST.get("crear_compromiso") == "on":
            id_delegacion = request.POST.get("territorio")
            delegacion = (
                Delegacion.objects.filter(pk=id_delegacion).first()
                or (perfil.delegacion if perfil else None)
                or Delegacion.objects.first()
            )
            responsable_id = (request.POST.get("responsable_id") or "").strip()
            responsable = (
                User.objects.filter(pk=responsable_id, is_active=True).first()
                if responsable_id.isdigit()
                else request.user
            ) or request.user

            fecha_comp_str = (request.POST.get("fecha_comprometida") or "").strip()
            try:
                fecha_lim = date.fromisoformat(fecha_comp_str) if fecha_comp_str else fecha_reg
            except ValueError:
                fecha_lim = fecha_reg

            codigo_com = f"COM-{uuid.uuid4().hex[:5].upper()}"
            area_comp = (request.POST.get("area") or "Gestión territorial").strip()
            if area_comp == AREA_TAREA_AUTOGESTIONADA:
                area_comp = "Gestión territorial"
            nuevo_compromiso = Compromiso.objects.create(
                codigo=codigo_com,
                titulo=actividad_txt[:250],
                descripcion=accion_txt,
                territorio=delegacion,
                sector=sector_obj,
                vecino=vecino_obj,
                responsable=responsable,
                creado_por=request.user,
                trimestre=trimestre_obj,
                area=area_comp,
                solicitante=contacto or "Sin especificar",
                fecha=fecha_reg,
                plazo=fecha_lim.strftime("%Y-%m-%d"),
                fecha_limite=fecha_lim,
            )
            nueva_evidencia.compromiso_vinculado = nuevo_compromiso

        nueva_evidencia.save()

        if compromiso_seguimiento_extra is not None:
            Observacion.objects.create(
                compromiso=compromiso_seguimiento_extra,
                autor=request.user,
                texto=f"Evidencia {codigo_evi} registrada en seguimiento de este compromiso.",
            )

        motivos = motivos_sin_puntaje_evidencia(nueva_evidencia)
        if motivos:
            messages.warning(
                request,
                f"Evidencia {codigo_evi} registrada en estado Pendiente. Nota de puntaje: {' · '.join(motivos)}.",
            )
        else:
            messages.success(request, f"Evidencia {codigo_evi} registrada correctamente y enviada a verificación.")
        return redirect("principal:evidencias")

    asignaciones_qs = obtener_asignaciones_meta_activas(
        request.user,
        trimestre=trimestre_activo,
        hoy=hoy,
    )

    funcionarios_disponibles = (
        User.objects.filter(is_active=True, groups__name="Funcionario")
        .order_by("first_name", "last_name", "username")
        .distinct()
    )

    compromisos_abiertos_qs = (
        Compromiso.objects.filter(responsable=request.user)
        .exclude(estado__in=["Completado", "Rechazado"])
        .select_related("territorio", "sector", "vecino", "creado_por")
        .order_by("fecha_limite", "-fecha")
    )
    compromisos_abiertos_usuario = [
        c for c in compromisos_abiertos_qs if not _compromiso_esta_bloqueado(c)
    ]

    compromiso_preseleccionado = None
    junta_preseleccionada_id = None
    prellenado_actividad = {}
    compromiso_param = (request.GET.get("compromiso") or "").strip()
    if compromiso_param.isdigit():
        comp_id_int = int(compromiso_param)
        comp_sel = next((c for c in compromisos_abiertos_usuario if c.id == comp_id_int), None)
        if comp_sel is not None:
            compromiso_preseleccionado = comp_sel
            if comp_sel.vecino_id:
                dir_vigente = (
                    Dirigencia.objects.filter(
                        vecino_id=comp_sel.vecino_id,
                        vigente=True,
                        junta_vecinos__activa=True,
                    )
                    .order_by("-fecha_inicio")
                    .first()
                )
                if dir_vigente:
                    junta_preseleccionada_id = dir_vigente.junta_vecinos_id
            prellenado_actividad = {
                "actividad": comp_sel.titulo,
                "rut_vecino": comp_sel.vecino.rut if comp_sel.vecino else "",
                "contacto": (comp_sel.vecino.nombre_completo if comp_sel.vecino else "") or (comp_sel.solicitante or ""),
                "telefono": comp_sel.vecino.telefono if comp_sel.vecino else "",
                "junta_vecinos_id": junta_preseleccionada_id,
                "delegacion_id": comp_sel.territorio_id,
                "sector_id": comp_sel.sector_id,
                "area": comp_sel.area or "",
            }

    return renderizar(
        request,
        "principal/actividades.html",
        {
            "pagina": "actividades",
            "delegaciones": Delegacion.objects.filter(activa=True),
            "territorios": Territorio.objects.filter(activo=True).select_related("delegacion"),
            "subtipos_atencion": SubtipoAtencion.objects.filter(activo=True).select_related("tipo_atencion"),
            "hitos_activos": Hito.objects.exclude(estado="Suspendido").select_related("territorio"),
            "asignaciones_meta": asignaciones_qs,
            "funcionarios_disponibles": funcionarios_disponibles,
            "actividades_hoy": contar_actividades_del_dia(request.user, hoy),
            "limite_diario": LIMITE_DIARIO_ACTIVIDADES,
            "fecha_minima_semana": lunes_semana,
            "delegacion_actual_id": perfil.delegacion_id if perfil else None,
            "organizaciones_activas": JuntaVecinos.objects.filter(activa=True).select_related("territorio").order_by("nombre"),
            "compromisos_abiertos_usuario": compromisos_abiertos_usuario,
            "compromiso_preseleccionado": compromiso_preseleccionado,
            "junta_preseleccionada_id": junta_preseleccionada_id,
            "prellenado_actividad": prellenado_actividad,
        },
    )


DIAS_PROXIMO_VENCER = 3


def _compromiso_esta_bloqueado(compromiso):
    """Un compromiso queda inmutable si está Completado o su evidencia/gestión social origen ya fue Aprobada."""
    if compromiso.estado == "Completado":
        return True
    try:
        ev_origen = compromiso.evidencia_origen
    except Evidencia.DoesNotExist:
        ev_origen = None
    if ev_origen and es_registro_aprobado(ev_origen.estado):
        return True
    prefetched = getattr(compromiso, "_prefetched_objects_cache", {})
    if "gestiones_sociales_origen" in prefetched:
        return any(es_registro_aprobado(g.validacion) for g in compromiso.gestiones_sociales_origen.all())
    return compromiso.gestiones_sociales_origen.filter(validacion__in=ESTADOS_APROBADOS).exists()


def _sincronizar_compromiso_por_aprobacion(
    compromiso,
    actor,
    origen_label: str,
    observacion: str = "",
    fecha_revision=None,
) -> bool:
    """
    Sincroniza a 'Completado' un Compromiso vinculado cuando su Evidencia o GestionSocial
    es aprobada, dejando trazabilidad del cambio en su historial de observaciones.
    """
    if not compromiso or compromiso.estado == "Completado":
        return False

    estado_anterior = compromiso.estado
    compromiso.estado = "Completado"
    compromiso.save(update_fields=["estado", "actualizado_en"])

    obs_limpia = (observacion or "").strip()
    texto_historial = (
        f"Cambio de estado: {estado_anterior} → Completado "
        f"(sincronización automática por aprobación de {origen_label})."
    )
    if obs_limpia:
        texto_historial = f"{texto_historial} Observación: {obs_limpia}"

    autor_registro = actor or compromiso.responsable
    Observacion.objects.create(
        compromiso=compromiso,
        autor=autor_registro,
        revisor=actor,
        fecha_revision=fecha_revision or timezone.now(),
        texto=texto_historial,
    )
    registrar_auditoria(
        usuario=actor,
        accion="CAMBIO_ESTADO",
        entidad="Compromiso",
        objeto_id=compromiso.codigo,
        valor_anterior={"estado": estado_anterior},
        valor_nuevo={"estado": "Completado"},
        observacion=texto_historial,
    )
    return True


@requiere_roles("Funcionario", "Delegado", "Coordinador", "Administrador")
@transaction.atomic
def agenda(request):
    perfil = getattr(request.user, "perfil", None)
    es_delegado = usuario_tiene_rol(request.user, "Delegado")
    es_coordinador = usuario_tiene_rol(request.user, "Coordinador")
    es_admin = usuario_tiene_rol(request.user, "Administrador") or request.user.is_superuser
    es_vista_global = es_admin or es_coordinador
    puede_resolver_tubo = es_delegado or es_admin
    es_solo_lectura_cartas = es_coordinador or es_admin
    puede_gestionar_cartas = (
        usuario_tiene_rol(request.user, "Funcionario", "Delegado")
        and not es_solo_lectura_cartas
    )
    delegacion_usuario = perfil.delegacion if (perfil and not es_vista_global) else None

    if request.method == "POST":
        accion = (request.POST.get("accion") or "actualizar").strip()
        codigo_recibido = (request.POST.get("codigo") or "").strip()

        if accion == "reasignar":
            if not puede_resolver_tubo:
                raise PermissionDenied("Solo un Delegado o Administrador puede reasignar compromisos.")
            if not codigo_recibido:
                messages.error(request, "Compromiso inválido para reasignación.")
                return redirect("principal:agenda")

            compromiso = get_object_or_404(
                Compromiso.objects.select_related("evidencia_origen", "responsable"),
                codigo=codigo_recibido,
            )

            # Validación estricta en servidor: Delegado solo opera sobre compromisos de su propia delegación
            if not es_admin:
                if not (perfil and perfil.delegacion_id and compromiso.territorio_id == perfil.delegacion_id):
                    raise PermissionDenied("Solo puedes reasignar compromisos de tu propia delegación.")

            # Nunca permitir reasignar un compromiso completado o bloqueado
            if _compromiso_esta_bloqueado(compromiso):
                messages.error(
                    request,
                    f"El compromiso {compromiso.codigo} ya está completado o bloqueado y no se puede reasignar.",
                )
                return redirect("principal:agenda")

            nuevo_resp_id = (request.POST.get("nuevo_responsable_id") or "").strip()
            motivo_reasig = (request.POST.get("motivo_reasignacion") or "").strip()
            if not nuevo_resp_id.isdigit():
                messages.error(request, "Selecciona un funcionario válido para reasignar el compromiso.")
                return redirect("principal:agenda")

            nuevo_responsable = get_object_or_404(
                User.objects.select_related("perfil"),
                pk=int(nuevo_resp_id),
                is_active=True,
            )

            # Validación estricta en servidor: Delegado solo reasigna a funcionarios de su propia delegación
            if not es_admin:
                p_nuevo = getattr(nuevo_responsable, "perfil", None)
                if not (p_nuevo and p_nuevo.delegacion_id == perfil.delegacion_id):
                    raise PermissionDenied(
                        "Solo puedes reasignar compromisos a funcionarios de tu propia delegación."
                    )

            if nuevo_responsable.id == compromiso.responsable_id:
                messages.info(request, f"El compromiso {compromiso.codigo} ya está asignado a ese funcionario.")
                return redirect("principal:agenda")

            anterior_nombre = (
                compromiso.responsable.get_full_name().strip() or compromiso.responsable.username
            )
            nuevo_nombre = nuevo_responsable.get_full_name().strip() or nuevo_responsable.username

            compromiso.responsable = nuevo_responsable
            compromiso.save(update_fields=["responsable", "actualizado_en"])

            texto_reasig = f"Reasignación de compromiso: {anterior_nombre} → {nuevo_nombre}."
            if motivo_reasig:
                texto_reasig = f"{texto_reasig} Motivo: {motivo_reasig}"
            Observacion.objects.create(
                compromiso=compromiso,
                autor=request.user,
                revisor=request.user,
                fecha_revision=timezone.now(),
                texto=texto_reasig,
            )
            registrar_auditoria(
                usuario=request.user,
                accion="REASIGNACION",
                entidad="Compromiso",
                objeto_id=compromiso.codigo,
                valor_anterior={"responsable": anterior_nombre},
                valor_nuevo={"responsable": nuevo_nombre},
                observacion=motivo_reasig or texto_reasig,
            )
            messages.success(
                request,
                f"Compromiso {compromiso.codigo} reasignado a {nuevo_nombre}.",
            )
            return redirect("principal:agenda")

        nuevo_estado = (request.POST.get("nuevo_estado") or "").strip()
        nuevo_texto = (request.POST.get("observacion") or "").strip()

        if not codigo_recibido:
            messages.error(request, "Datos incompletos para actualizar el compromiso.")
            return redirect("principal:agenda")

        compromiso = get_object_or_404(
            Compromiso.objects.select_related("evidencia_origen"),
            codigo=codigo_recibido,
        )

        # Coordinador: puede registrar observaciones cronológicas multi-delegación (HU-24) sin cerrar compromisos
        if es_coordinador and not puede_resolver_tubo:
            if nuevo_estado and nuevo_estado != compromiso.estado:
                raise PermissionDenied(
                    "El Coordinador solo puede registrar observaciones cronológicas de coordinación en el Tubo."
                )
            if _compromiso_esta_bloqueado(compromiso):
                messages.error(
                    request,
                    f"El compromiso {compromiso.codigo} ya está aprobado/completado y no permite modificaciones.",
                )
                return redirect("principal:agenda")
            if not nuevo_texto:
                messages.error(request, "Debes ingresar una observación para registrar el seguimiento.")
                return redirect("principal:agenda")
            Observacion.objects.create(
                compromiso=compromiso,
                autor=request.user,
                texto=f"[Coordinación] {nuevo_texto}",
            )
            messages.success(request, f"Observación de coordinación registrada en {compromiso.codigo}.")
            return redirect("principal:agenda")

        if not nuevo_estado:
            messages.error(request, "Datos incompletos para actualizar el compromiso.")
            return redirect("principal:agenda")

        if nuevo_estado not in {"Pendiente", "En proceso", "Completado", "Rechazado", "Vencido"}:
            messages.error(request, "Estado de compromiso inválido.")
            return redirect("principal:agenda")

        if not es_admin:
            if es_delegado and not (perfil and perfil.delegacion_id and compromiso.territorio_id == perfil.delegacion_id):
                raise PermissionDenied("No tienes permiso para acceder a compromisos de otra delegación.")
            if delegacion_usuario and compromiso.territorio_id != delegacion_usuario.id:
                raise PermissionDenied("No tienes permiso para acceder a compromisos de otra delegación.")

        es_dueno = (
            compromiso.responsable_id == request.user.id
            or compromiso.creado_por_id == request.user.id
        )
        if not (es_dueno or puede_resolver_tubo):
            raise PermissionDenied("Solo puedes modificar tus propios registros en el Tubo.")

        if not puede_resolver_tubo and nuevo_estado not in {"Pendiente", "En proceso"}:
            raise PermissionDenied(
                "Solo un Delegado o Administrador puede marcar un compromiso como Completado o Rechazado."
            )


        if _compromiso_esta_bloqueado(compromiso):
            messages.error(
                request,
                f"El compromiso {compromiso.codigo} ya está aprobado/completado y no permite modificaciones.",
            )
            return redirect("principal:agenda")

        estado_anterior = compromiso.estado
        cambio_estado = estado_anterior != nuevo_estado

        if cambio_estado:
            compromiso.estado = nuevo_estado
            compromiso.save(update_fields=["estado", "actualizado_en"])

            texto_historial = f"Cambio de estado: {estado_anterior} → {nuevo_estado}."
            if nuevo_texto:
                texto_historial = f"{texto_historial} Observación: {nuevo_texto}"

            es_cierre = nuevo_estado in ("Completado", "Rechazado")
            Observacion.objects.create(
                compromiso=compromiso,
                autor=request.user,
                revisor=request.user if es_cierre else None,
                fecha_revision=timezone.now() if es_cierre else None,
                texto=texto_historial,
            )
            registrar_auditoria(
                usuario=request.user,
                accion="CAMBIO_ESTADO",
                entidad="Compromiso",
                objeto_id=compromiso.codigo,
                valor_anterior={"estado": estado_anterior},
                valor_nuevo={"estado": nuevo_estado},
                observacion=nuevo_texto or texto_historial,
            )
            messages.success(
                request,
                f"Compromiso {compromiso.codigo} actualizado de '{estado_anterior}' a '{nuevo_estado}'.",
            )
        elif nuevo_texto:
            Observacion.objects.create(
                compromiso=compromiso,
                autor=request.user,
                texto=nuevo_texto,
            )
            messages.success(request, f"Observación registrada en el compromiso {compromiso.codigo}.")
        else:
            messages.info(request, f"No se registraron cambios en el compromiso {compromiso.codigo}.")

        return redirect("principal:agenda")


    tab_activo = request.GET.get("tab", "seguimiento")
    if tab_activo not in ("seguimiento", "cartas"):
        tab_activo = "seguimiento"

    inicio_periodo, fin_periodo = _rango_periodo_activo(request)
    fecha_desde_str = (request.GET.get("fecha_desde") or "").strip()
    fecha_hasta_str = (request.GET.get("fecha_hasta") or "").strip()
    filtro_func = (request.GET.get("funcionario_id") or "").strip()
    filtro_estado = (request.GET.get("estado") or "").strip()
    filtro_area = (request.GET.get("area") or "").strip()
    filtro_sector = (request.GET.get("sector_id") or "").strip()
    filtro_deleg = (request.GET.get("delegacion_id") or "").strip()

    try:
        fecha_desde = date.fromisoformat(fecha_desde_str) if fecha_desde_str else inicio_periodo
    except ValueError:
        fecha_desde = inicio_periodo
    try:
        fecha_hasta = date.fromisoformat(fecha_hasta_str) if fecha_hasta_str else fin_periodo
    except ValueError:
        fecha_hasta = fin_periodo


    compromisos_qs = (
        Compromiso.objects.filter(fecha__range=(fecha_desde, fecha_hasta), en_tubo=True)
        .select_related("territorio", "sector", "vecino", "responsable", "creado_por", "evidencia_origen")
        .prefetch_related("observaciones__autor", "gestiones_sociales_origen")
        .order_by("-fecha", "-id")
    )
    cartas_qs = (
        CartaOficinaPartes.objects.filter(fecha_ingreso__range=(fecha_desde, fecha_hasta))
        .select_related("delegacion", "vecino", "responsable", "creado_por")
        .order_by("-fecha_ingreso", "-id")
    )

    if delegacion_usuario:
        compromisos_qs = compromisos_qs.filter(territorio=delegacion_usuario)
        cartas_qs = cartas_qs.filter(delegacion=delegacion_usuario)
    elif filtro_deleg.isdigit():
        compromisos_qs = compromisos_qs.filter(territorio_id=int(filtro_deleg))
        cartas_qs = cartas_qs.filter(delegacion_id=int(filtro_deleg))


    total_seguimiento = compromisos_qs.count()
    total_cartas_all = cartas_qs.count()


    if filtro_func.isdigit():
        compromisos_qs = compromisos_qs.filter(responsable_id=int(filtro_func))
        cartas_qs = cartas_qs.filter(responsable_id=int(filtro_func))

    if filtro_area:
        compromisos_qs = compromisos_qs.filter(area__iexact=filtro_area)
    if filtro_sector.isdigit():
        compromisos_qs = compromisos_qs.filter(sector_id=int(filtro_sector))

    if filtro_estado:
        if tab_activo == "seguimiento":
            compromisos_qs = compromisos_qs.filter(estado=filtro_estado)
        else:
            cartas_qs = cartas_qs.filter(estado=filtro_estado)


    hoy = timezone.localdate()
    trimestre_sel_agenda = resolver_trimestre_periodo(inicio_periodo, fin_periodo)
    trimestre_cerrado_agenda = bool(trimestre_sel_agenda and trimestre_sel_agenda.cerrado)
    es_funcionario_agenda = usuario_tiene_rol(request.user, "Funcionario")
    total_vencidos = 0
    total_proximos_vencer = 0
    compromisos_reales = []
    for c in compromisos_qs:
        bloqueado = _compromiso_esta_bloqueado(c)
        es_dueno = c.responsable_id == request.user.id or c.creado_por_id == request.user.id
        c.esta_bloqueado_ui = bloqueado
        c.es_dueno_ui = es_dueno
        c.puede_editar_ui = (not bloqueado) and (not trimestre_cerrado_agenda) and (es_dueno or puede_resolver_tubo)
        c.puede_comentar_ui = (not bloqueado) and (not trimestre_cerrado_agenda) and (es_dueno or puede_resolver_tubo or es_coordinador)
        c.puede_reasignar_ui = (not bloqueado) and (not trimestre_cerrado_agenda) and puede_resolver_tubo
        c.puede_registrar_evidencia_ui = (
            es_funcionario_agenda
            and (not bloqueado)
            and c.responsable_id == request.user.id
            and c.estado not in ("Completado", "Rechazado")
        )

        alerta_plazo = ""
        etiqueta_plazo = ""
        if c.estado not in ("Completado", "Rechazado"):
            if c.estado == "Vencido" or (c.fecha_limite and c.fecha_limite < hoy):
                alerta_plazo = "vencido"
                dias_atraso = (hoy - c.fecha_limite).days if c.fecha_limite else None
                if dias_atraso and dias_atraso > 0:
                    etiqueta_plazo = f"Vencido sin cierre (hace {dias_atraso} día{'s' if dias_atraso != 1 else ''})"
                else:
                    etiqueta_plazo = "Vencido sin cierre"
                total_vencidos += 1
            elif c.fecha_limite:
                dias_restantes = (c.fecha_limite - hoy).days
                if 0 <= dias_restantes <= DIAS_PROXIMO_VENCER:
                    alerta_plazo = "proximo"
                    if dias_restantes == 0:
                        etiqueta_plazo = "Próximo a vencer (vence hoy)"
                    else:
                        etiqueta_plazo = (
                            f"Próximo a vencer (en {dias_restantes} día{'s' if dias_restantes != 1 else ''})"
                        )
                    total_proximos_vencer += 1

        c.alerta_plazo_ui = alerta_plazo
        c.etiqueta_plazo_ui = etiqueta_plazo
        compromisos_reales.append(c)


    cartas_lista = list(cartas_qs)
    c_en_proceso = sum(1 for x in cartas_lista if x.estado == "En proceso")
    c_aprobada = sum(1 for x in cartas_lista if x.estado == "Aprobada")
    c_finalizada = sum(1 for x in cartas_lista if x.estado == "Finalizada")
    c_no_aplica = sum(1 for x in cartas_lista if x.estado == "No aplica")
    c_aplicables = c_en_proceso + c_aprobada + c_finalizada

    resumen_cartas = {
        "total": len(cartas_lista),
        "aplicables": c_aplicables,
        "en_proceso": c_en_proceso,
        "aprobada": c_aprobada,
        "finalizada": c_finalizada,
        "no_aplica": c_no_aplica,
        "pct_en_proceso": round((c_en_proceso / c_aplicables * 100), 2) if c_aplicables else 0,
        "pct_aprobada": round((c_aprobada / c_aplicables * 100), 2) if c_aplicables else 0,
        "pct_finalizada": round((c_finalizada / c_aplicables * 100), 2) if c_aplicables else 0,
    }

    for carta in cartas_lista:
        es_dueno_carta = carta.responsable_id == request.user.id or carta.creado_por_id == request.user.id
        carta.es_dueno_ui = es_dueno_carta
        carta.puede_editar_ui = (
            puede_gestionar_cartas
            and (not carta.esta_bloqueada)
            and (not trimestre_cerrado_agenda)
            and (es_dueno_carta or es_delegado)
        )

    funcionarios_qs = User.objects.filter(is_active=True).select_related("perfil__delegacion").order_by("first_name", "username")
    if delegacion_usuario:
        funcionarios_qs = funcionarios_qs.filter(perfil__delegacion=delegacion_usuario)

    territorios_qs = Territorio.objects.filter(activo=True).select_related("delegacion")
    if delegacion_usuario:
        territorios_qs = territorios_qs.filter(delegacion=delegacion_usuario)

    funcionarios_reasignacion_qs = (
        User.objects.filter(is_active=True, groups__name="Funcionario")
        .select_related("perfil__delegacion")
        .order_by("first_name", "username")
        .distinct()
    )
    if delegacion_usuario:
        funcionarios_reasignacion_qs = funcionarios_reasignacion_qs.filter(perfil__delegacion=delegacion_usuario)

    tiene_filtros_activos = bool(
        filtro_func
        or filtro_estado
        or filtro_area
        or filtro_sector
        or (es_vista_global and filtro_deleg)
        or (fecha_desde_str and fecha_desde != inicio_periodo)
        or (fecha_hasta_str and fecha_hasta != fin_periodo)
    )

    return renderizar(
        request,
        "principal/agenda.html",
        {
            "pagina": "agenda",
            "tab_activo": tab_activo,
            "compromisos_reales": compromisos_reales,
            "cartas_reales": cartas_lista,
            "resumen_cartas": resumen_cartas,
            "total_seguimiento": total_seguimiento,
            "total_cartas": total_cartas_all,
            "total_vencidos": total_vencidos,
            "total_proximos_vencer": total_proximos_vencer,
            "funcionarios_filtro": funcionarios_qs,
            "funcionarios_reasignacion": funcionarios_reasignacion_qs,
            "territorios_filtro": territorios_qs,
            "territorios_tarea_propia": territorios_qs,
            "delegaciones_filtro": Delegacion.objects.filter(activa=True),
            "es_superusuario": es_vista_global,
            "es_vista_global": es_vista_global,
            "es_delegado": puede_resolver_tubo,
            "es_coordinador_tubo": es_coordinador and not puede_resolver_tubo,
            "fecha_desde": fecha_desde,
            "fecha_hasta": fecha_hasta,
            "filtro_func": filtro_func,
            "filtro_estado": filtro_estado,
            "filtro_area": filtro_area,
            "filtro_sector": filtro_sector,
            "filtro_deleg": filtro_deleg,
            "tiene_filtros_activos": tiene_filtros_activos,
            "puede_resolver_tubo": puede_resolver_tubo,
            "puede_reasignar_tubo": puede_resolver_tubo,
            "puede_gestionar_cartas": puede_gestionar_cartas,
            "organizaciones_activas": JuntaVecinos.objects.filter(activa=True).select_related("territorio").order_by("nombre"),
        },
    )


@requiere_roles("Funcionario", "Delegado")
@transaction.atomic
def crear_carta(request):
    """Registra una nueva carta en el Tubo de Cartas de Oficina de Partes."""
    if request.method != "POST":
        return redirect(f"{reverse('principal:agenda')}?tab=cartas")

    hoy = timezone.localdate()
    perfil = getattr(request.user, "perfil", None)
    puede_resolver = usuario_tiene_rol(request.user, "Delegado")
    delegacion_id = (request.POST.get("delegacion_id") or "").strip()

    if request.user.is_superuser and delegacion_id.isdigit():
        delegacion = Delegacion.objects.filter(pk=int(delegacion_id)).first()
    else:
        delegacion = perfil.delegacion if perfil else Delegacion.objects.first()

    if not delegacion:
        messages.error(request, "No se pudo determinar la delegación para registrar la carta.")
        return redirect(f"{reverse('principal:agenda')}?tab=cartas")

    remitente = (request.POST.get("remitente") or "").strip()
    actividad_tema = (request.POST.get("actividad_tema") or "").strip()
    if not (remitente and actividad_tema):
        messages.error(request, "Debes completar el remitente y la actividad o tema de la carta.")
        return redirect(f"{reverse('principal:agenda')}?tab=cartas")

    rut_raw = (request.POST.get("rut_remitente") or "").strip()
    rut_norm = normalizar_rut(rut_raw) if rut_raw else ""
    telefono = (request.POST.get("telefono") or "").strip()
    vecino_obj = obtener_o_actualizar_vecino(rut_norm, remitente, telefono) if rut_norm else None
    vincular_vecino_a_organizacion(vecino_obj, request.POST.get("junta_vecinos_id"))

    responsable_id = (request.POST.get("responsable_id") or "").strip()
    responsable = (
        User.objects.filter(pk=int(responsable_id), is_active=True).first()
        if responsable_id.isdigit()
        else request.user
    ) or request.user

    estado = (request.POST.get("estado") or "En proceso").strip()
    if estado not in {"En proceso", "Aprobada", "Finalizada", "No aplica"}:
        estado = "En proceso"
    if not puede_resolver and estado in ("Aprobada", "Finalizada"):
        estado = "En proceso"

    carta = CartaOficinaPartes.objects.create(
        numero_carta=(request.POST.get("numero_carta") or "").strip(),
        delegacion=delegacion,
        trimestre=obtener_trimestre_para_fecha(hoy),
        fecha_ingreso=hoy,
        para=(request.POST.get("para") or "Alcaldesa").strip(),
        vecino=vecino_obj,
        rut_remitente=rut_norm,
        remitente=remitente,
        telefono=telefono or (vecino_obj.telefono if vecino_obj else ""),
        actividad_tema=actividad_tema,
        fecha_actividad=(request.POST.get("fecha_actividad") or "").strip(),
        encargado_area=(request.POST.get("encargado_area") or "").strip(),
        responsable=responsable,
        estado=estado,
        pronuncia=(request.POST.get("pronuncia") or "No aplica").strip(),
        derivada_a=(request.POST.get("derivada_a") or "").strip(),
        observacion=(request.POST.get("observacion") or "").strip(),
        creado_por=request.user,
    )

    messages.success(request, f"Carta {carta.codigo} registrada en el Tubo de Cartas.")
    return redirect(f"{reverse('principal:agenda')}?tab=cartas")


@requiere_roles("Funcionario", "Delegado")
@transaction.atomic
def editar_carta(request):
    """Edita una carta existente validando delegación, propiedad e inmutabilidad."""
    if request.method != "POST":
        return redirect(f"{reverse('principal:agenda')}?tab=cartas")

    carta_id = request.POST.get("carta_id")
    carta = get_object_or_404(CartaOficinaPartes, pk=carta_id)

    perfil = getattr(request.user, "perfil", None)
    puede_resolver = usuario_tiene_rol(request.user, "Delegado")
    if perfil and not request.user.is_superuser and carta.delegacion_id != perfil.delegacion_id:
        raise PermissionDenied("No tienes permiso para modificar cartas de otra delegación.")

    es_dueno = carta.responsable_id == request.user.id or carta.creado_por_id == request.user.id
    if not (es_dueno or puede_resolver):
        raise PermissionDenied("Solo puedes modificar tus propias cartas en el Tubo.")

    if carta.esta_bloqueada:
        messages.error(request, f"La carta {carta.codigo} ya está {carta.estado} y no permite modificaciones.")
        return redirect(f"{reverse('principal:agenda')}?tab=cartas")

    nuevo_estado = (request.POST.get("estado") or carta.estado).strip()
    if nuevo_estado not in {"En proceso", "Aprobada", "Finalizada", "No aplica"}:
        nuevo_estado = carta.estado
    if not puede_resolver and nuevo_estado == "Aprobada":
        messages.error(request, "Solo un Delegado puede marcar una carta como Aprobada.")
        return redirect(f"{reverse('principal:agenda')}?tab=cartas")

    carta.numero_carta = (request.POST.get("numero_carta") or "").strip()
    carta.para = (request.POST.get("para") or carta.para).strip()
    carta.telefono = (request.POST.get("telefono") or "").strip()
    carta.actividad_tema = (request.POST.get("actividad_tema") or carta.actividad_tema).strip()
    carta.fecha_actividad = (request.POST.get("fecha_actividad") or "").strip()
    carta.encargado_area = (request.POST.get("encargado_area") or "").strip()
    carta.estado = nuevo_estado
    carta.pronuncia = (request.POST.get("pronuncia") or carta.pronuncia).strip()
    carta.derivada_a = (request.POST.get("derivada_a") or "").strip()
    carta.observacion = (request.POST.get("observacion") or "").strip()
    carta.save()

    messages.success(request, f"Carta {carta.codigo} actualizada correctamente.")
    return redirect(f"{reverse('principal:agenda')}?tab=cartas")


@requiere_roles("Funcionario", "Administrador")
@transaction.atomic
def evidencias(request):
    if request.method == "POST" and request.POST.get("accion") == "editar_evidencia":
        evidencia_id = request.POST.get("evidencia_id")
        evidencia = get_object_or_404(Evidencia, pk=evidencia_id)

        if evidencia.funcionario_id != request.user.id:
            raise PermissionDenied("Solo puedes modificar tus propias evidencias.")

        try:
            validar_registro_editable(evidencia.estado, f"La evidencia {evidencia.codigo}")
            validar_trimestre_abierto(
                trimestre=evidencia.trimestre,
                fecha_objetivo=evidencia.fecha_registro,
                contexto=f"la edición de la evidencia {evidencia.codigo}",
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("principal:evidencias")

        solicitud = (request.POST.get("solicitud") or "").strip()
        accion_txt = (request.POST.get("accion_realizada") or "").strip()
        rut_vecino = (request.POST.get("rut_vecino") or "").strip()
        contacto = (request.POST.get("contacto_nombre") or "").strip()
        telefono = (request.POST.get("contacto_telefono") or "").strip()
        subtipo_id = (request.POST.get("subtipo_atencion_id") or "").strip() or None
        nueva_foto = request.FILES.get("fotografia")

        if not (solicitud and accion_txt):
            messages.error(request, "La actividad y la acción realizada son obligatorias.")
            return redirect("principal:evidencias")

        if nueva_foto:
            try:
                _validar_archivo_subido(nueva_foto, {".jpg", ".jpeg", ".png"})
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
                return redirect("principal:evidencias")
            evidencia.fotografia = nueva_foto

        if rut_vecino:
            vecino_obj = obtener_o_actualizar_vecino(rut_vecino, contacto, telefono)
            evidencia.vecino = vecino_obj

        evidencia.solicitud = solicitud
        evidencia.accion = accion_txt
        evidencia.contacto_nombre = contacto or None
        evidencia.contacto_telefono = telefono or None
        evidencia.subtipo_atencion = (
            SubtipoAtencion.objects.filter(pk=subtipo_id, activo=True).first()
            if subtipo_id
            else None
        )
        evidencia.estado = "Pendiente"
        evidencia.save()

        messages.success(request, f"Evidencia {evidencia.codigo} corregida y reenviada a verificación.")
        return redirect("principal:evidencias")

    inicio_periodo, fin_periodo = _rango_periodo_activo(request)
    usuario_objetivo, ctx_buscador = _resolver_usuario_objetivo(request)

    mis_evidencias_qs = (
        Evidencia.objects.filter(
            funcionario=usuario_objetivo,
            fecha_registro__range=(inicio_periodo, fin_periodo),
        )
        .select_related("revisor", "subtipo_atencion__tipo_atencion", "vecino", "compromiso_vinculado")
        .order_by("-fecha_registro", "-id")
    )

    evidencias_list = []
    for e in mis_evidencias_qs:
        aprobada = es_registro_aprobado(e.estado)
        evidencias_list.append(
            {
                "obj": e,
                "aprobada": aprobada,
                "puede_editar": (not aprobada) and (e.funcionario_id == request.user.id),
                "puntaje": e.puntaje_valido,
                "motivos_sin_puntaje": motivos_sin_puntaje_evidencia(e),
                "observacion_final": e.observacion_revision or e.observacion or "",
            }
        )

    totales = len(evidencias_list)
    aprobadas = sum(1 for item in evidencias_list if item["aprobada"])
    pendientes = totales - aprobadas

    return renderizar(
        request,
        "principal/evidencias.html",
        {
            "pagina": "evidencias",
            "evidencias_reales": evidencias_list,
            "totales": totales,
            "aprobadas": aprobadas,
            "pendientes": pendientes,
            "subtipos_atencion": SubtipoAtencion.objects.filter(activo=True).select_related("tipo_atencion"),
            **ctx_buscador,
        },
    )

ESTADOS_SEMAFORO_VALIDOS = ("Óptimo", "En riesgo", "Crítico", "Sin iniciar")


def _normalizar_estado_semaforo(valor: str | None) -> str:
    limpio = (valor or "").strip().lower()
    mapa = {
        "óptimo": "Óptimo",
        "optimo": "Óptimo",
        "verde": "Óptimo",
        "en riesgo": "En riesgo",
        "ambar": "En riesgo",
        "ámbar": "En riesgo",
        "crítico": "Crítico",
        "critico": "Crítico",
        "rojo": "Crítico",
        "sin iniciar": "Sin iniciar",
    }
    return mapa.get(limpio, "")


@requiere_roles("Delegado", "Coordinador", "Administrador")
def equipo(request):
    inicio_periodo, fin_periodo = _rango_periodo_activo(request)
    es_admin = request.user.is_superuser or usuario_tiene_rol(request.user, "Administrador")
    es_coordinador = usuario_tiene_rol(request.user, "Coordinador")
    es_delegado = usuario_tiene_rol(request.user, "Delegado")
    es_vista_global = es_admin or es_coordinador
    puede_gestionar_equipo = es_delegado or es_admin
    perfil_actual = getattr(request.user, "perfil", None)

    delegacion_obj = None
    filtro_deleg = (request.GET.get("delegacion_id") or "").strip()
    if es_vista_global:
        if filtro_deleg.isdigit():
            delegacion_obj = Delegacion.objects.filter(pk=int(filtro_deleg), activa=True).first()
    elif perfil_actual and perfil_actual.delegacion_id:
        delegacion_obj = perfil_actual.delegacion

    if delegacion_obj:
        funcionarios_qs = _funcionarios_activos_queryset(delegacion_obj)
    elif es_vista_global:
        funcionarios_qs = _funcionarios_activos_queryset()
    else:
        funcionarios_qs = User.objects.none()

    resumen = calcular_resumen_equipo(
        funcionarios_qs=funcionarios_qs,
        inicio_periodo=inicio_periodo,
        fin_periodo=fin_periodo,
        delegacion=delegacion_obj,
    )

    filtro_func = (request.GET.get("funcionario_id") or "").strip()
    filtro_estado = _normalizar_estado_semaforo(request.GET.get("estado"))
    equipo_filtrado = list(resumen["equipo"])
    if filtro_func.isdigit():
        equipo_filtrado = [p for p in equipo_filtrado if p["id"] == int(filtro_func)]
    if filtro_estado:
        equipo_filtrado = [p for p in equipo_filtrado if p["estado"] == filtro_estado]
    resumen["equipo"] = equipo_filtrado

    trimestre_activo = resolver_trimestre_periodo(inicio_periodo, fin_periodo)
    trimestres_disponibles = Trimestre.objects.all().order_by("-fecha_inicio")

    ajustes_recientes_qs = AjusteDesempeno.objects.select_related(
        "funcionario", "trimestre", "registrado_por"
    ).order_by("-fecha_registro")
    ausencias_recientes_qs = Ausencia.objects.select_related(
        "funcionario", "trimestre", "registrado_por"
    ).order_by("-fecha_inicio")

    if delegacion_obj:
        ajustes_recientes_qs = ajustes_recientes_qs.filter(funcionario__perfil__delegacion=delegacion_obj)
        ausencias_recientes_qs = ausencias_recientes_qs.filter(funcionario__perfil__delegacion=delegacion_obj)
    elif not es_vista_global:
        ajustes_recientes_qs = ajustes_recientes_qs.none()
        ausencias_recientes_qs = ausencias_recientes_qs.none()

    tiene_filtros_activos = bool((es_vista_global and filtro_deleg) or filtro_func or filtro_estado)

    return renderizar(
        request,
        "principal/equipo.html",
        {
            "pagina": "equipo",
            **resumen,
            "es_admin_equipo": es_vista_global,
            "puede_gestionar_equipo": puede_gestionar_equipo,
            "delegaciones": Delegacion.objects.filter(activa=True),
            "delegacion_seleccionada": delegacion_obj,
            "filtro_deleg": str(delegacion_obj.id) if delegacion_obj else "",
            "filtro_func": filtro_func,
            "filtro_estado": filtro_estado,
            "tiene_filtros_activos": tiene_filtros_activos,
            "estados_semaforo": ESTADOS_SEMAFORO_VALIDOS,
            "funcionarios_delegacion": funcionarios_qs,
            "trimestre_activo": trimestre_activo,
            "trimestres_disponibles": trimestres_disponibles,
            "ajustes_recientes": ajustes_recientes_qs[:8],
            "ausencias_recientes": ausencias_recientes_qs[:8],
        },
    )


@requiere_roles("Delegado")
@transaction.atomic
def verificacion(request):
    perfil_del = getattr(request.user, "perfil", None)
    delegacion_del_id = perfil_del.delegacion_id if (perfil_del and not request.user.is_superuser) else None

    if request.method == "POST":
        tipo_registro = (request.POST.get("tipo_registro") or "evidencia").strip()
        registro_id = (request.POST.get("registro_id") or "").strip()
        codigo_evi = (request.POST.get("codigo") or "").strip()
        nuevo_estado_raw = request.POST.get("nuevo_estado")
        observacion_txt = (request.POST.get("observacion") or "").strip()

        try:
            nuevo_estado = validar_estado_verificacion(nuevo_estado_raw)
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("principal:verificacion")

        if nuevo_estado in ("Rechazada", "Solicitud de más antecedentes") and not observacion_txt:
            messages.error(request, "Debes indicar una observación para rechazar o solicitar más antecedentes.")
            return redirect("principal:verificacion")

        if tipo_registro == "social":
            gestion = get_object_or_404(
                GestionSocial.objects.select_related("caso__funcionario__perfil", "compromiso_derivado"),
                pk=registro_id,
            )
            if not request.user.is_superuser:
                p_fun = getattr(gestion.caso.funcionario, "perfil", None)
                deleg_caso_id = gestion.caso.delegacion_id or (p_fun.delegacion_id if p_fun else None)
                if not (delegacion_del_id and deleg_caso_id == delegacion_del_id):
                    raise PermissionDenied("Solo puedes verificar gestiones sociales de tu propia delegación.")
            try:
                validar_registro_editable(gestion.validacion, f"La gestión social #{gestion.id}")
                validar_trimestre_abierto(
                    fecha_objetivo=(gestion.fecha_ejecucion or gestion.fecha_registro.date()),
                    contexto=f"la verificación de la gestión social #{gestion.id}",
                )
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
                return redirect("principal:verificacion")

            estado_anterior = gestion.validacion
            gestion.validacion = nuevo_estado
            gestion.revisor = request.user
            gestion.fecha_revision = timezone.now()
            gestion.observacion_revision = observacion_txt
            gestion.save(update_fields=["validacion", "revisor", "fecha_revision", "observacion_revision"])

            registrar_auditoria(
                usuario=request.user,
                accion="VALIDACION",
                entidad="GestionSocial",
                objeto_id=gestion.evidencia_codigo or gestion.id,
                valor_anterior={"validacion": estado_anterior},
                valor_nuevo={"validacion": nuevo_estado},
                observacion=observacion_txt,
            )

            if es_registro_aprobado(nuevo_estado) and gestion.compromiso_derivado:
                etiqueta_soc = gestion.evidencia_codigo or f"#{gestion.id}"
                _sincronizar_compromiso_por_aprobacion(
                    compromiso=gestion.compromiso_derivado,
                    actor=request.user,
                    origen_label=f"Gestión Social {etiqueta_soc}",
                    observacion=observacion_txt,
                    fecha_revision=gestion.fecha_revision,
                )

            messages.success(
                request,
                f"Gestión social de {gestion.caso.rut} actualizada a '{nuevo_estado}'.",
            )
            return redirect("principal:verificacion")

        evidencia_qs = Evidencia.objects.select_related("compromiso_vinculado", "funcionario__perfil")
        if registro_id.isdigit():
            evidencia = get_object_or_404(evidencia_qs, pk=int(registro_id))
        else:
            evidencia = get_object_or_404(evidencia_qs, codigo=codigo_evi)

        if not request.user.is_superuser:
            p_fun = getattr(evidencia.funcionario, "perfil", None)
            if not (delegacion_del_id and p_fun and p_fun.delegacion_id == delegacion_del_id):
                raise PermissionDenied("Solo puedes verificar evidencias de tu propia delegación.")

        try:
            validar_registro_editable(evidencia.estado, f"La evidencia {evidencia.codigo}")
            validar_trimestre_abierto(
                trimestre=evidencia.trimestre,
                fecha_objetivo=evidencia.fecha_registro,
                contexto=f"la verificación de la evidencia {evidencia.codigo}",
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("principal:verificacion")

        estado_anterior = evidencia.estado
        evidencia.estado = nuevo_estado
        evidencia.revisor = request.user
        evidencia.fecha_revision = timezone.now()
        evidencia.observacion_revision = observacion_txt
        evidencia.observacion = observacion_txt
        evidencia.save(
            update_fields=["estado", "revisor", "fecha_revision", "observacion_revision", "observacion"]
        )

        registrar_auditoria(
            usuario=request.user,
            accion="VALIDACION",
            entidad="Evidencia",
            objeto_id=evidencia.codigo,
            valor_anterior={"estado": estado_anterior},
            valor_nuevo={"estado": nuevo_estado},
            observacion=observacion_txt,
        )

        if es_registro_aprobado(nuevo_estado) and evidencia.compromiso_vinculado:
            _sincronizar_compromiso_por_aprobacion(
                compromiso=evidencia.compromiso_vinculado,
                actor=request.user,
                origen_label=f"Evidencia {evidencia.codigo}",
                observacion=observacion_txt,
                fecha_revision=evidencia.fecha_revision,
            )

        messages.success(request, f"Evidencia {evidencia.codigo} dictaminada como '{nuevo_estado}'.")
        return redirect("principal:verificacion")

    evidencias_qs = (
        Evidencia.objects.filter(
            estado__in=["Pendiente", "En revisión", "Solicitud de más antecedentes"]
        )
        .select_related("funcionario__perfil", "subtipo_atencion__tipo_atencion", "vecino", "compromiso_vinculado")
        .order_by("-fecha_registro", "-id")
    )
    gestiones_qs = (
        GestionSocial.objects.filter(
            validacion__in=["Pendiente", "Solicitud de más antecedentes"]
        )
        .select_related("caso__funcionario__perfil", "subtipo_atencion__tipo_atencion", "compromiso_derivado")
        .order_by("-fecha_registro")
    )

    if delegacion_del_id:
        evidencias_qs = evidencias_qs.filter(
            funcionario__perfil__delegacion_id=delegacion_del_id
        ).distinct()
        gestiones_qs = gestiones_qs.filter(
            Q(caso__delegacion_id=delegacion_del_id)
            | Q(caso__funcionario__perfil__delegacion_id=delegacion_del_id)
        ).distinct()
    elif not request.user.is_superuser:
        evidencias_qs = evidencias_qs.none()
        gestiones_qs = gestiones_qs.none()

    registros = []
    for e in evidencias_qs:
        contacto_nom = e.contacto_nombre or (e.vecino.nombre_completo if e.vecino else "")
        contacto_tel = e.contacto_telefono or (e.vecino.telefono if e.vecino else "")
        registros.append(
            {
                "tipo": "evidencia",
                "tipo_etiqueta": "Actividad",
                "id": e.id,
                "codigo": e.codigo,
                "titulo": e.solicitud,
                "accion": e.accion,
                "fecha": e.fecha_registro,
                "autor": e.funcionario.get_full_name().strip() or e.funcionario.username,
                "estado": e.estado,
                "grupo_tab": "antecedentes" if e.estado == "Solicitud de más antecedentes" else "nuevas",
                "subtipo": str(e.subtipo_atencion) if e.subtipo_atencion else e.item_medir,
                "contacto": f"{contacto_nom or 'Sin nombre'} / {contacto_tel or 'Sin teléfono'}",
                "observacion_previa": e.observacion_revision or e.observacion or "",
                "tiene_archivo": bool(e.fotografia),
                "archivo_url": reverse_lazy("principal:descargar_evidencia", args=[e.id]) if e.fotografia else "",
                "es_imagen": True,
                "motivos_sin_puntaje": motivos_sin_puntaje_evidencia(e),
            }
        )

    for g in gestiones_qs:
        archivo_nombre = g.imagen_verificacion.name.lower() if g.imagen_verificacion else ""
        registros.append(
            {
                "tipo": "social",
                "tipo_etiqueta": "Área Social",
                "id": g.id,
                "codigo": g.evidencia_codigo or f"{g.caso.codigo}-G{g.id}",
                "titulo": f"{g.sub_atencion} — {g.caso.usuario_nombre} ({g.caso.rut})",
                "accion": f"{g.accion_realizada}: {g.detalle_accion}",
                "fecha": g.fecha_ejecucion or g.fecha_registro.date(),
                "autor": g.caso.funcionario.get_full_name().strip() or g.caso.funcionario.username,
                "estado": g.validacion,
                "grupo_tab": "antecedentes" if g.validacion == "Solicitud de más antecedentes" else "nuevas",
                "subtipo": str(g.subtipo_atencion) if g.subtipo_atencion else g.sub_atencion,
                "contacto": f"{g.caso.usuario_nombre or 'Sin nombre'} / {g.caso.telefono or 'Sin teléfono'}",
                "observacion_previa": g.observacion_revision or "",
                "tiene_archivo": bool(g.imagen_verificacion),
                "archivo_url": reverse_lazy("principal:descargar_evidencia_social", args=[g.id])
                if g.imagen_verificacion
                else "",
                "es_imagen": archivo_nombre.endswith((".jpg", ".jpeg", ".png", ".webp")),
                "motivos_sin_puntaje": motivos_sin_puntaje_gestion(g),
            }
        )

    total_nuevas = sum(1 for r in registros if r["grupo_tab"] == "nuevas")
    total_antecedentes = sum(1 for r in registros if r["grupo_tab"] == "antecedentes")

    return renderizar(
        request,
        "principal/verificacion.html",
        {
            "pagina": "verificacion",
            "registros": registros,
            "total_pendientes": len(registros),
            "total_nuevas": total_nuevas,
            "total_antecedentes": total_antecedentes,
        },
    )

@requiere_roles("Administrador")
def administracion(request):
    if request.method == "POST":
        if "crear_meta" in request.POST:
            meta_nueva = Meta.objects.create(
                nombre=(request.POST.get("nombre") or "").strip(),
                valor_objetivo=request.POST.get("valor_objetivo"),
                ponderacion=request.POST.get("ponderacion"),
            )
            registrar_auditoria(
                usuario=request.user,
                accion="CREACION",
                entidad="Meta",
                objeto_id=meta_nueva.id,
                valor_nuevo={
                    "nombre": meta_nueva.nombre,
                    "valor_objetivo": meta_nueva.valor_objetivo,
                    "ponderacion": meta_nueva.ponderacion,
                },
                observacion="Creación de meta en administración.",
            )
            messages.success(request, "Meta creada correctamente.")
        elif "editar_meta" in request.POST:
            meta = get_object_or_404(Meta, id=request.POST.get("meta_id"))
            anterior = {
                "nombre": meta.nombre,
                "valor_objetivo": meta.valor_objetivo,
                "ponderacion": meta.ponderacion,
            }
            meta.nombre = (request.POST.get("nombre") or "").strip()
            meta.valor_objetivo = request.POST.get("valor_objetivo")
            meta.ponderacion = request.POST.get("ponderacion")
            meta.save()
            registrar_auditoria(
                usuario=request.user,
                accion="EDICION",
                entidad="Meta",
                objeto_id=meta.id,
                valor_anterior=anterior,
                valor_nuevo={
                    "nombre": meta.nombre,
                    "valor_objetivo": meta.valor_objetivo,
                    "ponderacion": meta.ponderacion,
                },
                observacion="Edición de meta en administración.",
            )
            messages.success(request, "Meta actualizada correctamente.")
        elif "eliminar_meta" in request.POST:
            meta = Meta.objects.filter(id=request.POST.get("meta_id")).first()
            if meta:
                anterior = {
                    "nombre": meta.nombre,
                    "valor_objetivo": meta.valor_objetivo,
                    "ponderacion": meta.ponderacion,
                }
                meta_id = meta.id
                meta.delete()
                registrar_auditoria(
                    usuario=request.user,
                    accion="ELIMINACION",
                    entidad="Meta",
                    objeto_id=meta_id,
                    valor_anterior=anterior,
                    observacion="Eliminación de meta en administración.",
                )
            messages.success(request, "Meta eliminada correctamente.")
        return redirect("principal:administracion")

    tab_activo = request.GET.get("tab", "usuarios")
    if tab_activo not in ("usuarios", "metas", "catalogos", "periodos"):
        tab_activo = "usuarios"

    usuarios = (
        User.objects.select_related("perfil__delegacion", "perfil__cargo")
        .prefetch_related("groups")
        .all()
        .order_by("-is_active", "first_name", "username")
    )
    cargos = Cargo.objects.all().order_by("nombre")
    catalogo_metas = CatalogoMeta.objects.select_related("cargo_sugerido").all().order_by("codigo")
    asignaciones_meta = (
        AsignacionMeta.objects.select_related("funcionario", "trimestre", "catalogo_meta")
        .all()
        .order_by("-trimestre__fecha_inicio", "funcionario__first_name", "catalogo_meta__codigo")
    )
    trimestres = list(Trimestre.objects.all().order_by("-fecha_inicio"))
    for t in trimestres:
        t.dias_habiles_calculados = contar_dias_habiles(t.fecha_inicio, t.fecha_termino)
        if not t.cerrado:
            ev_p, soc_p = _contar_pendientes_trimestre(t)
            t.evidencias_pendientes = ev_p
            t.gestiones_pendientes = soc_p
            t.total_pendientes_cierre = ev_p + soc_p
        else:
            t.evidencias_pendientes = 0
            t.gestiones_pendientes = 0
            t.total_pendientes_cierre = 0
    metas_reales = Meta.objects.all().order_by("-id")

    tarjetas_catalogos = [
        {"slug": "delegaciones", "nombre": "Delegaciones Municipales", "desc": "Unidades territoriales de la comuna", "total": Delegacion.objects.count()},
        {"slug": "territorios", "nombre": "Territorios / Sectores", "desc": "Sectores asociados a cada delegación", "total": Territorio.objects.count()},
        {"slug": "vecinos", "nombre": "Vecinos", "desc": "Ciudadanos, RUT y datos de contacto", "total": Vecino.objects.count()},
        {"slug": "hitos", "nombre": "Hitos Territoriales", "desc": "Hitos comprometidos y sus responsables", "total": Hito.objects.count()},
        {"slug": "tipos-atencion", "nombre": "Tipos de Atención", "desc": "Categorías principales (Territorial / Social)", "total": TipoAtencion.objects.count()},
        {"slug": "subtipos-atencion", "nombre": "Subtipos de Atención", "desc": "Incluye marca de coordinación sin puntaje", "total": SubtipoAtencion.objects.count()},
        {"slug": "roles", "nombre": "Roles del Sistema", "desc": "Perfiles de autorización y control de acceso", "total": Group.objects.count()},
    ]

    return renderizar(
        request,
        "principal/administracion.html",
        {
            "pagina": "administracion",
            "tab_activo": tab_activo,
            "usuarios": usuarios,
            "cargos": cargos,
            "catalogo_metas": catalogo_metas,
            "asignaciones_meta": asignaciones_meta,
            "trimestres": trimestres,
            "metas_reales": metas_reales,
            "tarjetas_catalogos": tarjetas_catalogos,
            "total_organizaciones": JuntaVecinos.objects.count(),
            "total_tipos_org": TipoOrganizacion.objects.count(),
            "total_auditoria": RegistroAuditoria.objects.count(),
        },
    )


def _snapshot_usuario(u: User) -> dict:
    perfil = getattr(u, "perfil", None)
    return {
        "username": u.username,
        "email": u.email,
        "is_active": u.is_active,
        "roles": list(u.groups.values_list("name", flat=True)),
        "delegacion": perfil.delegacion.nombre if (perfil and perfil.delegacion) else None,
        "cargo": perfil.cargo.nombre if (perfil and perfil.cargo) else None,
    }


@requiere_roles("Administrador")
def listar_usuarios(request):
    """Muestra el catálogo de usuarios sin usar Django Admin."""
    usuarios = User.objects.select_related('perfil__delegacion', 'perfil__cargo').prefetch_related('groups').all().order_by('-is_active', 'first_name')
    return renderizar(request, "principal/crud_usuarios_lista.html", {"usuarios": usuarios, "pagina": "administracion"})

@requiere_roles("Administrador")
@transaction.atomic
def crear_usuario(request):
    """Crea un usuario, asigna rol y perfil en una sola transacción atómica."""
    if request.method == "POST":
        form = UsuarioCRUDForm(request.POST)
        if form.is_valid():
            usuario_creado = form.save()
            registrar_auditoria(
                usuario=request.user,
                accion="CREACION",
                entidad="Usuario",
                objeto_id=usuario_creado.username,
                valor_nuevo=_snapshot_usuario(usuario_creado),
                observacion="Alta de usuario desde administración.",
            )
            return redirect("principal:listar_usuarios")
    else:
        form = UsuarioCRUDForm()
    
    return renderizar(
        request,
        "principal/crud_usuarios_form.html",
        {
            "form": form,
            "accion": "Crear",
            "pagina": "administracion",
            "cargos_por_rol": form.mapa_cargos_por_rol(),
        },
    )

@requiere_roles("Administrador")
@transaction.atomic
def editar_usuario(request, usuario_id):
    """Modifica datos, grupo o delegación de un usuario existente."""
    usuario = get_object_or_404(User.objects.select_related("perfil__delegacion", "perfil__cargo"), id=usuario_id)
    
    
    datos_iniciales = {}
    if hasattr(usuario, 'perfil'):
        datos_iniciales['delegacion'] = usuario.perfil.delegacion
        datos_iniciales['cargo'] = usuario.perfil.cargo
    if usuario.groups.exists():
        datos_iniciales['grupo'] = usuario.groups.first()

    if request.method == "POST":
        snapshot_prev = _snapshot_usuario(usuario)
        form = UsuarioCRUDForm(request.POST, instance=usuario)
        if form.is_valid():
            usuario_editado = form.save()
            snapshot_new = _snapshot_usuario(usuario_editado)
            accion_aud = "CAMBIO_ROL" if snapshot_prev["roles"] != snapshot_new["roles"] else "EDICION"
            registrar_auditoria(
                usuario=request.user,
                accion=accion_aud,
                entidad="Usuario",
                objeto_id=usuario_editado.username,
                valor_anterior=snapshot_prev,
                valor_nuevo=snapshot_new,
                observacion="Actualización de usuario y/o rol.",
            )
            return redirect("principal:listar_usuarios")
    else:
        form = UsuarioCRUDForm(instance=usuario, initial=datos_iniciales)

    return renderizar(
        request,
        "principal/crud_usuarios_form.html",
        {
            "form": form,
            "accion": "Editar",
            "pagina": "administracion",
            "cargos_por_rol": form.mapa_cargos_por_rol(),
        },
    )

@requiere_roles("Administrador")
def desactivar_usuario(request, usuario_id):
    """Soft Delete: Desactiva al usuario para no perder registros históricos (HU-26)."""
    usuario = get_object_or_404(User, id=usuario_id)
    
    if usuario != request.user and usuario.is_active:
        snapshot_prev = _snapshot_usuario(usuario)
        usuario.is_active = False
        usuario.save()
        registrar_auditoria(
            usuario=request.user,
            accion="BAJA_LOGICA",
            entidad="Usuario",
            objeto_id=usuario.username,
            valor_anterior=snapshot_prev,
            valor_nuevo=_snapshot_usuario(usuario),
            observacion="Desactivación lógica de usuario.",
        )
    return redirect("principal:listar_usuarios")



@requiere_roles("Funcionario", "Delegado", "Coordinador", "Administrador")
def panel(request):
    inicio_periodo, fin_periodo = _rango_periodo_activo(request)
    usuario_objetivo, ctx_buscador = _resolver_usuario_objetivo(request)
    resumen = calcular_resumen_funcionario(usuario_objetivo, inicio_periodo, fin_periodo)

    trimestre_panel = resumen.get("trimestre_obj")
    if trimestre_panel:
        tiene_asignaciones_activas = AsignacionMeta.objects.filter(
            funcionario=usuario_objetivo,
            trimestre=trimestre_panel,
            catalogo_meta__activa=True,
        ).exists()
    else:
        tiene_asignaciones_activas = AsignacionMeta.objects.filter(
            funcionario=usuario_objetivo,
            catalogo_meta__activa=True,
        ).exists()
    sin_metas_individuales = not tiene_asignaciones_activas

    if usuario_tiene_rol(request.user, "Administrador"):
        modulo_principal_url = reverse("principal:administracion")
        modulo_principal_label = "Ir a Administración"
    elif usuario_tiene_rol(request.user, "Coordinador"):
        modulo_principal_url = reverse("principal:coordinacion")
        modulo_principal_label = "Ir a Coordinación"
    elif usuario_tiene_rol(request.user, "Delegado"):
        modulo_principal_url = reverse("principal:equipo")
        modulo_principal_label = "Ir a Resumen de Equipo"
    else:
        if usuario_es_area_social(request.user):
            modulo_principal_url = reverse("principal:area_social")
            modulo_principal_label = "Ir a Área Social"
        else:
            modulo_principal_url = reverse("principal:actividades")
            modulo_principal_label = "Ir a Registrar Actividades"

    puede_crear_tarea_propia = usuario_tiene_rol(request.user, "Funcionario") and (
        not ctx_buscador["viendo_otro_usuario"]
    )
    perfil_panel = getattr(request.user, "perfil", None)
    territorios_tarea_propia = Territorio.objects.filter(activo=True).order_by("nombre")
    if perfil_panel and perfil_panel.delegacion_id:
        territorios_tarea_propia = territorios_tarea_propia.filter(
            delegacion_id=perfil_panel.delegacion_id
        )

    return renderizar(
        request,
        "principal/panel.html",
        {
            "pagina": "panel",
            **resumen,
            **ctx_buscador,
            "sin_metas_individuales": sin_metas_individuales,
            "modulo_principal_url": modulo_principal_url,
            "modulo_principal_label": modulo_principal_label,
            "puede_crear_tarea_propia": puede_crear_tarea_propia,
            "territorios_tarea_propia": territorios_tarea_propia,
        },
    )


@requiere_roles("Funcionario")
@transaction.atomic
def crear_tarea_propia(request):
    """Permite al Funcionario crear una tarea autogestionada únicamente para sí mismo (sin puntaje)."""
    if request.method != "POST":
        return redirect("principal:panel")

    next_target = (request.POST.get("next") or "").strip()
    destino_redirect = "principal:agenda" if next_target == "agenda" else "principal:panel"

    for campo_usuario in ("funcionario_id", "responsable_id"):
        uid_raw = (request.POST.get(campo_usuario) or "").strip()
        if uid_raw:
            if not uid_raw.isdigit() or int(uid_raw) != request.user.id:
                raise PermissionDenied(
                    "Solo puedes crear tareas autogestionadas para ti mismo."
                )

    hoy = timezone.localdate()
    inicio_p, fin_p = _rango_periodo_activo(request)
    trimestre_activo = resolver_trimestre_periodo(inicio_p, fin_p)
    try:
        validar_trimestre_abierto(
            trimestre=trimestre_activo,
            fecha_objetivo=hoy,
            contexto="la creación de tareas autogestionadas",
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect(destino_redirect)

    titulo = (request.POST.get("titulo") or "").strip()
    descripcion = (request.POST.get("descripcion") or "").strip()
    prioridad = (request.POST.get("prioridad") or "Media").strip()
    fecha_limite_str = (request.POST.get("fecha_limite") or "").strip()
    territorio_id = (request.POST.get("territorio_id") or "").strip()

    if prioridad not in {"Baja", "Media", "Alta", "Urgente"}:
        prioridad = "Media"

    if not titulo:
        messages.error(request, "Debes ingresar el título de tu tarea propia.")
        return redirect(destino_redirect)

    if not fecha_limite_str:
        messages.error(request, "Debes indicar la fecha límite de tu tarea propia.")
        return redirect(destino_redirect)

    try:
        fecha_limite = date.fromisoformat(fecha_limite_str)
    except ValueError:
        messages.error(request, "La fecha límite no tiene un formato válido.")
        return redirect(destino_redirect)

    try:
        validar_trimestre_abierto(
            fecha_objetivo=fecha_limite,
            contexto="la creación de tareas autogestionadas",
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect(destino_redirect)

    perfil_actual = getattr(request.user, "perfil", None)
    delegacion = (
        (perfil_actual.delegacion if perfil_actual and perfil_actual.delegacion else None)
        or Delegacion.objects.first()
    )
    if delegacion is None:
        delegacion = Delegacion.objects.create(nombre="Casa Central")

    sector = None
    if territorio_id.isdigit():
        sector_qs = Territorio.objects.filter(pk=int(territorio_id), activo=True)
        if perfil_actual and perfil_actual.delegacion_id:
            sector_qs = sector_qs.filter(delegacion_id=perfil_actual.delegacion_id)
        sector = sector_qs.first()

    dias = (fecha_limite - hoy).days
    if dias > 0:
        plazo_txt = f"{dias} días"
    elif dias == 0:
        plazo_txt = "Hoy"
    else:
        plazo_txt = f"Vencido ({abs(dias)} días)"

    codigo = f"AUTO-{hoy.strftime('%Y%m')}-{uuid.uuid4().hex[:5].upper()}"
    solicitante = (request.user.get_full_name().strip() or request.user.get_username())[:150]
    trimestre_obj = trimestre_activo or obtener_trimestre_para_fecha(hoy)

    compromiso = Compromiso.objects.create(
        codigo=codigo,
        titulo=titulo[:255],
        descripcion=descripcion,
        territorio=delegacion,
        sector=sector,
        responsable=request.user,
        creado_por=request.user,
        trimestre=trimestre_obj,
        estado="Pendiente",
        prioridad=prioridad,
        area=AREA_TAREA_AUTOGESTIONADA,
        solicitante=solicitante,
        fecha=hoy,
        plazo=plazo_txt,
        fecha_limite=fecha_limite,
    )
    registrar_auditoria(
        usuario=request.user,
        accion="CREACION",
        entidad="Compromiso",
        objeto_id=compromiso.codigo,
        valor_nuevo={
            "area": AREA_TAREA_AUTOGESTIONADA,
            "responsable": request.user.username,
            "sin_puntaje": True,
        },
        observacion="Tarea autogestionada creada por el funcionario (sin puntaje).",
    )
    messages.success(
        request,
        f"Tarea autogestionada {codigo} creada para tu seguimiento (sin puntaje).",
    )
    return redirect(destino_redirect)


def _derivar_caso_a_agenda(request, caso, fecha_prog):
    """Helper interno para derivar una gestión social a la Agenda Colectiva (Tubo)."""
    if not usuario_es_area_social(request.user):
        raise PermissionDenied(
            "Solo usuarios con rol Funcionario y cargo de Área Social pueden derivar casos sociales."
        )
    perfil = getattr(request.user, "perfil", None)
    delegacion = (
        caso.delegacion
        or (perfil.delegacion if perfil and perfil.delegacion else None)
        or Delegacion.objects.first()
    )
    if not delegacion:
        return None

    hoy = timezone.localdate()
    fecha_lim = None
    if fecha_prog:
        try:
            fecha_lim = date.fromisoformat(str(fecha_prog))
        except ValueError:
            fecha_lim = None

    codigo_com = f"COM-SOC-{uuid.uuid4().hex[:4].upper()}"
    return Compromiso.objects.create(
        codigo=codigo_com,
        titulo=f"Derivación Social: {caso.usuario_nombre}",
        territorio=delegacion,
        vecino=caso.vecino,
        responsable=request.user,
        creado_por=request.user,
        trimestre=obtener_trimestre_para_fecha(hoy),
        area="Área Social",
        solicitante=caso.usuario_nombre,
        fecha=hoy,
        plazo="Por definir" if not fecha_prog else str(fecha_prog),
        fecha_limite=fecha_lim,
    )


@requiere_roles("Funcionario", "Delegado")
def area_social(request):
    """Renderiza la lista de casos sociales con su historial independiente de gestiones."""
    es_funcionario_social = usuario_es_area_social(request.user)
    es_delegado = usuario_tiene_rol(request.user, "Delegado")
    if not (es_funcionario_social or es_delegado):
        raise PermissionDenied(
            "Solo funcionarios de Área Social o Delegados en supervisión pueden acceder a Casos Sociales."
        )

    hoy = timezone.localdate()
    inicio_periodo_soc, fin_periodo_soc = _rango_periodo_activo(request)
    trimestre_sel_soc = resolver_trimestre_periodo(inicio_periodo_soc, fin_periodo_soc)
    trimestre_cerrado_soc = bool(trimestre_sel_soc and trimestre_sel_soc.cerrado)
    es_admin = request.user.is_superuser
    perfil_actual = getattr(request.user, "perfil", None)
    casos_qs = CasoSocial.objects.prefetch_related("gestiones__subtipo_atencion").all()
    if es_delegado and not es_admin:
        if perfil_actual and perfil_actual.delegacion_id:
            casos_qs = casos_qs.filter(
                Q(delegacion_id=perfil_actual.delegacion_id)
                | Q(funcionario__perfil__delegacion_id=perfil_actual.delegacion_id)
            )
        else:
            casos_qs = casos_qs.none()

    filtro_fecha = (request.GET.get("filtro_fecha") or "").strip()
    filtro_tipo = (request.GET.get("filtro_tipo") or "").strip()
    busqueda = (request.GET.get("q") or "").strip()

    if filtro_fecha and "-" in filtro_fecha:
        try:
            anio_str, mes_str = filtro_fecha.split("-")
            casos_qs = casos_qs.filter(fecha_ingreso__year=int(anio_str), fecha_ingreso__month=int(mes_str))
        except ValueError:
            pass

    if filtro_tipo:
        casos_qs = casos_qs.filter(gestiones__sub_atencion__icontains=filtro_tipo).distinct()

    if busqueda:
        casos_qs = casos_qs.filter(
            Q(rut__icontains=busqueda) | Q(usuario_nombre__icontains=busqueda) | Q(codigo__icontains=busqueda)
        )

    casos_calculados = []
    for caso in casos_qs:
        gestiones = list(caso.gestiones.all())
        ultima_gestion = gestiones[-1] if gestiones else None
        tipo_atencion = ultima_gestion.sub_atencion if ultima_gestion else "Sin gestión"
        es_dueno = caso.funcionario_id == request.user.id

        gestiones_detalle = []
        for idx, g in enumerate(gestiones, start=1):
            esta_aprobada = es_registro_aprobado(g.validacion)
            gestiones_detalle.append(
                {
                    "numero": idx,
                    "id": g.id,
                    "sub_atencion": g.sub_atencion,
                    "subtipo_atencion_id": g.subtipo_atencion_id,
                    "subtipo_etiqueta": str(g.subtipo_atencion) if g.subtipo_atencion else "",
                    "accion_realizada": g.accion_realizada,
                    "fecha_programada": g.fecha_programada,
                    "fecha_ejecucion": g.fecha_ejecucion,
                    "detalle_accion": g.detalle_accion,
                    "evidencia_codigo": g.evidencia_codigo or "",
                    "tiene_archivo": bool(g.imagen_verificacion),
                    "validacion": g.validacion,
                    "observacion_revision": g.observacion_revision,
                    "requiere_terreno": g.requiere_terreno,
                    "derivar_agenda": g.derivar_agenda,
                    "fecha_registro": g.fecha_registro,
                    "esta_aprobada": esta_aprobada,
                    # Regla estricta: solo el Funcionario de Área Social dueño puede editar gestiones no aprobadas
                    "puede_editar": (
                        es_funcionario_social
                        and es_dueno
                        and (not esta_aprobada)
                        and (not trimestre_cerrado_soc)
                    ),
                    "motivos_sin_puntaje": motivos_sin_puntaje_gestion(g),
                }
            )

        puede_editar_caso = es_funcionario_social and es_dueno and (not trimestre_cerrado_soc)
        casos_calculados.append(
            {
                "id": caso.id,
                "codigo": caso.codigo or "",
                "rut": caso.rut,
                "usuario_nombre": caso.usuario_nombre,
                "telefono": caso.telefono or "",
                "fecha_ingreso": caso.fecha_ingreso,
                "tipo_atencion": tipo_atencion,
                "gestiones_realizadas": len(gestiones),
                "gestiones_maximas": 3,
                "puede_agregar_gestion": puede_editar_caso and len(gestiones) < 3,
                "siguiente_numero": len(gestiones) + 1,
                "gestiones": gestiones_detalle,
                "puede_editar_ciudadano": puede_editar_caso,
            }
        )

    subtipos_sociales = SubtipoAtencion.objects.filter(activo=True).select_related("tipo_atencion")

    return renderizar(
        request,
        "principal/area_social.html",
        {
            "pagina": "area_social",
            "casos": casos_calculados,
            "es_delegado": es_delegado,
            "puede_gestionar_social": es_funcionario_social,
            "filtro_fecha": filtro_fecha,
            "filtro_tipo": filtro_tipo,
            "busqueda": busqueda,
            "subtipos_sociales": subtipos_sociales,
            "actividades_hoy": contar_actividades_del_dia(request.user, hoy),
            "limite_diario": LIMITE_DIARIO_ACTIVIDADES,
            "fecha_minima_semana": fecha_minima_semana_abierta(hoy),
            "organizaciones_activas": JuntaVecinos.objects.filter(activa=True).select_related("territorio").order_by("nombre"),
        },
    )


@requiere_area_social
@transaction.atomic
def crear_caso_social(request):
    """Crea un Caso Nuevo y su primera Gestión (exclusivo para Funcionarios de Área Social)."""
    if request.method == "POST":
        hoy = timezone.localdate()
        rut_raw = (request.POST.get("rut") or "").strip()
        rut_norm = normalizar_rut(rut_raw)
        nombre = (request.POST.get("usuario_nombre") or "").strip()
        telefono = (request.POST.get("telefono") or "").strip()
        fecha_ejec_str = (request.POST.get("fecha_ejecucion") or "").strip()
        archivo = request.FILES.get("imagen_verificacion")

        try:
            fecha_ejec = date.fromisoformat(fecha_ejec_str) if fecha_ejec_str else hoy
        except ValueError:
            messages.error(request, "La fecha de ejecución no tiene un formato válido.")
            return redirect("principal:area_social")

        try:
            validar_semana_abierta(fecha_ejec, hoy=hoy)
            validar_limite_diario(request.user, fecha_ejec)
            _validar_archivo_subido(archivo, {".jpg", ".jpeg", ".png", ".pdf"})
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("principal:area_social")

        perfil = getattr(request.user, "perfil", None)
        vecino_obj = obtener_o_actualizar_vecino(rut_norm, nombre, telefono)
        vincular_vecino_a_organizacion(vecino_obj, request.POST.get("junta_vecinos_id"))

        caso, creado = CasoSocial.objects.get_or_create(
            rut=rut_norm,
            defaults={
                "vecino": vecino_obj,
                "delegacion": perfil.delegacion if perfil else None,
                "usuario_nombre": nombre or (vecino_obj.nombre_completo if vecino_obj else ""),
                "telefono": telefono or (vecino_obj.telefono if vecino_obj else ""),
                "funcionario": request.user,
            },
        )
        if not creado and vecino_obj and not caso.vecino_id:
            caso.vecino = vecino_obj
            caso.save(update_fields=["vecino"])

        if caso.gestiones.count() >= 3:
            messages.error(request, "Este RUT ya alcanzó el máximo de 3 gestiones sociales.")
            return redirect("principal:area_social")

        subtipo_id = (request.POST.get("subtipo_atencion_id") or "").strip() or None
        subtipo_obj = SubtipoAtencion.objects.filter(pk=subtipo_id, activo=True).first() if subtipo_id else None
        fecha_prog = request.POST.get("fecha_programada") or None
        derivar_agenda = request.POST.get("derivar_agenda") == "True"

        compromiso_obj = _derivar_caso_a_agenda(request, caso, fecha_prog) if derivar_agenda else None

        gestion = GestionSocial.objects.create(
            caso=caso,
            tipo_atencion=subtipo_obj.tipo_atencion if subtipo_obj else None,
            subtipo_atencion=subtipo_obj,
            sub_atencion=request.POST.get("sub_atencion") or "Orientación Social",
            accion_realizada=request.POST.get("accion_realizada") or "Emergencia",
            fecha_programada=fecha_prog,
            fecha_ejecucion=fecha_ejec,
            detalle_accion=(request.POST.get("detalle_accion") or "").strip(),
            evidencia_codigo=(request.POST.get("evidencia") or "").strip() or f"{caso.codigo}-G{caso.gestiones.count() + 1}",
            imagen_verificacion=archivo,
            validacion="Pendiente",
            requiere_terreno=(request.POST.get("requiere_terreno") == "True"),
            derivar_agenda=derivar_agenda,
            compromiso_derivado=compromiso_obj,
        )

        motivos = motivos_sin_puntaje_gestion(gestion)
        if motivos:
            messages.warning(
                request,
                f"Caso social {caso.codigo} registrado. Nota de puntaje: {' · '.join(motivos)}.",
            )
        else:
            messages.success(request, f"Caso social {caso.codigo} y primera gestión registrados correctamente.")
        return redirect("principal:area_social")

    return redirect("principal:area_social")


@requiere_area_social
@transaction.atomic
def editar_caso_social(request):
    """
    Maneja 3 operaciones explícitas desde el modal del expediente (exclusivo para Área Social):
    - actualizar_ciudadano: modifica teléfono del caso.
    - actualizar_gestion: corrige una gestión existente (siempre bloqueada si está Aprobada).
    - agregar_gestion: registra la 2ª o 3ª gestión validando límite diario y semana abierta.
    """
    if request.method != "POST":
        return redirect("principal:area_social")

    hoy = timezone.localdate()
    caso_id = request.POST.get("caso_id")
    modo = request.POST.get("modo", "agregar_gestion")

    caso = CasoSocial.objects.filter(id=caso_id).first()
    if not caso:
        messages.error(request, "El caso especificado no existe.")
        return redirect("principal:area_social")

    if caso.funcionario_id != request.user.id:
        messages.error(request, "Solo puedes modificar expedientes creados por ti.")
        return redirect("principal:area_social")

    if modo == "actualizar_ciudadano":
        caso.telefono = (request.POST.get("telefono") or "").strip()
        caso.save(update_fields=["telefono"])
        if caso.vecino:
            caso.vecino.telefono = caso.telefono
            caso.vecino.save(update_fields=["telefono"])
        messages.success(request, f"Teléfono actualizado para {caso.rut}.")
        return redirect("principal:area_social")

    if modo == "actualizar_gestion":
        gestion_id = request.POST.get("gestion_id")
        gestion = GestionSocial.objects.filter(id=gestion_id, caso=caso).first()
        if not gestion:
            messages.error(request, "La gestión indicada no existe.")
            return redirect("principal:area_social")

        try:
            validar_registro_editable(gestion.validacion, "La gestión social")
            validar_trimestre_abierto(
                fecha_objetivo=(gestion.fecha_ejecucion or gestion.fecha_registro.date()),
                contexto=f"la edición de la gestión social #{gestion.id}",
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("principal:area_social")

        archivo = request.FILES.get("imagen_verificacion")
        if archivo:
            try:
                _validar_archivo_subido(archivo, {".jpg", ".jpeg", ".png", ".pdf"})
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
                return redirect("principal:area_social")
            gestion.imagen_verificacion = archivo

        subtipo_id = (request.POST.get("subtipo_atencion_id") or "").strip() or None
        subtipo_obj = SubtipoAtencion.objects.filter(pk=subtipo_id, activo=True).first() if subtipo_id else None
        fecha_prog = request.POST.get("fecha_programada") or None
        estaba_derivada = gestion.derivar_agenda
        derivar_ahora = request.POST.get("derivar_agenda") == "True"

        gestion.subtipo_atencion = subtipo_obj
        gestion.tipo_atencion = subtipo_obj.tipo_atencion if subtipo_obj else None
        gestion.sub_atencion = request.POST.get("sub_atencion") or gestion.sub_atencion
        gestion.accion_realizada = request.POST.get("accion_realizada") or gestion.accion_realizada
        gestion.fecha_programada = fecha_prog
        gestion.detalle_accion = (request.POST.get("detalle_accion") or "").strip()
        gestion.evidencia_codigo = (request.POST.get("evidencia") or "").strip()
        gestion.requiere_terreno = request.POST.get("requiere_terreno") == "True"
        gestion.derivar_agenda = derivar_ahora
        gestion.validacion = "Pendiente"

        if derivar_ahora and not estaba_derivada and not gestion.compromiso_derivado_id:
            gestion.compromiso_derivado = _derivar_caso_a_agenda(request, caso, fecha_prog)

        gestion.save()
        messages.success(request, "Gestión actualizada correctamente.")
        return redirect("principal:area_social")


    if caso.gestiones.count() >= 3:
        messages.error(request, "Límite máximo alcanzado (3 de 3). No se pueden agregar más gestiones.")
        return redirect("principal:area_social")

    fecha_ejec_str = (request.POST.get("fecha_ejecucion") or "").strip()
    archivo = request.FILES.get("imagen_verificacion")
    try:
        fecha_ejec = date.fromisoformat(fecha_ejec_str) if fecha_ejec_str else hoy
    except ValueError:
        messages.error(request, "La fecha de ejecución no tiene un formato válido.")
        return redirect("principal:area_social")

    try:
        validar_semana_abierta(fecha_ejec, hoy=hoy)
        validar_limite_diario(request.user, fecha_ejec)
        _validar_archivo_subido(archivo, {".jpg", ".jpeg", ".png", ".pdf"})
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("principal:area_social")

    subtipo_id = (request.POST.get("subtipo_atencion_id") or "").strip() or None
    subtipo_obj = SubtipoAtencion.objects.filter(pk=subtipo_id, activo=True).first() if subtipo_id else None
    fecha_prog = request.POST.get("fecha_programada") or None
    derivar_agenda = request.POST.get("derivar_agenda") == "True"
    compromiso_obj = _derivar_caso_a_agenda(request, caso, fecha_prog) if derivar_agenda else None

    GestionSocial.objects.create(
        caso=caso,
        tipo_atencion=subtipo_obj.tipo_atencion if subtipo_obj else None,
        subtipo_atencion=subtipo_obj,
        sub_atencion=request.POST.get("sub_atencion") or "Orientación Social",
        accion_realizada=request.POST.get("accion_realizada") or "Emergencia",
        fecha_programada=fecha_prog,
        fecha_ejecucion=fecha_ejec,
        detalle_accion=(request.POST.get("detalle_accion") or "").strip(),
        evidencia_codigo=(request.POST.get("evidencia") or "").strip()
        or f"{caso.codigo}-G{caso.gestiones.count() + 1}",
        imagen_verificacion=archivo,
        validacion="Pendiente",
        requiere_terreno=(request.POST.get("requiere_terreno") == "True"),
        derivar_agenda=derivar_agenda,
        compromiso_derivado=compromiso_obj,
    )

    messages.success(request, f"Gestión {caso.gestiones.count()} de 3 registrada para {caso.rut}.")
    return redirect("principal:area_social")

@login_required
def cambiar_password_inicial(request):
    """Obliga a reemplazar la contraseña temporal antes de operar en el sistema."""
    perfil = getattr(request.user, "perfil", None)
    if request.method == "POST":
        form = PasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            usuario = form.save()
            update_session_auth_hash(request, usuario)
            if perfil:
                perfil.debe_cambiar_clave = False
                perfil.save(update_fields=["debe_cambiar_clave"])
            messages.success(request, "Contraseña actualizada correctamente.")
            return redirect(destino_por_rol(usuario))
    else:
        form = PasswordChangeForm(request.user)

    return renderizar(
        request,
        "principal/cambiar_password_inicial.html",
        {"pagina": "cambiar_password", "form": form},
    )


def _puede_ver_archivo_usuario(solicitante, dueno_usuario):
    """Propio funcionario, Administrador, Coordinador (transversal) o Delegado de la misma delegación."""
    if solicitante.id == dueno_usuario.id:
        return True
    if usuario_tiene_rol(solicitante, "Administrador", "Coordinador"):
        return True
    if usuario_tiene_rol(solicitante, "Delegado"):
        p_sol = getattr(solicitante, "perfil", None)
        p_due = getattr(dueno_usuario, "perfil", None)
        if p_sol and p_due and p_sol.delegacion_id and p_sol.delegacion_id == p_due.delegacion_id:
            return True
    return False


@login_required
def descargar_evidencia(request, evidencia_id):
    evidencia = get_object_or_404(Evidencia, id=evidencia_id)
    if not _puede_ver_archivo_usuario(request.user, evidencia.funcionario):
        raise PermissionDenied("No tienes permiso para acceder a esta evidencia.")
    if not evidencia.fotografia:
        raise Http404("Archivo no disponible.")
    return FileResponse(evidencia.fotografia.open("rb"))


@login_required
def descargar_evidencia_social(request, gestion_id):
    gestion = get_object_or_404(GestionSocial.objects.select_related("caso"), id=gestion_id)
    if not _puede_ver_archivo_usuario(request.user, gestion.caso.funcionario):
        raise PermissionDenied("No tienes permiso para acceder a este documento social.")
    if not gestion.imagen_verificacion:
        raise Http404("Archivo no disponible.")
    return FileResponse(gestion.imagen_verificacion.open("rb"))


@login_required
def descargar_respaldo_ajuste(request, ajuste_id):
    ajuste = get_object_or_404(AjusteDesempeno, id=ajuste_id)
    if not _puede_ver_archivo_usuario(request.user, ajuste.funcionario):
        raise PermissionDenied("No tienes permiso para acceder a este respaldo.")
    if not ajuste.archivo_respaldo:
        raise Http404("Respaldo no disponible.")
    return FileResponse(ajuste.archivo_respaldo.open("rb"))


@login_required
def api_buscar_vecino(request):
    """Autocompleta nombre, teléfono y organización vigente cuando el RUT ya existe en BD."""
    rut = (request.GET.get("rut") or "").strip()
    if not rut:
        return JsonResponse({"encontrado": False})

    rut_norm = normalizar_rut(rut)
    rut_limpio = rut_norm.replace(".", "").upper()
    vecino = Vecino.objects.filter(
        Q(rut__iexact=rut) | Q(rut__iexact=rut_norm) | Q(rut__iexact=rut_limpio)
    ).first()
    if vecino:
        dir_vigente = (
            Dirigencia.objects.filter(vecino=vecino, vigente=True, junta_vecinos__activa=True)
            .select_related("junta_vecinos")
            .order_by("-fecha_inicio")
            .first()
        )
        return JsonResponse({
            "encontrado": True,
            "rut": vecino.rut,
            "nombre": vecino.nombre_completo,
            "telefono": vecino.telefono,
            "direccion": vecino.direccion,
            "junta_vecinos_id": dir_vigente.junta_vecinos_id if dir_vigente else "",
            "junta_vecinos_nombre": dir_vigente.junta_vecinos.nombre if dir_vigente else "",
        })

    caso = CasoSocial.objects.filter(
        Q(rut__iexact=rut) | Q(rut__iexact=rut_norm) | Q(rut__iexact=rut_limpio)
    ).first()
    if caso:
        return JsonResponse({
            "encontrado": True,
            "rut": caso.rut,
            "nombre": caso.usuario_nombre,
            "telefono": caso.telefono or "",
            "direccion": "",
            "junta_vecinos_id": "",
            "junta_vecinos_nombre": "",
        })

    return JsonResponse({"encontrado": False})

@requiere_roles("Delegado", "Administrador")
def asignar_tareas(request):
    hoy = timezone.localdate()
    es_admin = request.user.is_superuser or usuario_tiene_rol(request.user, "Administrador")
    perfil_actual = getattr(request.user, "perfil", None)
    delegacion_restringida = perfil_actual.delegacion if (not es_admin and perfil_actual and perfil_actual.delegacion_id) else None

    if request.method == "POST":
        accion = request.POST.get("accion", "crear")
        funcionario_id = request.POST.get("funcionario_id")
        territorio_id = (request.POST.get("territorio_id") or "").strip() or None
        titulo = request.POST.get("titulo", "").strip()
        descripcion = request.POST.get("descripcion", "").strip()
        prioridad = request.POST.get("prioridad", "Media")
        fecha_limite_str = request.POST.get("fecha_limite", "").strip()
        en_tubo_raw = request.POST.get("en_tubo")
        if en_tubo_raw is None:
            en_tubo_raw = request.POST.get("ingresa_al_tubo")
        en_tubo = str(en_tubo_raw or "").strip().lower() in {"1", "true", "on", "si", "sí"}

        if prioridad not in {"Baja", "Media", "Alta", "Urgente"}:
            prioridad = "Media"

        if not (funcionario_id and titulo):
            messages.error(request, "Completa el funcionario y el título de la tarea.")
            return redirect("principal:asignar_tareas")

        responsable = get_object_or_404(
            User.objects.select_related("perfil__delegacion", "perfil__territorio"),
            pk=funcionario_id,
            is_active=True,
        )

        perfil_resp = getattr(responsable, "perfil", None)
        if not es_admin:
            if not (delegacion_restringida and perfil_resp and perfil_resp.delegacion_id == delegacion_restringida.id):
                raise PermissionDenied("Solo puedes asignar tareas a funcionarios de tu propia delegación.")

        delegacion = (
            (perfil_resp.delegacion if perfil_resp and perfil_resp.delegacion else None)
            or (perfil_actual.delegacion if perfil_actual and perfil_actual.delegacion else None)
            or Delegacion.objects.first()
        )
        if delegacion is None:
            delegacion = Delegacion.objects.create(nombre="Casa Central")

        sector = None
        if territorio_id is not None:
            if not territorio_id.isdigit():
                messages.error(request, "El territorio seleccionado no es válido.")
                return redirect("principal:asignar_tareas")
            sector = Territorio.objects.filter(pk=int(territorio_id)).first()
            if sector is None:
                messages.error(request, "El territorio seleccionado no existe.")
                return redirect("principal:asignar_tareas")
            if not sector.activo and accion != "editar":
                messages.error(request, "El territorio seleccionado no se encuentra activo.")
                return redirect("principal:asignar_tareas")
            delegacion_objetivo_id = (
                perfil_resp.delegacion_id
                if (perfil_resp and perfil_resp.delegacion_id)
                else (delegacion.id if delegacion else None)
            )
            if delegacion_objetivo_id and sector.delegacion_id != delegacion_objetivo_id:
                messages.error(
                    request,
                    "El territorio seleccionado no pertenece a la delegación del funcionario asignado.",
                )
                return redirect("principal:asignar_tareas")

        if accion == "editar":
            tarea_id = request.POST.get("tarea_id")
            compromiso = get_object_or_404(Compromiso.objects.select_related("responsable__perfil"), pk=tarea_id)
            if not es_admin:
                perfil_resp_actual = getattr(compromiso.responsable, "perfil", None)
                pertenece_delegacion = bool(
                    delegacion_restringida
                    and (
                        compromiso.territorio_id == delegacion_restringida.id
                        or (
                            perfil_resp_actual
                            and perfil_resp_actual.delegacion_id == delegacion_restringida.id
                        )
                    )
                )
                if not pertenece_delegacion:
                    raise PermissionDenied("Solo puedes editar tareas de tu propia delegación.")
            if _compromiso_esta_bloqueado(compromiso):
                messages.error(request, f"La tarea {compromiso.codigo} ya está cerrada y no permite modificaciones.")
                return redirect("principal:asignar_tareas")

            compromiso.responsable = responsable
            compromiso.territorio = delegacion
            compromiso.sector = sector
            compromiso.titulo = titulo[:255]
            compromiso.descripcion = descripcion
            compromiso.prioridad = prioridad
            if request.POST.get("en_tubo_presente") == "1":
                compromiso.en_tubo = en_tubo
                if not compromiso.es_autogestionada:
                    compromiso.area = "Tubo de trabajo" if en_tubo else "Asignación directa"
            # fecha_limite y plazo son inmutables tras la creación para todos los roles
            compromiso.save()
            messages.success(request, f"Tarea {compromiso.codigo} actualizada (la fecha límite original se mantiene fija).")
        else:
            if not fecha_limite_str:
                messages.error(request, "Completa la fecha límite para asignar la tarea.")
                return redirect("principal:asignar_tareas")
            try:
                fecha_limite = date.fromisoformat(fecha_limite_str)
            except ValueError:
                messages.error(request, "La fecha límite no tiene un formato válido.")
                return redirect("principal:asignar_tareas")

            dias = (fecha_limite - hoy).days
            if dias > 0:
                plazo_txt = f"{dias} días"
            elif dias == 0:
                plazo_txt = "Hoy"
            else:
                plazo_txt = f"Vencido ({abs(dias)} días)"

            codigo = f"TAR-{hoy.strftime('%Y%m')}-{uuid.uuid4().hex[:5].upper()}"
            solicitante = (request.user.get_full_name().strip() or request.user.get_username())[:150]
            Compromiso.objects.create(
                codigo=codigo,
                titulo=titulo[:255],
                descripcion=descripcion,
                territorio=delegacion,
                sector=sector,
                responsable=responsable,
                creado_por=request.user,
                trimestre=obtener_trimestre_para_fecha(hoy),
                estado="Pendiente",
                prioridad=prioridad,
                en_tubo=en_tubo,
                area="Tubo de trabajo" if en_tubo else "Asignación directa",
                solicitante=solicitante,
                fecha=hoy,
                plazo=plazo_txt,
                fecha_limite=fecha_limite,
            )
            messages.success(request, f"Tarea {codigo} asignada a {responsable.get_full_name() or responsable.username}.")

        return redirect("principal:asignar_tareas")


    inicio_periodo, fin_periodo = _rango_periodo_activo(request)
    base_qs = (
        Compromiso.objects.filter(fecha__range=(inicio_periodo, fin_periodo))
        .select_related("responsable", "sector", "territorio")
        .order_by("-fecha", "-id")
    )
    if delegacion_restringida:
        base_qs = base_qs.filter(
            Q(territorio=delegacion_restringida)
            | Q(responsable__perfil__delegacion=delegacion_restringida)
        ).distinct()
    elif not es_admin:
        base_qs = base_qs.none()

    resumen = {"pendientes": 0, "en_proceso": 0, "completadas": 0, "vencidas": 0}
    for c in base_qs:
        esta_vencida = bool(c.fecha_limite and c.fecha_limite < hoy and c.estado not in ("Completado", "Rechazado"))
        if c.estado == "Completado":
            resumen["completadas"] += 1
        elif c.estado == "Vencido" or esta_vencida:
            resumen["vencidas"] += 1
        elif c.estado == "En proceso":
            resumen["en_proceso"] += 1
        else:
            resumen["pendientes"] += 1

    qs = base_qs
    filtro_func = request.GET.get("funcionario_id", "").strip()
    filtro_estado = request.GET.get("estado", "").strip()
    filtro_prioridad = request.GET.get("prioridad", "").strip()

    if filtro_func.isdigit():
        qs = qs.filter(responsable_id=int(filtro_func))
    if filtro_prioridad:
        qs = qs.filter(prioridad=filtro_prioridad)
    if filtro_estado == "Completada":
        qs = qs.filter(estado="Completado")
    elif filtro_estado == "Vencida":
        qs = qs.filter(
            Q(estado="Vencido") | (Q(fecha_limite__lt=hoy) & ~Q(estado__in=["Completado", "Rechazado"]))
        )
    elif filtro_estado in ("Pendiente", "En proceso"):
        qs = qs.filter(estado=filtro_estado)

    tareas = []
    for c in qs:
        esta_vencida = bool(c.fecha_limite and c.fecha_limite < hoy and c.estado not in ("Completado", "Rechazado"))
        if c.estado == "Completado":
            estado_ui = "Completada"
        elif c.estado == "Vencido" or esta_vencida:
            estado_ui = "Vencida"
        else:
            estado_ui = c.estado

        tareas.append(
            {
                "id": c.id,
                "codigo": c.codigo,
                "titulo": c.titulo,
                "descripcion": c.descripcion,
                "funcionario": c.responsable.get_full_name().strip() or c.responsable.get_username(),
                "funcionario_id": c.responsable_id,
                "territorio": c.sector.nombre if c.sector else None,
                "territorio_id": c.sector_id,
                "prioridad": c.prioridad,
                "fecha_limite": c.fecha_limite or c.fecha,
                "esta_vencida": esta_vencida,
                "estado": estado_ui,
                "en_tubo": c.en_tubo,
                "es_autogestionada": c.es_autogestionada,
            }
        )

    if delegacion_restringida:
        usuarios_qs = _funcionarios_activos_queryset(delegacion_restringida)
    elif es_admin:
        usuarios_qs = _funcionarios_activos_queryset()
        if not usuarios_qs.exists():
            usuarios_qs = (
                User.objects.filter(is_active=True)
                .select_related("perfil__cargo", "perfil__delegacion", "perfil__territorio")
                .order_by("first_name", "last_name", "username")
            )
    else:
        usuarios_qs = User.objects.none()

    territorios_qs = Territorio.objects.filter(activo=True).select_related("delegacion").order_by("nombre")
    if delegacion_restringida:
        territorios_qs = territorios_qs.filter(delegacion=delegacion_restringida)

    territorios_lista = list(territorios_qs)
    primer_territorio_por_delegacion = {}
    for terr in territorios_lista:
        primer_territorio_por_delegacion.setdefault(terr.delegacion_id, terr.id)

    funcionarios = []
    for u in usuarios_qs:
        perfil_u = getattr(u, "perfil", None)
        deleg_id = perfil_u.delegacion_id if (perfil_u and perfil_u.delegacion_id) else None
        deleg_nombre = perfil_u.delegacion.nombre if (perfil_u and perfil_u.delegacion) else ""
        terr_id = None
        if (
            perfil_u
            and perfil_u.territorio_id
            and perfil_u.territorio
            and perfil_u.territorio.activo
            and (not deleg_id or perfil_u.territorio.delegacion_id == deleg_id)
        ):
            terr_id = perfil_u.territorio_id
        elif deleg_id:
            terr_id = primer_territorio_por_delegacion.get(deleg_id)
        funcionarios.append(
            {
                "id": u.id,
                "nombre": u.get_full_name().strip() or u.get_username(),
                "cargo": perfil_u.cargo.nombre if (perfil_u and perfil_u.cargo) else "Sin cargo",
                "delegacion_id": deleg_id,
                "delegacion_nombre": deleg_nombre,
                "territorio_id": terr_id,
            }
        )

    return renderizar(
        request,
        "principal/asignar_tareas.html",
        {
            "pagina": "asignar_tareas",
            "resumen": resumen,
            "tareas": tareas,
            "funcionarios": funcionarios,
            "territorios": territorios_lista,
        },
    )

@requiere_roles("Delegado", "Administrador")
@transaction.atomic
def registrar_ajuste_desempeno(request):
    """Registra una Felicitación (con respaldo obligatorio) o Reclamo y notifica por correo al funcionario."""
    if request.method != "POST":
        return redirect("principal:equipo")

    funcionario_id = (request.POST.get("funcionario_id") or "").strip()
    trimestre_id = (request.POST.get("trimestre_id") or "").strip()
    tipo = (request.POST.get("tipo") or "").strip()
    porcentaje_str = (request.POST.get("porcentaje_ajuste") or "").strip().replace(",", ".")
    motivo = (request.POST.get("motivo") or "").strip()
    archivo = request.FILES.get("archivo_respaldo")

    if tipo not in ("Felicitación", "Penalización"):
        messages.error(request, "Tipo de ajuste inválido.")
        return redirect("principal:equipo")

    if not (funcionario_id.isdigit() and motivo and porcentaje_str):
        messages.error(request, "Completa funcionario, porcentaje y motivo.")
        return redirect("principal:equipo")

    funcionario = get_object_or_404(User.objects.select_related("perfil"), pk=int(funcionario_id), is_active=True)

    es_admin = request.user.is_superuser or usuario_tiene_rol(request.user, "Administrador")
    if not es_admin:
        p_del = getattr(request.user, "perfil", None)
        p_fun = getattr(funcionario, "perfil", None)
        if not (
            p_del
            and p_del.delegacion_id
            and p_fun
            and p_fun.delegacion_id
            and p_del.delegacion_id == p_fun.delegacion_id
        ):
            raise PermissionDenied("Solo puedes registrar ajustes a funcionarios de tu propia delegación.")


    if tipo == "Felicitación" and not archivo:
        messages.error(
            request,
            "Las felicitaciones requieren adjuntar el respaldo formal (correo/oficio del Delegado) para ser válidas.",
        )
        return redirect("principal:equipo")

    if archivo:
        try:
            _validar_archivo_subido(archivo, {".jpg", ".jpeg", ".png", ".pdf"})
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return redirect("principal:equipo")

    try:
        valor = abs(Decimal(porcentaje_str))
    except InvalidOperation:
        messages.error(request, "El porcentaje de ajuste debe ser un número válido.")
        return redirect("principal:equipo")

    if valor <= 0 or valor > Decimal("50"):
        messages.error(request, "El porcentaje debe estar entre 0.5% y 50%.")
        return redirect("principal:equipo")

    porcentaje_final = valor if tipo == "Felicitación" else -valor

    trimestre = Trimestre.objects.filter(pk=trimestre_id).first() if trimestre_id.isdigit() else None
    if not trimestre:
        inicio_p, fin_p = _rango_periodo_activo(request)
        trimestre = resolver_trimestre_periodo(inicio_p, fin_p) or Trimestre.objects.order_by("-fecha_inicio").first()
    if not trimestre:
        messages.error(request, "No existe un trimestre configurado en el sistema.")
        return redirect("principal:equipo")

    try:
        validar_trimestre_abierto(trimestre=trimestre, contexto="el registro de ajustes de desempeño")
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("principal:equipo")

    ajuste = AjusteDesempeno.objects.create(
        funcionario=funcionario,
        trimestre=trimestre,
        tipo=tipo,
        porcentaje_ajuste=porcentaje_final,
        motivo=motivo,
        archivo_respaldo=archivo,
        registrado_por=request.user,
    )

    _, msg_correo = enviar_notificacion_ajuste(ajuste)
    messages.success(
        request,
        f"{tipo} ({porcentaje_final:+}%) registrada para {funcionario.get_full_name() or funcionario.username}. {msg_correo}",
    )
    return redirect("principal:equipo")


@requiere_roles("Delegado", "Administrador")
@transaction.atomic
def registrar_ausencia(request):
    """Registra una ausencia informada por el Delegado para ajustar las metas del semáforo."""
    if request.method != "POST":
        return redirect("principal:equipo")

    funcionario_id = (request.POST.get("funcionario_id") or "").strip()
    trimestre_id = (request.POST.get("trimestre_id") or "").strip()
    tipo_ausencia = (request.POST.get("tipo_ausencia") or "Día Libre").strip()
    f_ini_str = (request.POST.get("fecha_inicio") or "").strip()
    f_fin_str = (request.POST.get("fecha_termino") or "").strip()
    dias_str = (request.POST.get("dias_descontados") or "").strip()
    observacion = (request.POST.get("observacion") or "").strip()

    if not (funcionario_id.isdigit() and f_ini_str and f_fin_str):
        messages.error(request, "Completa todos los campos obligatorios de la ausencia.")
        return redirect("principal:equipo")

    tipos_validos = dict(Ausencia.TIPO_AUSENCIA_CHOICES)
    if tipo_ausencia not in tipos_validos:
        messages.error(
            request,
            "Tipo de ausencia inválido. Use: Vacaciones, Día Administrativo, Licencia Médica o Día Libre.",
        )
        return redirect("principal:equipo")

    try:
        f_ini = date.fromisoformat(f_ini_str)
        f_fin = date.fromisoformat(f_fin_str)
    except ValueError:
        messages.error(request, "Las fechas de la ausencia no tienen un formato válido.")
        return redirect("principal:equipo")

    if f_fin < f_ini:
        messages.error(request, "La fecha de término no puede ser anterior a la fecha de inicio.")
        return redirect("principal:equipo")

    dias = int(dias_str) if dias_str.isdigit() and int(dias_str) > 0 else ((f_fin - f_ini).days + 1)

    funcionario = get_object_or_404(User.objects.select_related("perfil"), pk=int(funcionario_id), is_active=True)
    es_admin = request.user.is_superuser or usuario_tiene_rol(request.user, "Administrador")
    if not es_admin:
        p_del = getattr(request.user, "perfil", None)
        p_fun = getattr(funcionario, "perfil", None)
        if not (
            p_del
            and p_del.delegacion_id
            and p_fun
            and p_fun.delegacion_id
            and p_del.delegacion_id == p_fun.delegacion_id
        ):
            raise PermissionDenied("Solo puedes registrar ausencias a funcionarios de tu propia delegación.")

    trimestre = Trimestre.objects.filter(pk=trimestre_id).first() if trimestre_id.isdigit() else None
    if not trimestre:
        trimestre = resolver_trimestre_periodo(f_ini, f_fin) or Trimestre.objects.order_by("-fecha_inicio").first()
    if not trimestre:
        messages.error(request, "No existe un trimestre configurado en el sistema.")
        return redirect("principal:equipo")

    try:
        validar_trimestre_abierto(
            trimestre=trimestre,
            fecha_objetivo=f_ini,
            contexto="el registro de ausencias",
        )
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
        return redirect("principal:equipo")

    Ausencia.objects.create(
        funcionario=funcionario,
        trimestre=trimestre,
        tipo_ausencia=tipo_ausencia,
        fecha_inicio=f_ini,
        fecha_termino=f_fin,
        dias_descontados=dias,
        observacion=observacion,
        registrado_por=request.user,
    )
    nombre_func = funcionario.get_full_name().strip() or funcionario.username
    messages.success(
        request,
        f"Ausencia ({dias} día/s) registrada para {nombre_func}. Metas del semáforo ajustadas.",
    )

    compromisos_en_rango = (
        Compromiso.objects.filter(responsable=funcionario)
        .exclude(estado__in=["Completado", "Rechazado"])
        .filter(Q(fecha__lte=f_fin) | Q(fecha_limite__lte=f_fin))
        .count()
    )
    if compromisos_en_rango > 0:
        perfil_fun = getattr(funcionario, "perfil", None)
        params_agenda = {}
        if perfil_fun and perfil_fun.delegacion_id:
            params_agenda["delegacion_id"] = perfil_fun.delegacion_id
        params_agenda["funcionario_id"] = funcionario.id
        url_agenda = f"{reverse('principal:agenda')}?{urlencode(params_agenda)}"
        etiqueta_comp = "compromiso abierto" if compromisos_en_rango == 1 else "compromisos abiertos"
        messages.warning(
            request,
            format_html(
                "Atención: {} tiene {} {} cuya fecha coincide o permanece pendiente durante esta ausencia. "
                '<a href="{}" class="alert-link">Ir a Agenda Colectiva para reasignarlos</a>.',
                nombre_func,
                compromisos_en_rango,
                etiqueta_comp,
                url_agenda,
            ),
        )
    return redirect("principal:equipo")


# =====================================================================
# MÓDULO DE COORDINACIÓN (Metas, Períodos, Tablero Consolidado y Exportación)
# =====================================================================

@requiere_roles("Coordinador", "Administrador")
def coordinacion(request):
    """
    Módulo transversal del Coordinador (separado del panel de Usuarios/Roles del Administrador):
    - Tablero consolidado multi-delegación y revisión de felicitaciones con respaldo.
    - Gestión de Metas (Catálogo + Asignaciones + Carga por cargo al abrir período).
    - Gestión de Trimestres / Períodos.
    """
    tab_activo = request.GET.get("tab", "tablero")
    if tab_activo not in ("tablero", "metas", "periodos"):
        tab_activo = "tablero"

    inicio_periodo, fin_periodo = _rango_periodo_activo(request)
    filtro_deleg = (request.GET.get("delegacion_id") or "").strip()
    delegaciones = list(Delegacion.objects.filter(activa=True).order_by("nombre"))
    delegacion_obj = (
        Delegacion.objects.filter(pk=int(filtro_deleg), activa=True).first()
        if filtro_deleg.isdigit()
        else None
    )

    funcionarios_base = (
        User.objects.filter(is_active=True, groups__name="Funcionario")
        .select_related("perfil__cargo", "perfil__delegacion")
        .order_by("first_name", "last_name", "username")
        .distinct()
    )
    funcionarios_filtrados = (
        funcionarios_base.filter(perfil__delegacion=delegacion_obj) if delegacion_obj else funcionarios_base
    )

    resumen_global = calcular_resumen_equipo(
        funcionarios_qs=funcionarios_filtrados,
        inicio_periodo=inicio_periodo,
        fin_periodo=fin_periodo,
        delegacion=delegacion_obj,
    )

    resumen_por_delegacion = []
    for d in delegaciones:
        funcs_d = funcionarios_base.filter(perfil__delegacion=d)
        r_d = calcular_resumen_equipo(
            funcionarios_qs=funcs_d,
            inicio_periodo=inicio_periodo,
            fin_periodo=fin_periodo,
            delegacion=d,
        )
        resumen_por_delegacion.append(
            {
                "id": d.id,
                "nombre": d.nombre,
                "cantidad_funcionarios": len(r_d["equipo"]),
                "avance_global": r_d["avance_global"],
                "meta_esperada_pct": r_d["meta_esperada_pct"],
                "diferencia_global_pct": r_d["diferencia_global_pct"],
                "semaforo_global": r_d["semaforo_global"],
                "total_aprobadas": r_d["total_aprobadas"],
                "total_revision": r_d["total_revision"],
                "total_compromisos": r_d["total_compromisos"],
                "total_rezagados": r_d["alertas_operativas"]["total_rezagados"],
                "total_compromisos_vencidos": r_d["alertas_operativas"]["total_compromisos_vencidos"],
            }
        )

    felicitaciones_qs = (
        AjusteDesempeno.objects.filter(tipo="Felicitación")
        .select_related("funcionario__perfil__delegacion", "trimestre", "registrado_por")
        .order_by("-fecha_registro")
    )
    if delegacion_obj:
        felicitaciones_qs = felicitaciones_qs.filter(funcionario__perfil__delegacion=delegacion_obj)

    catalogo_metas = CatalogoMeta.objects.select_related("cargo_sugerido").all().order_by("codigo")
    asignaciones_meta = (
        AsignacionMeta.objects.select_related("funcionario__perfil__delegacion", "trimestre", "catalogo_meta")
        .all()
        .order_by("-trimestre__fecha_inicio", "funcionario__first_name", "catalogo_meta__codigo")
    )
    trimestres_qs = Trimestre.objects.all().order_by("-fecha_inicio")
    trimestres = list(trimestres_qs)
    for t in trimestres:
        t.dias_habiles_calculados = contar_dias_habiles(t.fecha_inicio, t.fecha_termino)
        if not t.cerrado:
            ev_p, soc_p = _contar_pendientes_trimestre(t)
            t.evidencias_pendientes = ev_p
            t.gestiones_pendientes = soc_p
            t.total_pendientes_cierre = ev_p + soc_p
        else:
            t.evidencias_pendientes = 0
            t.gestiones_pendientes = 0
            t.total_pendientes_cierre = 0
    trimestres_abiertos = [t for t in trimestres if not t.cerrado]

    filtro_estado = _normalizar_estado_semaforo(request.GET.get("estado"))
    if filtro_estado:
        resumen_global["equipo"] = [p for p in resumen_global["equipo"] if p["estado"] == filtro_estado]

    return renderizar(
        request,
        "principal/coordinacion.html",
        {
            "pagina": "coordinacion",
            "tab_activo": tab_activo,
            **resumen_global,
            "delegaciones": delegaciones,
            "delegacion_seleccionada": delegacion_obj,
            "filtro_deleg": str(delegacion_obj.id) if delegacion_obj else "",
            "filtro_estado": filtro_estado,
            "estados_semaforo": ESTADOS_SEMAFORO_VALIDOS,
            "resumen_por_delegacion": resumen_por_delegacion,
            "felicitaciones_recientes": felicitaciones_qs[:15],
            "catalogo_metas": catalogo_metas,
            "asignaciones_meta": asignaciones_meta,
            "trimestres": trimestres,
            "trimestres_abiertos": trimestres_abiertos,
        },
    )


@requiere_roles("Coordinador", "Administrador")
@transaction.atomic
def cargar_metas_periodo(request):
    """
    Carga/asigna metas vigentes según el cargo al abrir un período sin alterar períodos cerrados (HU-04, HU-05).
    Si se indica trimestre_origen_id, clona asignaciones del período origen; en caso contrario usa CatalogoMeta activo por cargo.
    """
    if request.method != "POST":
        return redirect(f"{reverse('principal:coordinacion')}?tab=metas")

    trimestre_id = (request.POST.get("trimestre_id") or "").strip()
    trimestre_origen_id = (request.POST.get("trimestre_origen_id") or "").strip()
    cantidad_raw = (request.POST.get("cantidad_defecto") or "10").strip()
    tope_raw = (request.POST.get("tope_cumplimiento") or "120").strip()

    if not trimestre_id.isdigit():
        messages.error(request, "Debes seleccionar un trimestre destino válido.")
        return redirect(f"{reverse('principal:coordinacion')}?tab=metas")

    trimestre = get_object_or_404(Trimestre, pk=int(trimestre_id))
    if trimestre.cerrado:
        messages.error(
            request,
            f"El trimestre '{trimestre.codigo}' está cerrado y no se puede alterar (HU-05 / HU-28).",
        )
        return redirect(f"{reverse('principal:coordinacion')}?tab=metas")

    try:
        cantidad_defecto = max(1, int(cantidad_raw))
    except ValueError:
        cantidad_defecto = 10

    try:
        tope_cumplimiento = min(150, max(100, int(tope_raw)))
    except ValueError:
        tope_cumplimiento = trimestre.tope_maximo_porcentaje or 120

    creadas = 0
    omitidas = 0

    if trimestre_origen_id.isdigit():
        trimestre_origen = get_object_or_404(Trimestre, pk=int(trimestre_origen_id))
        if trimestre_origen.id == trimestre.id:
            messages.error(request, "El trimestre de origen debe ser distinto al trimestre destino.")
            return redirect(f"{reverse('principal:coordinacion')}?tab=metas")

        origen_qs = (
            AsignacionMeta.objects.filter(
                trimestre=trimestre_origen,
                funcionario__is_active=True,
                catalogo_meta__activa=True,
            )
            .select_related("funcionario__perfil__cargo", "catalogo_meta__cargo_sugerido")
            .order_by("funcionario_id", "catalogo_meta__codigo")
        )
        for am in origen_qs:
            if not meta_compatible_con_funcionario(am.catalogo_meta, am.funcionario):
                omitidas += 1
                continue
            if AsignacionMeta.objects.filter(
                funcionario=am.funcionario,
                trimestre=trimestre,
                catalogo_meta=am.catalogo_meta,
            ).exists():
                omitidas += 1
                continue
            suma_actual = (
                AsignacionMeta.objects.filter(funcionario=am.funcionario, trimestre=trimestre)
                .aggregate(total=Sum("ponderacion"))
                .get("total")
                or 0
            )
            if suma_actual + am.ponderacion > 100:
                omitidas += 1
                continue
            AsignacionMeta.objects.create(
                funcionario=am.funcionario,
                trimestre=trimestre,
                catalogo_meta=am.catalogo_meta,
                cantidad_exigida=am.cantidad_exigida,
                ponderacion=am.ponderacion,
                tope_cumplimiento=am.tope_cumplimiento,
            )
            creadas += 1
    else:
        funcionarios = (
            User.objects.filter(is_active=True, groups__name="Funcionario", perfil__cargo__isnull=False)
            .select_related("perfil__cargo")
            .distinct()
        )
        metas_activas = list(
            CatalogoMeta.objects.filter(activa=True, cargo_sugerido__isnull=False)
            .select_related("cargo_sugerido")
            .order_by("codigo")
        )
        metas_por_cargo = {}
        for m in metas_activas:
            metas_por_cargo.setdefault(m.cargo_sugerido_id, []).append(m)

        for func in funcionarios:
            metas_cargo = [
                m
                for m in metas_por_cargo.get(func.perfil.cargo_id, [])
                if meta_compatible_con_funcionario(m, func)
            ]
            if not metas_cargo:
                continue

            existentes_ids = set(
                AsignacionMeta.objects.filter(funcionario=func, trimestre=trimestre).values_list(
                    "catalogo_meta_id", flat=True
                )
            )
            faltantes = [m for m in metas_cargo if m.id not in existentes_ids]
            if not faltantes:
                omitidas += len(metas_cargo)
                continue

            suma_actual = (
                AsignacionMeta.objects.filter(funcionario=func, trimestre=trimestre)
                .aggregate(total=Sum("ponderacion"))
                .get("total")
                or 0
            )
            disponible = max(0, 100 - suma_actual)
            if disponible <= 0:
                omitidas += len(faltantes)
                continue

            base_pond = disponible // len(faltantes)
            resto = disponible % len(faltantes)
            for idx, meta_cat in enumerate(faltantes):
                pond = base_pond + (1 if idx < resto else 0)
                if pond <= 0:
                    omitidas += 1
                    continue
                AsignacionMeta.objects.create(
                    funcionario=func,
                    trimestre=trimestre,
                    catalogo_meta=meta_cat,
                    cantidad_exigida=cantidad_defecto,
                    ponderacion=pond,
                    tope_cumplimiento=tope_cumplimiento,
                )
                creadas += 1

    if creadas > 0:
        registrar_auditoria(
            usuario=request.user,
            accion="CARGA_METAS_PERIODO",
            entidad="AsignacionMeta",
            objeto_id=trimestre.codigo,
            valor_nuevo={
                "trimestre": trimestre.codigo,
                "creadas": creadas,
                "omitidas": omitidas,
                "origen": trimestre_origen_id or "catalogo_por_cargo",
            },
            observacion=f"Carga masiva de metas en trimestre abierto {trimestre.codigo}.",
        )

    messages.success(
        request,
        f"Carga de metas en {trimestre.codigo} completada: {creadas} asignación(es) creada(s), {omitidas} omitida(s) por ya existir o completar 100%.",
    )
    return redirect(f"{reverse('principal:coordinacion')}?tab=metas")


@requiere_roles("Delegado", "Coordinador", "Administrador")
def exportar_informe_equipo(request):
    """
    Exporta informe de desempeño en CSV (UTF-8 con BOM para Excel) respetando filtros
    de período, delegación, funcionario y estado (HU-20, RF-033):
    - Delegado: estrictamente su propia delegación.
    - Coordinador / Administrador: consolidado global o filtrado por delegación.
    """
    periodo_info = contexto_periodo_actual(request)["periodo_activo"]
    inicio_periodo, fin_periodo = periodo_info["fecha_inicio"], periodo_info["fecha_fin"]
    es_admin = request.user.is_superuser or usuario_tiene_rol(request.user, "Administrador")
    es_coordinador = usuario_tiene_rol(request.user, "Coordinador")
    es_vista_global = es_admin or es_coordinador
    perfil_actual = getattr(request.user, "perfil", None)

    delegacion_obj = None
    filtro_deleg = (request.GET.get("delegacion_id") or "").strip()
    if es_vista_global:
        if filtro_deleg.isdigit():
            delegacion_obj = Delegacion.objects.filter(pk=int(filtro_deleg), activa=True).first()
    else:
        if not (perfil_actual and perfil_actual.delegacion):
            raise PermissionDenied("Tu perfil de Delegado no tiene una delegación asignada.")
        delegacion_obj = perfil_actual.delegacion

    funcionarios_qs = _funcionarios_activos_queryset(delegacion_obj)

    filtro_func = (request.GET.get("funcionario_id") or "").strip()
    funcionario_obj = None
    if filtro_func.isdigit():
        funcionario_obj = funcionarios_qs.filter(pk=int(filtro_func)).first()
        if funcionario_obj:
            funcionarios_qs = funcionarios_qs.filter(pk=funcionario_obj.id)
        else:
            funcionarios_qs = funcionarios_qs.none()

    filtro_estado = _normalizar_estado_semaforo(request.GET.get("estado"))

    resumen = calcular_resumen_equipo(
        funcionarios_qs=funcionarios_qs,
        inicio_periodo=inicio_periodo,
        fin_periodo=fin_periodo,
        delegacion=delegacion_obj,
    )
    filas_equipo = resumen["equipo"]
    if filtro_estado:
        filas_equipo = [p for p in filas_equipo if p["estado"] == filtro_estado]

    nombre_archivo = f"informe_sgr_{periodo_info['codigo']}_{inicio_periodo.isoformat()}_{fin_periodo.isoformat()}.csv"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
    response.write("\ufeff")  # BOM UTF-8 para Excel

    writer = csv.writer(response, delimiter=";")
    writer.writerow(["Informe de Desempeño SGR - Ilustre Municipalidad de La Serena"])
    writer.writerow(["Generado el", timezone.localtime().strftime("%d/%m/%Y %H:%M")])
    writer.writerow(["Generado por", request.user.get_full_name().strip() or request.user.username])
    writer.writerow([
        "Período",
        f"{periodo_info['codigo']} ({inicio_periodo.strftime('%d/%m/%Y')} al {fin_periodo.strftime('%d/%m/%Y')})",
    ])
    writer.writerow(["Delegación", delegacion_obj.nombre if delegacion_obj else "Todas las delegaciones"])
    writer.writerow([
        "Funcionario filtrado",
        (funcionario_obj.get_full_name().strip() or funcionario_obj.username) if funcionario_obj else "Todos",
    ])
    writer.writerow(["Estado semáforo filtrado", filtro_estado or "Todos"])
    writer.writerow([
        "Meta esperada al día",
        f"{resumen['meta_esperada_pct']}% ({resumen['dias_transcurridos']}/{resumen['dias_totales_periodo']} días hábiles)",
    ])
    writer.writerow([])
    writer.writerow(
        [
            "Funcionario",
            "Delegación",
            "Cargo",
            "Avance Real (%)",
            "Meta Esperada (%)",
            "Diferencia (%)",
            "Semáforo",
            "Evidencias Totales",
            "Evidencias Aprobadas",
            "Puntaje Válido",
            "Último Ingreso Válido",
            "Días Hábiles sin Ingreso",
            "Promedio Diario",
            "Rezago",
            "Ausencias (días)",
        ]
    )
    for p in filas_equipo:
        writer.writerow(
            [
                p["nombre"],
                p["delegacion"],
                p["cargo"],
                p["porcentaje"],
                p["meta_esperada_pct"],
                p["diferencia_meta_pct"],
                p["estado"],
                p["ev_totales"],
                p["ev_aprobadas"],
                p["ev_puntaje_valido"],
                p["ultimo_ingreso_valido"].strftime("%d/%m/%Y") if p["ultimo_ingreso_valido"] else "Sin ingresos",
                p["dias_sin_ingreso"],
                p["promedio_diario"],
                "Sí" if p["en_rezago"] else "No",
                p["dias_ausencia"],
            ]
        )

    return response


@requiere_roles("Administrador")
def auditoria_lista(request):
    """Consulta de solo lectura de la bitácora de auditoría para Administrador (HU-30, RF-036, CA-09)."""
    qs = RegistroAuditoria.objects.select_related("usuario").all()

    filtro_entidad = (request.GET.get("entidad") or "").strip()
    filtro_accion = (request.GET.get("accion") or "").strip()
    filtro_usuario = (request.GET.get("usuario_id") or "").strip()
    fecha_desde_str = (request.GET.get("fecha_desde") or "").strip()
    fecha_hasta_str = (request.GET.get("fecha_hasta") or "").strip()
    busqueda = (request.GET.get("q") or "").strip()

    if filtro_entidad:
        qs = qs.filter(entidad=filtro_entidad)
    if filtro_accion:
        qs = qs.filter(accion=filtro_accion)
    if filtro_usuario.isdigit():
        qs = qs.filter(usuario_id=int(filtro_usuario))
    if fecha_desde_str:
        try:
            qs = qs.filter(fecha__date__gte=date.fromisoformat(fecha_desde_str))
        except ValueError:
            fecha_desde_str = ""
    if fecha_hasta_str:
        try:
            qs = qs.filter(fecha__date__lte=date.fromisoformat(fecha_hasta_str))
        except ValueError:
            fecha_hasta_str = ""
    if busqueda:
        qs = qs.filter(
            Q(objeto_id__icontains=busqueda)
            | Q(observacion__icontains=busqueda)
            | Q(valor_anterior__icontains=busqueda)
            | Q(valor_nuevo__icontains=busqueda)
            | Q(entidad__icontains=busqueda)
            | Q(accion__icontains=busqueda)
        )

    paginator = Paginator(qs, 50)
    page_obj = paginator.get_page(request.GET.get("page"))

    entidades_disponibles = list(
        RegistroAuditoria.objects.values_list("entidad", flat=True).distinct().order_by("entidad")
    )
    acciones_disponibles = list(
        RegistroAuditoria.objects.values_list("accion", flat=True).distinct().order_by("accion")
    )
    usuarios_actores = User.objects.filter(
        registros_auditoria__isnull=False
    ).distinct().order_by("first_name", "last_name", "username")

    tiene_filtros_activos = bool(
        filtro_entidad
        or filtro_accion
        or filtro_usuario
        or fecha_desde_str
        or fecha_hasta_str
        or busqueda
    )

    return renderizar(
        request,
        "principal/auditoria.html",
        {
            "pagina": "auditoria",
            "page_obj": page_obj,
            "total_registros": paginator.count,
            "entidades_disponibles": entidades_disponibles,
            "acciones_disponibles": acciones_disponibles,
            "usuarios_actores": usuarios_actores,
            "filtro_entidad": filtro_entidad,
            "filtro_accion": filtro_accion,
            "filtro_usuario": filtro_usuario,
            "fecha_desde": fecha_desde_str,
            "fecha_hasta": fecha_hasta_str,
            "busqueda": busqueda,
            "tiene_filtros_activos": tiene_filtros_activos,
        },
    )