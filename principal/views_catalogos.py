from django.contrib import messages
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models.deletion import ProtectedError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse

from .auditoria import registrar_auditoria
from .metricas import contar_dias_habiles
from .reglas import validar_trimestre_abierto

from .forms import (
    ROLES_BASE_SISTEMA,
    AsignacionMetaForm,
    CargoForm,
    CatalogoMetaForm,
    DelegacionForm,
    HitoForm,
    RolForm,
    SubtipoAtencionForm,
    TerritorioForm,
    TipoAtencionForm,
    TrimestreForm,
    VecinoForm,
)
from .models import (
    AsignacionMeta,
    Cargo,
    CatalogoMeta,
    Delegacion,
    Hito,
    SubtipoAtencion,
    Territorio,
    TipoAtencion,
    Trimestre,
    Vecino,
)
from .views import _contar_pendientes_trimestre, renderizar, requiere_roles, usuario_tiene_rol

CATALOGOS_COORDINACION = {"trimestres", "catalogo-metas", "asignaciones-meta"}

def _bool_txt(val, si="Sí", no="No"):
    return si if val else no


CATALOGOS_CONFIG = {
    "delegaciones": {
        "titulo": "Delegaciones Municipales",
        "singular": "Delegación",
        "tab_volver": "catalogos",
        "model": Delegacion,
        "form": DelegacionForm,
        "select_related": (),
        "columnas": ["Nombre", "Estado"],
        "fila": lambda o: [o.nombre, _bool_txt(o.activa, "Activa", "Inactiva")],
        "toggle_field": "activa",
        "invertir_toggle": False,
    },
    "territorios": {
        "titulo": "Territorios / Sectores",
        "singular": "Territorio",
        "tab_volver": "catalogos",
        "model": Territorio,
        "form": TerritorioForm,
        "select_related": ("delegacion",),
        "columnas": ["Territorio", "Delegación", "Estado"],
        "fila": lambda o: [o.nombre, o.delegacion.nombre, _bool_txt(o.activo, "Activo", "Inactivo")],
        "toggle_field": "activo",
        "invertir_toggle": False,
    },
    "cargos": {
        "titulo": "Cargos Funcionales",
        "singular": "Cargo",
        "tab_volver": "metas",
        "model": Cargo,
        "form": CargoForm,
        "select_related": (),
        "columnas": ["Cargo", "Área Social", "Meta Mínima", "Estado"],
        "fila": lambda o: [
            o.nombre,
            _bool_txt(o.es_area_social),
            f"{o.meta_minima_porcentaje}%",
            _bool_txt(o.activo, "Activo", "Inactivo"),
        ],
        "toggle_field": "activo",
        "invertir_toggle": False,
    },
    "vecinos": {
        "titulo": "Registro de Vecinos",
        "singular": "Vecino",
        "tab_volver": "catalogos",
        "model": Vecino,
        "form": VecinoForm,
        "select_related": ("territorio",),
        "columnas": ["RUT", "Nombre Completo", "Teléfono", "Territorio", "Estado"],
        "fila": lambda o: [
            o.rut,
            o.nombre_completo,
            o.telefono or "Sin fono",
            o.territorio.nombre if o.territorio else "-",
            _bool_txt(o.activo, "Activo", "Inactivo"),
        ],
        "toggle_field": "activo",
        "invertir_toggle": False,
    },
    "hitos": {
        "titulo": "Hitos Territoriales",
        "singular": "Hito",
        "tab_volver": "catalogos",
        "model": Hito,
        "form": HitoForm,
        "select_related": ("territorio", "responsable"),
        "columnas": ["Hito", "Territorio", "Responsable", "Fecha Comprometida", "Estado"],
        "fila": lambda o: [
            o.nombre,
            o.territorio.nombre,
            o.responsable.get_full_name().strip() or o.responsable.username,
            o.fecha_comprometida.strftime("%d/%m/%Y"),
            o.estado,
        ],
        "toggle_field": None,
        "invertir_toggle": False,
    },
    "tipos-atencion": {
        "titulo": "Tipos de Atención",
        "singular": "Tipo de Atención",
        "tab_volver": "catalogos",
        "model": TipoAtencion,
        "form": TipoAtencionForm,
        "select_related": (),
        "columnas": ["Nombre", "Área", "Estado"],
        "fila": lambda o: [o.nombre, o.get_area_display(), _bool_txt(o.activo, "Activo", "Inactivo")],
        "toggle_field": "activo",
        "invertir_toggle": False,
    },
    "subtipos-atencion": {
        "titulo": "Subtipos de Atención",
        "singular": "Subtipo de Atención",
        "tab_volver": "catalogos",
        "model": SubtipoAtencion,
        "form": SubtipoAtencionForm,
        "select_related": ("tipo_atencion",),
        "columnas": ["Tipo Padre", "Subtipo", "Coordinación (0 pts)", "Estado"],
        "fila": lambda o: [
            o.tipo_atencion.nombre,
            o.nombre,
            _bool_txt(o.es_coordinacion, "Sí (Sin puntaje)", "No (Pondera)"),
            _bool_txt(o.activo, "Activo", "Inactivo"),
        ],
        "toggle_field": "activo",
        "invertir_toggle": False,
    },
    "trimestres": {
        "titulo": "Trimestres de Evaluación",
        "singular": "Trimestre",
        "tab_volver": "periodos",
        "model": Trimestre,
        "form": TrimestreForm,
        "select_related": (),
        "columnas": ["Código", "Nombre", "Rango Fechas", "Días Computables / Tope", "Estado"],
        "fila": lambda o: [
            o.codigo,
            o.nombre,
            f"{o.fecha_inicio.strftime('%d/%m/%Y')} — {o.fecha_termino.strftime('%d/%m/%Y')}",
            f"{o.dias_computables} conf. ({contar_dias_habiles(o.fecha_inicio, o.fecha_termino)} hábiles) · máx {o.tope_maximo_porcentaje}%",
            _bool_txt(o.cerrado, "Cerrado", "Abierto"),
        ],
        "toggle_field": "cerrado",
        "invertir_toggle": True,
    },
    "catalogo-metas": {
        "titulo": "Catálogo General de Metas",
        "singular": "Meta de Catálogo",
        "tab_volver": "metas",
        "model": CatalogoMeta,
        "form": CatalogoMetaForm,
        "select_related": ("cargo_sugerido",),
        "columnas": ["Código", "Nombre", "Cargo Sugerido", "Tipo", "Estado"],
        "fila": lambda o: [
            o.codigo,
            o.nombre,
            o.cargo_sugerido.nombre if o.cargo_sugerido else "Cualquier cargo",
            _bool_txt(o.es_porcentual, "Porcentual (%)", "Cantidad"),
            _bool_txt(o.activa, "Activa", "Inactiva"),
        ],
        "toggle_field": "activa",
        "invertir_toggle": False,
    },
    "asignaciones-meta": {
        "titulo": "Asignación de Metas por Funcionario y Trimestre",
        "singular": "Asignación de Meta",
        "tab_volver": "metas",
        "model": AsignacionMeta,
        "form": AsignacionMetaForm,
        "select_related": ("funcionario", "trimestre", "catalogo_meta"),
        "columnas": ["Trimestre", "Funcionario", "Meta del Catálogo", "Cantidad Exigida", "Ponderación / Tope"],
        "fila": lambda o: [
            o.trimestre.codigo,
            o.funcionario.get_full_name().strip() or o.funcionario.username,
            f"{o.catalogo_meta.codigo} · {o.catalogo_meta.nombre}",
            str(o.cantidad_exigida),
            f"{o.ponderacion}% (tope {o.tope_cumplimiento}%)",
        ],
        "toggle_field": None,
        "invertir_toggle": False,
    },
    "roles": {
    "titulo": "Roles del Sistema",
    "singular": "Rol",
    "tab_volver": "catalogos",
    "model": Group,
    "form": RolForm,
    "select_related": (),
    "columnas": ["Nombre del Rol", "Usuarios Asignados"],
    "fila": lambda o: [o.name, str(o.user_set.count())],
    "toggle_field": None,
    "invertir_toggle": False,
},
}


def _get_cfg(slug: str) -> dict:
    cfg = CATALOGOS_CONFIG.get(slug)
    if not cfg:
        raise Http404("Catálogo no encontrado.")
    return cfg


def _verificar_permiso_catalogo(user, slug: str) -> None:
    """Administrador accede a todos los catálogos; Coordinador solo a Metas y Períodos."""
    es_admin = user.is_superuser or usuario_tiene_rol(user, "Administrador")
    if es_admin:
        return
    if slug in CATALOGOS_COORDINACION and usuario_tiene_rol(user, "Coordinador"):
        return
    raise PermissionDenied("No tienes permisos para administrar este catálogo.")


def _contexto_retorno_catalogo(user, slug: str, cfg: dict) -> dict:
    es_admin = user.is_superuser or usuario_tiene_rol(user, "Administrador")
    if not es_admin and usuario_tiene_rol(user, "Coordinador"):
        tab = "periodos" if slug == "trimestres" else "metas"
        return {
            "pagina": "coordinacion",
            "volver_url": f"{reverse('principal:coordinacion')}?tab={tab}",
            "volver_label": "Volver a Coordinación",
        }
    return {
        "pagina": "administracion",
        "volver_url": f"{reverse('principal:administracion')}?tab={cfg['tab_volver']}",
        "volver_label": "Volver a Administración",
    }


@requiere_roles("Coordinador", "Administrador")
def catalogo_lista(request, slug):
    cfg = _get_cfg(slug)
    _verificar_permiso_catalogo(request.user, slug)
    qs = cfg["model"].objects.all()
    if cfg["select_related"]:
        qs = qs.select_related(*cfg["select_related"])

    filas = []
    toggle_field = cfg["toggle_field"]
    invertir = cfg["invertir_toggle"]

    for obj in qs:
        if toggle_field:
            valor_actual = getattr(obj, toggle_field)
            if invertir:  # Trimestre.cerrado
                accion_label = "Reabrir" if valor_actual else "Cerrar"
                accion_clase = "btn-outline-success" if valor_actual else "btn-outline-warning"
            else:
                accion_label = "Desactivar" if valor_actual else "Activar"
                accion_clase = "btn-outline-danger" if valor_actual else "btn-outline-success"
            es_borrado = False
        else:
            accion_label = "Eliminar"
            accion_clase = "btn-outline-danger"
            es_borrado = True

        confirm_msg = ""
        if slug == "trimestres" and not obj.cerrado:
            ev_p, soc_p = _contar_pendientes_trimestre(obj)
            total_p = ev_p + soc_p
            if total_p > 0:
                confirm_msg = (
                    f"El trimestre {obj.codigo} tiene {total_p} registro(s) en estado Pendiente "
                    f"({ev_p} evidencia(s) y {soc_p} gestión(es) social(es)). "
                    "¿Deseas cerrarlo de todas formas?"
                )
            else:
                confirm_msg = (
                    f"El trimestre {obj.codigo} no tiene registros en estado Pendiente (0). "
                    "¿Confirmas su cierre en modo solo lectura?"
                )
        elif es_borrado:
            confirm_msg = "¿Seguro que deseas eliminar este registro?"

        filas.append({
            "pk": obj.pk,
            "valores": cfg["fila"](obj),
            "accion_label": accion_label,
            "accion_clase": accion_clase,
            "es_borrado": es_borrado,
            "confirm_msg": confirm_msg,
        })

    ctx_ret = _contexto_retorno_catalogo(request.user, slug, cfg)
    return renderizar(
        request,
        "principal/catalogo_lista.html",
        {
            **ctx_ret,
            "slug": slug,
            "titulo": cfg["titulo"],
            "singular": cfg["singular"],
            "tab_volver": cfg["tab_volver"],
            "columnas": cfg["columnas"],
            "filas": filas,
        },
    )


CATALOGOS_AUDITADOS = {
    "trimestres": "Trimestre",
    "catalogo-metas": "CatalogoMeta",
    "asignaciones-meta": "AsignacionMeta",
    "roles": "Rol",
}


def _snapshot_catalogo(slug: str, obj) -> dict:
    if slug == "trimestres":
        return {
            "codigo": obj.codigo,
            "nombre": obj.nombre,
            "fecha_inicio": obj.fecha_inicio.isoformat(),
            "fecha_termino": obj.fecha_termino.isoformat(),
            "dias_computables": obj.dias_computables,
            "tope_maximo_porcentaje": obj.tope_maximo_porcentaje,
            "cerrado": obj.cerrado,
        }
    if slug == "catalogo-metas":
        return {
            "codigo": obj.codigo,
            "nombre": obj.nombre,
            "cargo_sugerido": obj.cargo_sugerido.nombre if obj.cargo_sugerido else None,
            "es_porcentual": obj.es_porcentual,
            "activa": obj.activa,
        }
    if slug == "asignaciones-meta":
        return {
            "trimestre": obj.trimestre.codigo,
            "funcionario": obj.funcionario.username,
            "catalogo_meta": obj.catalogo_meta.codigo,
            "cantidad_exigida": obj.cantidad_exigida,
            "ponderacion": obj.ponderacion,
            "tope_cumplimiento": obj.tope_cumplimiento,
        }
    if slug == "roles":
        return {"name": obj.name}
    return {"valor": str(obj)}


@requiere_roles("Coordinador", "Administrador")
def catalogo_crear(request, slug):
    cfg = _get_cfg(slug)
    _verificar_permiso_catalogo(request.user, slug)
    FormClass = cfg["form"]

    if request.method == "POST":
        form = FormClass(request.POST)
        if form.is_valid():
            obj = form.save()
            if slug in CATALOGOS_AUDITADOS:
                accion_aud = (
                    "APERTURA_TRIMESTRE"
                    if (slug == "trimestres" and not obj.cerrado)
                    else ("CIERRE_TRIMESTRE" if slug == "trimestres" else ("CREACION_ROL" if slug == "roles" else "CREACION"))
                )
                registrar_auditoria(
                    usuario=request.user,
                    accion=accion_aud,
                    entidad=CATALOGOS_AUDITADOS[slug],
                    objeto_id=getattr(obj, "codigo", None) or obj.pk,
                    valor_nuevo=_snapshot_catalogo(slug, obj),
                    observacion=f"Creación de {cfg['singular']}: {obj}",
                )
            messages.success(request, f"{cfg['singular']} '{obj}' creado correctamente.")
            return redirect("principal:catalogo_lista", slug=slug)
    else:
        form = FormClass()

    ctx_ret = _contexto_retorno_catalogo(request.user, slug, cfg)
    return renderizar(
        request,
        "principal/catalogo_form.html",
        {
            **ctx_ret,
            "slug": slug,
            "titulo": f"Nuevo/a {cfg['singular']}",
            "subtitulo": cfg["titulo"],
            "form": form,
            "es_edicion": False,
        },
    )


@requiere_roles("Coordinador", "Administrador")
def catalogo_editar(request, slug, pk):
    cfg = _get_cfg(slug)
    _verificar_permiso_catalogo(request.user, slug)
    FormClass = cfg["form"]
    obj = get_object_or_404(cfg["model"], pk=pk)

    if request.method == "POST":
        snapshot_prev = _snapshot_catalogo(slug, obj) if slug in CATALOGOS_AUDITADOS else None
        cerrado_prev = getattr(obj, "cerrado", None) if slug == "trimestres" else None
        form = FormClass(request.POST, instance=obj)
        if form.is_valid():
            obj = form.save()
            if slug in CATALOGOS_AUDITADOS:
                if slug == "trimestres" and cerrado_prev is not None and cerrado_prev != obj.cerrado:
                    accion_aud = "CIERRE_TRIMESTRE" if obj.cerrado else "REAPERTURA_TRIMESTRE"
                elif slug == "roles":
                    accion_aud = "CAMBIO_ROL"
                else:
                    accion_aud = "EDICION"
                registrar_auditoria(
                    usuario=request.user,
                    accion=accion_aud,
                    entidad=CATALOGOS_AUDITADOS[slug],
                    objeto_id=getattr(obj, "codigo", None) or obj.pk,
                    valor_anterior=snapshot_prev,
                    valor_nuevo=_snapshot_catalogo(slug, obj),
                    observacion=f"Edición de {cfg['singular']}: {obj}",
                )
            messages.success(request, f"{cfg['singular']} '{obj}' actualizado correctamente.")
            return redirect("principal:catalogo_lista", slug=slug)
    else:
        form = FormClass(instance=obj)

    ctx_ret = _contexto_retorno_catalogo(request.user, slug, cfg)
    return renderizar(
        request,
        "principal/catalogo_form.html",
        {
            **ctx_ret,
            "slug": slug,
            "titulo": f"Editar {cfg['singular']}",
            "subtitulo": str(obj),
            "form": form,
            "es_edicion": True,
        },
    )


@requiere_roles("Coordinador", "Administrador")
def catalogo_accion(request, slug, pk):
    cfg = _get_cfg(slug)
    _verificar_permiso_catalogo(request.user, slug)
    if request.method != "POST":
        return redirect("principal:catalogo_lista", slug=slug)

    obj = get_object_or_404(cfg["model"], pk=pk)
    toggle_field = cfg["toggle_field"]

    if toggle_field:
        snapshot_prev = _snapshot_catalogo(slug, obj) if slug in CATALOGOS_AUDITADOS else None
        nuevo_valor = not getattr(obj, toggle_field)
        setattr(obj, toggle_field, nuevo_valor)
        obj.save(update_fields=[toggle_field])
        if cfg["invertir_toggle"]:
            estado = "cerrado" if nuevo_valor else "reabierto"
        else:
            estado = "activado" if nuevo_valor else "desactivado"

        if slug in CATALOGOS_AUDITADOS:
            if slug == "trimestres":
                accion_aud = "CIERRE_TRIMESTRE" if nuevo_valor else "REAPERTURA_TRIMESTRE"
            else:
                accion_aud = "ACTIVACION" if nuevo_valor else "DESACTIVACION"
            obs_extra = (request.POST.get("observacion") or "").strip()
            obs_final = f"{cfg['singular']} '{obj}' {estado}."
            if obs_extra:
                obs_final = f"{obs_final} Motivo: {obs_extra}"
            registrar_auditoria(
                usuario=request.user,
                accion=accion_aud,
                entidad=CATALOGOS_AUDITADOS[slug],
                objeto_id=getattr(obj, "codigo", None) or obj.pk,
                valor_anterior=snapshot_prev,
                valor_nuevo=_snapshot_catalogo(slug, obj),
                observacion=obs_final,
            )

        messages.success(request, f"{cfg['singular']} '{obj}' {estado} correctamente.")
    else:
        if slug == "asignaciones-meta":
            try:
                validar_trimestre_abierto(
                    trimestre=obj.trimestre,
                    contexto="la eliminación de asignaciones de meta",
                )
            except ValidationError as exc:
                messages.error(request, " ".join(exc.messages))
                return redirect("principal:catalogo_lista", slug=slug)

        if slug == "roles":
            if obj.name in ROLES_BASE_SISTEMA:
                messages.error(request, f"El rol base '{obj.name}' no se puede eliminar.")
                return redirect("principal:catalogo_lista", slug=slug)
            if obj.user_set.exists():
                messages.error(
                    request,
                    f"No se puede eliminar el rol '{obj.name}' porque tiene usuarios asignados.",
                )
                return redirect("principal:catalogo_lista", slug=slug)

        snapshot_prev = _snapshot_catalogo(slug, obj) if slug in CATALOGOS_AUDITADOS else None
        obj_id_aud = getattr(obj, "codigo", None) or obj.pk
        nombre = str(obj)
        try:
            obj.delete()
            if slug in CATALOGOS_AUDITADOS:
                registrar_auditoria(
                    usuario=request.user,
                    accion="ELIMINACION_ROL" if slug == "roles" else "ELIMINACION",
                    entidad=CATALOGOS_AUDITADOS[slug],
                    objeto_id=obj_id_aud,
                    valor_anterior=snapshot_prev,
                    observacion=f"Eliminación de {cfg['singular']}: {nombre}",
                )
            messages.success(request, f"{cfg['singular']} '{nombre}' eliminado correctamente.")
        except ProtectedError:
            messages.error(
                request,
                f"No se puede eliminar '{nombre}' porque tiene registros históricos asociados.",
            )

    return redirect("principal:catalogo_lista", slug=slug)