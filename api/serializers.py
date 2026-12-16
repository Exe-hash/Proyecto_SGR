import os
import re
import uuid
from typing import Optional

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from rest_framework import serializers

from principal.models import (
    AsignacionMeta,
    Compromiso,
    Delegacion,
    Evidencia,
    Hito,
    JuntaVecinos,
    SubtipoAtencion,
    Territorio,
    Trimestre,
    Vecino,
)
from principal.reglas import (
    AREA_TAREA_AUTOGESTIONADA,
    es_registro_aprobado,
    es_tarea_autogestionada,
    meta_compatible_con_funcionario,
    motivos_sin_puntaje_evidencia,
    obtener_o_actualizar_vecino,
    obtener_trimestre_activo,
    obtener_trimestre_para_fecha,
    validar_limite_diario,
    validar_semana_abierta,
    vincular_vecino_a_organizacion,
)

EXTENSIONES_FOTO_PERMITIDAS = {".jpg", ".jpeg", ".png"}
MAX_FOTO_BYTES = 5 * 1024 * 1024  # 5 MB


def _generar_codigo_unico(modelo, prefijo: str) -> str:
    for _ in range(10):
        codigo = f"{prefijo}-{uuid.uuid4().hex[:5].upper()}"
        if not modelo.objects.filter(codigo=codigo).exists():
            return codigo
    return f"{prefijo}-{uuid.uuid4().hex[:8].upper()}"


# =====================================================================
# MANTENEDOR 1: DELEGACIONES
# =====================================================================

class DelegacionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Delegacion
        fields = ["id", "nombre", "activa"]
        read_only_fields = ["id"]

    def validate_nombre(self, value: str) -> str:
        nombre_limpio = value.strip()
        if len(nombre_limpio) < 3:
            raise serializers.ValidationError(
                "El nombre de la delegación debe tener al menos 3 caracteres."
            )
        return nombre_limpio


# =====================================================================
# MANTENEDOR 2: VECINOS (DIFERENCIADO POR ROL)
# =====================================================================

class VecinoAdminSerializer(serializers.ModelSerializer):
    """Serializer completo para Administrador (incluye datos personales sensibles)."""

    territorio_nombre = serializers.SerializerMethodField()

    class Meta:
        model = Vecino
        fields = [
            "id",
            "rut",
            "nombre_completo",
            "telefono",
            "correo",
            "direccion",
            "territorio",
            "territorio_nombre",
            "activo",
            "creado_en",
        ]
        read_only_fields = ["id", "creado_en", "territorio_nombre"]

    def get_territorio_nombre(self, obj: Vecino) -> Optional[str]:
        return str(obj.territorio) if obj.territorio else None

    def validate_rut(self, value: str) -> str:
        rut_limpio = value.strip().upper()
        if not re.match(r"^[0-9.]{7,12}-[0-9K]$", rut_limpio):
            raise serializers.ValidationError(
                "Formato de RUT inválido. Use formato chileno con guion (ej. 12.345.678-9)."
            )
        return rut_limpio

    def validate_nombre_completo(self, value: str) -> str:
        nombre = value.strip()
        if len(nombre) < 3:
            raise serializers.ValidationError(
                "El nombre completo debe tener al menos 3 caracteres."
            )
        return nombre


class VecinoUsuarioSerializer(serializers.ModelSerializer):
    """Serializer restringido para Usuario: oculta RUT, teléfono, correo y dirección."""

    territorio_nombre = serializers.SerializerMethodField()

    class Meta:
        model = Vecino
        fields = [
            "id",
            "nombre_completo",
            "territorio",
            "territorio_nombre",
            "activo",
        ]
        read_only_fields = fields

    def get_territorio_nombre(self, obj: Vecino) -> Optional[str]:
        return str(obj.territorio) if obj.territorio else None


# =====================================================================
# TRANSACCIÓN: COMPROMISOS (VINCULA DELEGACIÓN + VECINO, DIFERENCIADO)
# =====================================================================

class CompromisoBaseSerializer(serializers.ModelSerializer):
    """Validaciones de negocio compartidas para la transacción Compromiso."""

    codigo = serializers.CharField(
        max_length=20,
        required=False,
        allow_blank=True,
        help_text="Código único del compromiso. Si se omite al crear, se genera automáticamente.",
    )
    delegacion_nombre = serializers.SerializerMethodField()
    vecino_nombre = serializers.SerializerMethodField()
    responsable_nombre = serializers.SerializerMethodField()

    def get_delegacion_nombre(self, obj: Compromiso) -> Optional[str]:
        return obj.territorio.nombre if obj.territorio else None

    def get_vecino_nombre(self, obj: Compromiso) -> Optional[str]:
        return obj.vecino.nombre_completo if obj.vecino else None

    def get_responsable_nombre(self, obj: Compromiso) -> str:
        nombre = obj.responsable.get_full_name().strip()
        return nombre if nombre else "Funcionario asignado"

    def validate_territorio(self, value: Delegacion) -> Delegacion:
        if not value.activa:
            raise serializers.ValidationError(
                "No se puede asociar un compromiso a una delegación inactiva."
            )
        return value

    def validate(self, attrs):
        fecha = attrs.get("fecha", getattr(self.instance, "fecha", None))
        fecha_limite = attrs.get(
            "fecha_limite", getattr(self.instance, "fecha_limite", None)
        )
        if fecha and fecha_limite and fecha_limite < fecha:
            raise serializers.ValidationError(
                {"fecha_limite": "La fecha límite no puede ser anterior a la fecha de solicitud."}
            )

        delegacion = attrs.get("territorio", getattr(self.instance, "territorio", None))
        sector = attrs.get("sector", getattr(self.instance, "sector", None))
        if delegacion and sector and sector.delegacion_id != delegacion.id:
            raise serializers.ValidationError(
                {"sector": "El territorio/sector seleccionado no pertenece a la delegación indicada."}
            )

        codigo = attrs.get("codigo")
        if not self.instance and not (codigo and codigo.strip()):
            attrs["codigo"] = f"COM-API-{uuid.uuid4().hex[:5].upper()}"
        elif codigo is not None:
            attrs["codigo"] = codigo.strip().upper()
            qs = Compromiso.objects.filter(codigo=attrs["codigo"])
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    {"codigo": "Ya existe un compromiso registrado con este código."}
                )

        return attrs


class CompromisoAdminSerializer(CompromisoBaseSerializer):
    """Serializer completo para Administrador: incluye datos de contacto sensibles."""

    vecino_rut = serializers.SerializerMethodField()
    vecino_telefono = serializers.SerializerMethodField()
    vecino_correo = serializers.SerializerMethodField()
    responsable_username = serializers.SerializerMethodField()
    responsable_email = serializers.SerializerMethodField()

    class Meta:
        model = Compromiso
        fields = [
            "id",
            "codigo",
            "titulo",
            "descripcion",
            "territorio",
            "delegacion_nombre",
            "sector",
            "vecino",
            "vecino_nombre",
            "vecino_rut",
            "vecino_telefono",
            "vecino_correo",
            "responsable",
            "responsable_nombre",
            "responsable_username",
            "responsable_email",
            "estado",
            "prioridad",
            "area",
            "solicitante",
            "fecha",
            "plazo",
            "fecha_limite",
            "actualizado_en",
        ]
        read_only_fields = [
            "id",
            "delegacion_nombre",
            "vecino_nombre",
            "vecino_rut",
            "vecino_telefono",
            "vecino_correo",
            "responsable_nombre",
            "responsable_username",
            "responsable_email",
            "actualizado_en",
        ]

    def get_vecino_rut(self, obj: Compromiso) -> Optional[str]:
        return obj.vecino.rut if obj.vecino else None

    def get_vecino_telefono(self, obj: Compromiso) -> Optional[str]:
        return obj.vecino.telefono if obj.vecino else None

    def get_vecino_correo(self, obj: Compromiso) -> Optional[str]:
        return obj.vecino.correo if obj.vecino else None

    def get_responsable_username(self, obj: Compromiso) -> str:
        return obj.responsable.get_username()

    def get_responsable_email(self, obj: Compromiso) -> str:
        return obj.responsable.email


class CompromisoUsuarioSerializer(CompromisoBaseSerializer):
    """Serializer operacional para Usuario: excluye RUT, teléfonos y correos privados."""

    class Meta:
        model = Compromiso
        fields = [
            "id",
            "codigo",
            "titulo",
            "descripcion",
            "territorio",
            "delegacion_nombre",
            "sector",
            "vecino",
            "vecino_nombre",
            "responsable",
            "responsable_nombre",
            "estado",
            "prioridad",
            "area",
            "solicitante",
            "fecha",
            "plazo",
            "fecha_limite",
            "actualizado_en",
        ]
        read_only_fields = [
            "id",
            "delegacion_nombre",
            "vecino_nombre",
            "responsable_nombre",
            "actualizado_en",
        ]


# =====================================================================
# MÓVIL ANDROID (ROL FUNCIONARIO): OPCIONES Y EVIDENCIAS
# =====================================================================

class FuncionarioResumenSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    username = serializers.CharField()
    nombre_completo = serializers.CharField()
    email = serializers.EmailField(allow_blank=True)
    rol = serializers.CharField()
    delegacion_id = serializers.IntegerField(allow_null=True)
    delegacion_nombre = serializers.CharField(allow_null=True)
    cargo_id = serializers.IntegerField(allow_null=True)
    cargo_nombre = serializers.CharField(allow_null=True)
    es_area_social = serializers.BooleanField()


class TrimestreOpcionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Trimestre
        fields = [
            "id",
            "codigo",
            "nombre",
            "fecha_inicio",
            "fecha_termino",
            "cerrado",
        ]


class AsignacionMetaOpcionSerializer(serializers.ModelSerializer):
    catalogo_meta_id = serializers.IntegerField(source="catalogo_meta.id", read_only=True)
    codigo = serializers.CharField(source="catalogo_meta.codigo", read_only=True)
    nombre = serializers.CharField(source="catalogo_meta.nombre", read_only=True)
    es_porcentual = serializers.BooleanField(source="catalogo_meta.es_porcentual", read_only=True)
    trimestre_codigo = serializers.CharField(source="trimestre.codigo", read_only=True)

    class Meta:
        model = AsignacionMeta
        fields = [
            "id",
            "catalogo_meta_id",
            "codigo",
            "nombre",
            "trimestre_id",
            "trimestre_codigo",
            "cantidad_exigida",
            "ponderacion",
            "es_porcentual",
        ]


class SubtipoAtencionOpcionSerializer(serializers.ModelSerializer):
    tipo_atencion_nombre = serializers.CharField(source="tipo_atencion.nombre", read_only=True)
    area = serializers.CharField(source="tipo_atencion.area", read_only=True)
    etiqueta = serializers.SerializerMethodField()

    class Meta:
        model = SubtipoAtencion
        fields = [
            "id",
            "nombre",
            "tipo_atencion_id",
            "tipo_atencion_nombre",
            "area",
            "es_coordinacion",
            "etiqueta",
        ]

    def get_etiqueta(self, obj: SubtipoAtencion) -> str:
        return str(obj)


class HitoOpcionSerializer(serializers.ModelSerializer):
    territorio_nombre = serializers.SerializerMethodField()

    class Meta:
        model = Hito
        fields = [
            "id",
            "nombre",
            "estado",
            "fecha_comprometida",
            "territorio_id",
            "territorio_nombre",
        ]

    def get_territorio_nombre(self, obj: Hito) -> Optional[str]:
        return str(obj.territorio) if obj.territorio else None


class OrganizacionOpcionSerializer(serializers.ModelSerializer):
    tipo_nombre = serializers.CharField(source="nombre_tipo", read_only=True)
    territorio_nombre = serializers.CharField(source="etiqueta_territorio", read_only=True)

    class Meta:
        model = JuntaVecinos
        fields = [
            "id",
            "nombre",
            "tipo_nombre",
            "territorio_id",
            "territorio_nombre",
        ]


class TerritorioOpcionSerializer(serializers.ModelSerializer):
    delegacion_nombre = serializers.CharField(source="delegacion.nombre", read_only=True)

    class Meta:
        model = Territorio
        fields = [
            "id",
            "nombre",
            "delegacion_id",
            "delegacion_nombre",
        ]


class CompromisoOpcionSerializer(serializers.ModelSerializer):
    es_autogestionada = serializers.SerializerMethodField()
    delegacion_id = serializers.IntegerField(source="territorio_id", read_only=True)
    delegacion_nombre = serializers.SerializerMethodField()
    sector_id = serializers.IntegerField(read_only=True)
    sector_nombre = serializers.SerializerMethodField()

    class Meta:
        model = Compromiso
        fields = [
            "id",
            "codigo",
            "titulo",
            "estado",
            "prioridad",
            "area",
            "fecha",
            "fecha_limite",
            "en_tubo",
            "es_autogestionada",
            "delegacion_id",
            "delegacion_nombre",
            "sector_id",
            "sector_nombre",
        ]

    def get_es_autogestionada(self, obj: Compromiso) -> bool:
        return bool(es_tarea_autogestionada(obj))

    def get_delegacion_nombre(self, obj: Compromiso) -> Optional[str]:
        return obj.territorio.nombre if obj.territorio else None

    def get_sector_nombre(self, obj: Compromiso) -> Optional[str]:
        return obj.sector.nombre if obj.sector else None


class MisOpcionesResponseSerializer(serializers.Serializer):
    funcionario = FuncionarioResumenSerializer()
    trimestre_actual = TrimestreOpcionSerializer(allow_null=True)
    fecha_actual = serializers.DateField()
    fecha_minima_semana = serializers.DateField()
    actividades_hoy = serializers.IntegerField()
    limite_diario = serializers.IntegerField()
    disponibles_hoy = serializers.IntegerField()
    asignaciones_meta = AsignacionMetaOpcionSerializer(many=True)
    subtipos_atencion = SubtipoAtencionOpcionSerializer(many=True)
    hitos = HitoOpcionSerializer(many=True)
    organizaciones = OrganizacionOpcionSerializer(many=True)
    territorios = TerritorioOpcionSerializer(many=True)
    compromisos_abiertos = CompromisoOpcionSerializer(many=True)


class EvidenciaMovilSerializer(serializers.ModelSerializer):
    """Representación de solo lectura de una evidencia para el Funcionario en Android."""

    observacion_revision = serializers.SerializerMethodField()
    revisor_nombre = serializers.SerializerMethodField()
    puntaje_valido = serializers.IntegerField(read_only=True)
    motivos_sin_puntaje = serializers.SerializerMethodField()
    es_autogestionada = serializers.SerializerMethodField()
    subtipo_atencion_nombre = serializers.SerializerMethodField()
    asignacion_meta_nombre = serializers.SerializerMethodField()
    hito_nombre = serializers.SerializerMethodField()
    trimestre_codigo = serializers.SerializerMethodField()
    compromiso_vinculado_codigo = serializers.SerializerMethodField()
    archivo_url = serializers.SerializerMethodField()

    class Meta:
        model = Evidencia
        fields = [
            "id",
            "codigo",
            "fecha_registro",
            "item_medir",
            "solicitud",
            "accion",
            "estado",
            "observacion_revision",
            "revisor_nombre",
            "fecha_revision",
            "puntaje_valido",
            "motivos_sin_puntaje",
            "es_autogestionada",
            "es_usuario_delegado",
            "contacto_nombre",
            "contacto_telefono",
            "subtipo_atencion_id",
            "subtipo_atencion_nombre",
            "asignacion_meta_id",
            "asignacion_meta_nombre",
            "hito_id",
            "hito_nombre",
            "trimestre_id",
            "trimestre_codigo",
            "compromiso_vinculado_id",
            "compromiso_vinculado_codigo",
            "archivo_url",
        ]
        read_only_fields = fields

    def get_observacion_revision(self, obj: Evidencia) -> str:
        return obj.observacion_revision or obj.observacion or ""

    def get_revisor_nombre(self, obj: Evidencia) -> Optional[str]:
        if not obj.revisor:
            return None
        nombre = obj.revisor.get_full_name().strip()
        return nombre or obj.revisor.get_username()

    def get_motivos_sin_puntaje(self, obj: Evidencia) -> list[str]:
        return motivos_sin_puntaje_evidencia(obj)

    def get_es_autogestionada(self, obj: Evidencia) -> bool:
        return bool(es_tarea_autogestionada(obj.compromiso_vinculado))

    def get_subtipo_atencion_nombre(self, obj: Evidencia) -> Optional[str]:
        return str(obj.subtipo_atencion) if obj.subtipo_atencion else None

    def get_asignacion_meta_nombre(self, obj: Evidencia) -> Optional[str]:
        return obj.asignacion_meta.catalogo_meta.nombre if obj.asignacion_meta else None

    def get_hito_nombre(self, obj: Evidencia) -> Optional[str]:
        return obj.hito.nombre if obj.hito else None

    def get_trimestre_codigo(self, obj: Evidencia) -> Optional[str]:
        return obj.trimestre.codigo if obj.trimestre else None

    def get_compromiso_vinculado_codigo(self, obj: Evidencia) -> Optional[str]:
        return obj.compromiso_vinculado.codigo if obj.compromiso_vinculado else None

    def get_archivo_url(self, obj: Evidencia) -> Optional[str]:
        if not obj.fotografia:
            return None
        ruta = reverse("api:evidencia-archivo", kwargs={"pk": obj.pk})
        request = self.context.get("request")
        return request.build_absolute_uri(ruta) if request else ruta


class EvidenciaMovilCreateSerializer(serializers.Serializer):
    """Creación de evidencia vía multipart/form-data desde la app Android."""

    fecha_registro = serializers.DateField(
        required=False,
        allow_null=True,
        help_text="Fecha de la actividad (YYYY-MM-DD). Si se omite, se usa la fecha actual.",
    )
    solicitud = serializers.CharField(
        required=True,
        allow_blank=False,
        help_text="Actividad, solicitud o problema atendido en terreno.",
    )
    accion = serializers.CharField(
        required=True,
        allow_blank=False,
        help_text="Acción realizada por el funcionario.",
    )
    fotografia = serializers.ImageField(
        required=True,
        help_text="Fotografía obligatoria de respaldo (JPG/PNG, máx. 5 MB).",
    )
    rut_vecino = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=15,
    )
    contacto_nombre = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=100,
    )
    contacto_telefono = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=50,
    )
    asignacion_meta = serializers.PrimaryKeyRelatedField(
        queryset=AsignacionMeta.objects.select_related(
            "catalogo_meta", "catalogo_meta__cargo_sugerido", "trimestre"
        ),
        required=False,
        allow_null=True,
    )
    subtipo_atencion = serializers.PrimaryKeyRelatedField(
        queryset=SubtipoAtencion.objects.filter(activo=True).select_related("tipo_atencion"),
        required=False,
        allow_null=True,
    )
    hito = serializers.PrimaryKeyRelatedField(
        queryset=Hito.objects.exclude(estado="Suspendido"),
        required=False,
        allow_null=True,
    )
    sector = serializers.PrimaryKeyRelatedField(
        queryset=Territorio.objects.filter(activo=True),
        required=False,
        allow_null=True,
    )
    junta_vecinos = serializers.PrimaryKeyRelatedField(
        queryset=JuntaVecinos.objects.filter(activa=True),
        required=False,
        allow_null=True,
    )
    compromiso_vinculado = serializers.PrimaryKeyRelatedField(
        queryset=Compromiso.objects.all(),
        required=False,
        allow_null=True,
        help_text=(
            "ID de un compromiso abierto asignado al funcionario. "
            "Si es una tarea autoasignada, se registra como respaldo sin sumar puntaje; "
            "si fue asignada por un Delegado, contabiliza puntaje al ser aprobada."
        ),
    )
    crear_compromiso = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Si es true, deriva automáticamente un Compromiso en el Tubo de Seguimiento.",
    )
    delegacion_compromiso = serializers.PrimaryKeyRelatedField(
        queryset=Delegacion.objects.filter(activa=True),
        required=False,
        allow_null=True,
    )
    fecha_limite_compromiso = serializers.DateField(
        required=False,
        allow_null=True,
    )
    area_compromiso = serializers.CharField(
        required=False,
        allow_blank=True,
        default="Gestión territorial",
        max_length=100,
    )
    prioridad_compromiso = serializers.ChoiceField(
        choices=[opcion[0] for opcion in Compromiso.PRIORIDAD_CHOICES],
        required=False,
        default="Media",
    )

    def to_internal_value(self, data):
        if hasattr(data, "keys"):
            campos_opcionales_vacios = {
                "fecha_registro",
                "fecha_limite_compromiso",
                "asignacion_meta",
                "subtipo_atencion",
                "hito",
                "sector",
                "junta_vecinos",
                "compromiso_vinculado",
                "delegacion_compromiso",
            }
            datos_limpios = {}
            for clave in data.keys():
                valor = data.get(clave)
                if clave in campos_opcionales_vacios and isinstance(valor, str) and not valor.strip():
                    datos_limpios[clave] = None
                else:
                    datos_limpios[clave] = valor
            data = datos_limpios
        return super().to_internal_value(data)

    def validate_solicitud(self, value: str) -> str:
        limpio = value.strip()
        if not limpio:
            raise serializers.ValidationError("Debes indicar la actividad o solicitud realizada.")
        return limpio

    def validate_accion(self, value: str) -> str:
        limpio = value.strip()
        if not limpio:
            raise serializers.ValidationError("Debes indicar la acción realizada.")
        return limpio

    def validate_fotografia(self, value):
        ext = os.path.splitext(value.name or "")[1].lower()
        if ext not in EXTENSIONES_FOTO_PERMITIDAS:
            permitidas_txt = ", ".join(sorted(EXTENSIONES_FOTO_PERMITIDAS))
            raise serializers.ValidationError(
                f"Formato de archivo no permitido ({ext or 'desconocido'}). Use: {permitidas_txt}."
            )
        if value.size > MAX_FOTO_BYTES:
            raise serializers.ValidationError(
                "El archivo supera el tamaño máximo permitido de 5 MB."
            )
        return value

    def validate(self, attrs):
        request = self.context["request"]
        usuario = request.user
        hoy = timezone.localdate()
        fecha_reg = attrs.get("fecha_registro") or hoy
        attrs["fecha_registro"] = fecha_reg

        # Regla 4 (cierre semanal automático) + bloqueo de trimestres cerrados (HU-28)
        try:
            validar_semana_abierta(fecha_reg, hoy=hoy)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"fecha_registro": list(exc.messages)})

        # Regla 3 (tope diario de 7 actividades: evidencias + gestiones sociales)
        try:
            validar_limite_diario(usuario, fecha_reg)
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"non_field_errors": list(exc.messages)})

        asignacion_meta = attrs.get("asignacion_meta")
        if asignacion_meta is not None:
            if asignacion_meta.funcionario_id != usuario.id:
                raise serializers.ValidationError(
                    {"asignacion_meta": "La asignación de meta seleccionada no pertenece al funcionario autenticado."}
                )
            if asignacion_meta.trimestre.cerrado:
                raise serializers.ValidationError(
                    {"asignacion_meta": f"El trimestre '{asignacion_meta.trimestre.codigo}' asociado a esta meta está cerrado."}
                )
            if not asignacion_meta.catalogo_meta.activa:
                raise serializers.ValidationError(
                    {"asignacion_meta": "La meta seleccionada no se encuentra activa en el catálogo."}
                )
            trimestre_esperado = obtener_trimestre_para_fecha(fecha_reg) or obtener_trimestre_activo(hoy=hoy)
            if trimestre_esperado is not None and asignacion_meta.trimestre_id != trimestre_esperado.id:
                raise serializers.ValidationError(
                    {"asignacion_meta": f"La asignación de meta debe corresponder al trimestre activo ({trimestre_esperado.codigo})."}
                )
            if not meta_compatible_con_funcionario(asignacion_meta.catalogo_meta, usuario):
                raise serializers.ValidationError(
                    {"asignacion_meta": "La meta seleccionada no corresponde al área de tu cargo."}
                )

        compromiso_vinculado = attrs.get("compromiso_vinculado")
        if compromiso_vinculado is not None:
            if compromiso_vinculado.responsable_id != usuario.id:
                raise serializers.ValidationError(
                    {"compromiso_vinculado": "El compromiso seleccionado no pertenece al funcionario autenticado."}
                )
            if compromiso_vinculado.estado in ("Completado", "Rechazado"):
                raise serializers.ValidationError(
                    {"compromiso_vinculado": "El compromiso seleccionado ya se encuentra cerrado."}
                )
            ev_previa = Evidencia.objects.filter(compromiso_vinculado=compromiso_vinculado).first()
            if ev_previa is not None and es_registro_aprobado(ev_previa.estado):
                raise serializers.ValidationError(
                    {"compromiso_vinculado": "El compromiso seleccionado ya cuenta con una evidencia aprobada."}
                )
            if ev_previa is not None and ev_previa.estado != "Rechazada":
                raise serializers.ValidationError(
                    {"compromiso_vinculado": "Este compromiso ya tiene una evidencia pendiente en verificación."}
                )

        if attrs.get("crear_compromiso") and compromiso_vinculado is None:
            fecha_lim = attrs.get("fecha_limite_compromiso") or fecha_reg
            if fecha_lim < fecha_reg:
                raise serializers.ValidationError(
                    {"fecha_limite_compromiso": "La fecha límite del compromiso no puede ser anterior a la fecha de registro."}
                )
            attrs["fecha_limite_compromiso"] = fecha_lim

            perfil = getattr(usuario, "perfil", None)
            delegacion = (
                attrs.get("delegacion_compromiso")
                or (perfil.delegacion if perfil and perfil.delegacion and perfil.delegacion.activa else None)
                or Delegacion.objects.filter(activa=True).first()
            )
            if delegacion is None:
                raise serializers.ValidationError(
                    {"delegacion_compromiso": "No existe una delegación activa disponible para derivar el compromiso."}
                )
            sector = attrs.get("sector")
            if sector and sector.delegacion_id != delegacion.id:
                raise serializers.ValidationError(
                    {"sector": "El territorio/sector seleccionado no pertenece a la delegación del compromiso."}
                )
            attrs["_delegacion_resuelta"] = delegacion

        return attrs

    @transaction.atomic
    def create(self, validated_data):
        request = self.context["request"]
        usuario = request.user

        fecha_reg = validated_data["fecha_registro"]
        solicitud = validated_data["solicitud"]
        accion = validated_data["accion"]
        fotografia = validated_data["fotografia"]
        rut_vecino = (validated_data.get("rut_vecino") or "").strip()
        contacto_nombre = (validated_data.get("contacto_nombre") or "").strip()
        contacto_telefono = (validated_data.get("contacto_telefono") or "").strip()
        asignacion_meta = validated_data.get("asignacion_meta")
        subtipo_atencion = validated_data.get("subtipo_atencion")
        hito = validated_data.get("hito")
        sector = validated_data.get("sector")
        junta_vecinos = validated_data.get("junta_vecinos")
        compromiso_vinculado = validated_data.get("compromiso_vinculado")

        trimestre_obj = obtener_trimestre_para_fecha(fecha_reg)

        vecino_obj = obtener_o_actualizar_vecino(
            rut=rut_vecino,
            nombre=contacto_nombre,
            telefono=contacto_telefono,
            territorio=sector,
        )
        vincular_vecino_a_organizacion(vecino_obj, junta_vecinos.id if junta_vecinos else None)
        if vecino_obj:
            if not contacto_nombre:
                contacto_nombre = vecino_obj.nombre_completo
            if not contacto_telefono:
                contacto_telefono = vecino_obj.telefono

        item_medir_txt = (
            asignacion_meta.catalogo_meta.nombre
            if asignacion_meta
            else (subtipo_atencion.nombre if subtipo_atencion else "Actividad territorial")
        )[:150]

        codigo_evi = _generar_codigo_unico(Evidencia, "EVI")
        nueva_evidencia = Evidencia(
            codigo=codigo_evi,
            funcionario=usuario,
            estado="Pendiente",
            fecha_registro=fecha_reg,
            item_medir=item_medir_txt,
            solicitud=solicitud,
            accion=accion,
            vecino=vecino_obj,
            contacto_nombre=contacto_nombre or None,
            contacto_telefono=contacto_telefono or None,
            subtipo_atencion=subtipo_atencion,
            hito=hito,
            trimestre=trimestre_obj,
            es_usuario_delegado=False,
            fotografia=fotografia,
            asignacion_meta=asignacion_meta,
        )

        if compromiso_vinculado is not None:
            ev_previa = Evidencia.objects.filter(compromiso_vinculado=compromiso_vinculado).first()
            if ev_previa is not None and ev_previa.estado == "Rechazada":
                ev_previa.compromiso_vinculado = None
                ev_previa.save(update_fields=["compromiso_vinculado"])
            nueva_evidencia.compromiso_vinculado = compromiso_vinculado
        elif validated_data.get("crear_compromiso"):
            delegacion = validated_data["_delegacion_resuelta"]
            fecha_lim = validated_data["fecha_limite_compromiso"]
            area_comp = (validated_data.get("area_compromiso") or "Gestión territorial").strip() or "Gestión territorial"
            if area_comp == AREA_TAREA_AUTOGESTIONADA:
                area_comp = "Gestión territorial"
            prioridad_comp = validated_data.get("prioridad_compromiso") or "Media"
            codigo_com = _generar_codigo_unico(Compromiso, "COM")

            nuevo_compromiso = Compromiso.objects.create(
                codigo=codigo_com,
                titulo=solicitud[:250],
                descripcion=accion,
                territorio=delegacion,
                sector=sector,
                vecino=vecino_obj,
                responsable=usuario,
                creado_por=usuario,
                trimestre=trimestre_obj,
                prioridad=prioridad_comp,
                en_tubo=True,
                area=area_comp,
                solicitante=contacto_nombre or "Sin especificar",
                fecha=fecha_reg,
                plazo=fecha_lim.strftime("%Y-%m-%d"),
                fecha_limite=fecha_lim,
            )
            nueva_evidencia.compromiso_vinculado = nuevo_compromiso

        nueva_evidencia.save()
        return nueva_evidencia