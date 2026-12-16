import mimetypes

from django.db.models import Q
from django.http import FileResponse
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample,
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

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
    LIMITE_DIARIO_ACTIVIDADES,
    contar_actividades_del_dia,
    es_registro_aprobado,
    fecha_minima_semana_abierta,
    obtener_asignaciones_meta_activas,
    obtener_trimestre_activo,
)

from .permissions import (
    EsAdminOLECTURA,
    EsFuncionario,
    PermisoCompromisoPorRol,
    es_administrador,
)
from .serializers import (
    CompromisoAdminSerializer,
    CompromisoUsuarioSerializer,
    DelegacionSerializer,
    EvidenciaMovilCreateSerializer,
    EvidenciaMovilSerializer,
    MisOpcionesResponseSerializer,
    VecinoAdminSerializer,
    VecinoUsuarioSerializer,
)


# =====================================================================
# MANTENEDOR 1: DELEGACIONES
# =====================================================================

@extend_schema_view(
    list=extend_schema(
        tags=["Mantenedor 1 - Delegaciones"],
        summary="Listar delegaciones municipales",
        description="Retorna todas las delegaciones registradas. Accesible para Administrador y Usuario autenticado.",
        responses={
            200: DelegacionSerializer(many=True),
            401: OpenApiResponse(description="Token JWT ausente o inválido."),
        },
    ),
    create=extend_schema(
        tags=["Mantenedor 1 - Delegaciones"],
        summary="Crear nueva delegación",
        description="Registra una delegación municipal. Requiere perfil Administrador.",
        request=DelegacionSerializer,
        responses={
            201: DelegacionSerializer,
            400: OpenApiResponse(description="Datos inválidos o nombre duplicado."),
            401: OpenApiResponse(description="No autenticado."),
            403: OpenApiResponse(description="Acceso denegado (requiere Administrador)."),
        },
        examples=[
            OpenApiExample(
                "Crear delegación",
                value={"nombre": "Delegación Las Compañías", "activa": True},
                request_only=True,
            ),
            OpenApiExample(
                "Delegación creada",
                value={"id": 10, "nombre": "Delegación Las Compañías", "activa": True},
                response_only=True,
                status_codes=["201"],
            ),
        ],
    ),
    retrieve=extend_schema(
        tags=["Mantenedor 1 - Delegaciones"],
        summary="Consultar delegación por ID",
        description="Obtiene el detalle de una delegación específica.",
        responses={
            200: DelegacionSerializer,
            401: OpenApiResponse(description="No autenticado."),
            404: OpenApiResponse(description="Delegación no encontrada."),
        },
    ),
    update=extend_schema(
        tags=["Mantenedor 1 - Delegaciones"],
        summary="Actualizar delegación",
        description="Modifica los datos de una delegación existente. Requiere perfil Administrador.",
        request=DelegacionSerializer,
        responses={
            200: DelegacionSerializer,
            400: OpenApiResponse(description="Datos inválidos."),
            403: OpenApiResponse(description="Acceso denegado (requiere Administrador)."),
            404: OpenApiResponse(description="Delegación no encontrada."),
        },
        examples=[
            OpenApiExample(
                "Actualizar delegación",
                value={"nombre": "Delegación Las Compañías Norte", "activa": True},
                request_only=True,
            ),
        ],
    ),
    destroy=extend_schema(
        tags=["Mantenedor 1 - Delegaciones"],
        summary="Eliminar delegación",
        description=(
            "Elimina una delegación si no tiene territorios, usuarios ni compromisos asociados. "
            "Requiere perfil Administrador."
        ),
        responses={
            200: OpenApiResponse(description="Delegación eliminada correctamente."),
            403: OpenApiResponse(description="Acceso denegado (requiere Administrador)."),
            404: OpenApiResponse(description="Delegación no encontrada."),
            409: OpenApiResponse(description="Conflicto: la delegación posee registros asociados."),
        },
    ),
)
class DelegacionViewSet(viewsets.ModelViewSet):
    queryset = Delegacion.objects.all().order_by("id")
    serializer_class = DelegacionSerializer
    permission_classes = [EsAdminOLECTURA]
    http_method_names = ["get", "post", "put", "delete", "head", "options"]

    def destroy(self, request, *args, **kwargs):
        instancia = self.get_object()
        registro_id = instancia.id
        nombre = instancia.nombre
        instancia.delete()
        return Response(
            {
                "error": False,
                "codigo_http": status.HTTP_200_OK,
                "mensaje": f"Delegación '{nombre}' eliminada correctamente.",
                "id": registro_id,
            },
            status=status.HTTP_200_OK,
        )


# =====================================================================
# MANTENEDOR 2: VECINOS
# =====================================================================

@extend_schema_view(
    list=extend_schema(
        tags=["Mantenedor 2 - Vecinos"],
        summary="Listar vecinos registrados",
        description=(
            "Retorna el listado de vecinos aplicando protección de datos sensibles según rol:\n"
            "- **Administrador:** visualiza todos los campos (`rut`, `telefono`, `correo`, `direccion`).\n"
            "- **Usuario:** visualiza únicamente campos públicos/operacionales (`id`, `nombre_completo`, `territorio`, `activo`)."
        ),
        responses={
            200: VecinoAdminSerializer(many=True),
            401: OpenApiResponse(description="No autenticado."),
        },
    ),
    create=extend_schema(
        tags=["Mantenedor 2 - Vecinos"],
        summary="Registrar nuevo vecino",
        description="Crea un registro ciudadano validando formato y unicidad de RUT. Requiere perfil Administrador.",
        request=VecinoAdminSerializer,
        responses={
            201: VecinoAdminSerializer,
            400: OpenApiResponse(description="RUT inválido, duplicado o datos incompletos."),
            403: OpenApiResponse(description="Acceso denegado (requiere Administrador)."),
        },
        examples=[
            OpenApiExample(
                "Crear vecino",
                value={
                    "rut": "18.456.789-2",
                    "nombre_completo": "María José Rojas Pérez",
                    "telefono": "+56 9 8765 4321",
                    "correo": "maria.rojas@ejemplo.cl",
                    "direccion": "Av. Colo Colo 450, La Serena",
                    "territorio": 1,
                    "activo": True,
                },
                request_only=True,
            ),
        ],
    ),
    retrieve=extend_schema(
        tags=["Mantenedor 2 - Vecinos"],
        summary="Consultar vecino por ID",
        description="Retorna los datos de un vecino filtrando información sensible si el token corresponde al perfil Usuario.",
        responses={
            200: VecinoAdminSerializer,
            401: OpenApiResponse(description="No autenticado."),
            404: OpenApiResponse(description="Vecino no encontrado."),
        },
    ),
    update=extend_schema(
        tags=["Mantenedor 2 - Vecinos"],
        summary="Actualizar vecino",
        description="Modifica los datos de un vecino existente. Requiere perfil Administrador.",
        request=VecinoAdminSerializer,
        responses={
            200: VecinoAdminSerializer,
            400: OpenApiResponse(description="Datos inválidos."),
            403: OpenApiResponse(description="Acceso denegado (requiere Administrador)."),
            404: OpenApiResponse(description="Vecino no encontrado."),
        },
    ),
    destroy=extend_schema(
        tags=["Mantenedor 2 - Vecinos"],
        summary="Eliminar vecino",
        description="Elimina un registro de vecino por ID. Requiere perfil Administrador.",
        responses={
            200: OpenApiResponse(description="Vecino eliminado correctamente."),
            403: OpenApiResponse(description="Acceso denegado (requiere Administrador)."),
            404: OpenApiResponse(description="Vecino no encontrado."),
        },
    ),
)
class VecinoViewSet(viewsets.ModelViewSet):
    queryset = Vecino.objects.select_related("territorio", "territorio__delegacion").order_by("id")
    permission_classes = [EsAdminOLECTURA]
    http_method_names = ["get", "post", "put", "delete", "head", "options"]

    def get_serializer_class(self):
        if getattr(self, "swagger_fake_view", False):
            return VecinoAdminSerializer
        if es_administrador(self.request.user):
            return VecinoAdminSerializer
        return VecinoUsuarioSerializer

    def destroy(self, request, *args, **kwargs):
        instancia = self.get_object()
        registro_id = instancia.id
        nombre = instancia.nombre_completo
        instancia.delete()
        return Response(
            {
                "error": False,
                "codigo_http": status.HTTP_200_OK,
                "mensaje": f"Vecino '{nombre}' eliminado correctamente.",
                "id": registro_id,
            },
            status=status.HTTP_200_OK,
        )


# =====================================================================
# TRANSACCIÓN DEL NEGOCIO: COMPROMISOS
# =====================================================================

@extend_schema_view(
    list=extend_schema(
        tags=["Transacción - Compromisos"],
        summary="Listar compromisos municipales",
        description=(
            "Lista compromisos vinculando Delegación (Mantenedor 1) y Vecino (Mantenedor 2):\n"
            "- **Administrador:** visualiza todos los campos, incluyendo RUT/teléfono/correo del vecino y correo/RUT del responsable.\n"
            "- **Usuario:** visualiza solo los datos operacionales necesarios, ocultando información de contacto privada."
        ),
        responses={
            200: CompromisoAdminSerializer(many=True),
            401: OpenApiResponse(description="No autenticado."),
        },
    ),
    create=extend_schema(
        tags=["Transacción - Compromisos"],
        summary="Registrar nuevo compromiso",
        description=(
            "Crea un compromiso asociándolo a una Delegación activa y a un Vecino. "
            "Accesible para Administrador y Usuario autenticado."
        ),
        request=CompromisoAdminSerializer,
        responses={
            201: CompromisoAdminSerializer,
            400: OpenApiResponse(description="Error de validación en fechas, código o delegación."),
            401: OpenApiResponse(description="No autenticado."),
        },
        examples=[
            OpenApiExample(
                "Crear compromiso",
                value={
                    "codigo": "COM-2026-901",
                    "titulo": "Reparación de luminaria en Plaza Central",
                    "descripcion": "Se coordina cuadrilla eléctrica municipal para reposición de foco LED.",
                    "territorio": 1,
                    "vecino": 1,
                    "responsable": 1,
                    "estado": "Pendiente",
                    "prioridad": "Alta",
                    "area": "Gestión Territorial",
                    "solicitante": "Junta de Vecinos Sector Antena",
                    "fecha": "2026-12-02",
                    "plazo": "15 DÍAS",
                    "fecha_limite": "2026-12-17",
                },
                request_only=True,
            ),
        ],
    ),
    retrieve=extend_schema(
        tags=["Transacción - Compromisos"],
        summary="Consultar compromiso por ID",
        description="Retorna el detalle de un compromiso aplicando el filtro de datos sensibles correspondiente al rol del token.",
        responses={
            200: CompromisoAdminSerializer,
            401: OpenApiResponse(description="No autenticado."),
            404: OpenApiResponse(description="Compromiso no encontrado."),
        },
    ),
    update=extend_schema(
        tags=["Transacción - Compromisos"],
        summary="Actualizar compromiso",
        description="Modifica estado, prioridad, plazos o datos del compromiso. Accesible para Administrador y Usuario autenticado.",
        request=CompromisoAdminSerializer,
        responses={
            200: CompromisoAdminSerializer,
            400: OpenApiResponse(description="Error de validación."),
            401: OpenApiResponse(description="No autenticado."),
            404: OpenApiResponse(description="Compromiso no encontrado."),
        },
    ),
    destroy=extend_schema(
        tags=["Transacción - Compromisos"],
        summary="Eliminar compromiso",
        description="Elimina un compromiso por ID. Operación restringida exclusivamente al perfil Administrador.",
        responses={
            200: OpenApiResponse(description="Compromiso eliminado correctamente."),
            403: OpenApiResponse(description="Acceso denegado (solo Administrador puede eliminar compromisos)."),
            404: OpenApiResponse(description="Compromiso no encontrado."),
        },
    ),
)
class CompromisoViewSet(viewsets.ModelViewSet):
    queryset = (
        Compromiso.objects.select_related("territorio", "sector", "vecino", "responsable")
        .order_by("-fecha", "-id")
    )
    permission_classes = [PermisoCompromisoPorRol]
    http_method_names = ["get", "post", "put", "delete", "head", "options"]

    def get_serializer_class(self):
        if getattr(self, "swagger_fake_view", False):
            return CompromisoAdminSerializer
        if es_administrador(self.request.user):
            return CompromisoAdminSerializer
        return CompromisoUsuarioSerializer

    def perform_create(self, serializer):
        serializer.save(creado_por=self.request.user)

    def destroy(self, request, *args, **kwargs):
        instancia = self.get_object()
        registro_id = instancia.id
        codigo = instancia.codigo
        instancia.delete()
        return Response(
            {
                "error": False,
                "codigo_http": status.HTTP_200_OK,
                "mensaje": f"Compromiso '{codigo}' eliminado correctamente.",
                "id": registro_id,
            },
            status=status.HTTP_200_OK,
        )


# =====================================================================
# APP ANDROID (EXCLUSIVO ROL FUNCIONARIO): OPCIONES Y EVIDENCIAS
# =====================================================================

class MisOpcionesAPIView(APIView):
    """Retorna el contexto y los catálogos activos para poblar los Spinner de Android."""

    permission_classes = [EsFuncionario]

    @extend_schema(
        tags=["App Android (Funcionario) - Opciones"],
        summary="Obtener perfil, trimestre activo, cupo diario y catálogos para Android",
        description=(
            "Endpoint exclusivo para el rol **Funcionario**. Devuelve los datos del usuario "
            "autenticado, trimestre abierto actual, contador diario (`actividades_hoy` / "
            "`limite_diario`), asignaciones de metas vigentes del funcionario, subtipos de "
            "atención activos, hitos activos, organizaciones activas, territorios activos y "
            "todos sus compromisos/tareas pendientes (`compromisos_abiertos`, tanto `en_tubo=True` "
            "como `en_tubo=False`, con bandera `es_autogestionada`)."
        ),
        responses={
            200: MisOpcionesResponseSerializer,
            401: OpenApiResponse(description="Token JWT ausente o inválido."),
            403: OpenApiResponse(description="Acceso denegado (solo rol Funcionario)."),
        },
    )
    def get(self, request):
        usuario = request.user
        hoy = timezone.localdate()
        perfil = getattr(usuario, "perfil", None)

        trimestre_actual = obtener_trimestre_activo(hoy=hoy)

        actividades_hoy = contar_actividades_del_dia(usuario, hoy)
        disponibles_hoy = max(0, LIMITE_DIARIO_ACTIVIDADES - actividades_hoy)

        asignaciones_qs = obtener_asignaciones_meta_activas(
            usuario,
            trimestre=trimestre_actual,
            hoy=hoy,
        )

        subtipos_qs = (
            SubtipoAtencion.objects.filter(activo=True, tipo_atencion__activo=True)
            .select_related("tipo_atencion")
            .order_by("tipo_atencion__nombre", "nombre")
        )
        hitos_qs = (
            Hito.objects.exclude(estado="Suspendido")
            .select_related("territorio", "territorio__delegacion")
            .order_by("-fecha_comprometida", "nombre")
        )
        organizaciones_qs = (
            JuntaVecinos.objects.filter(activa=True)
            .select_related("tipo", "territorio", "territorio__delegacion")
            .order_by("nombre")
        )
        territorios_qs = (
            Territorio.objects.filter(activo=True, delegacion__activa=True)
            .select_related("delegacion")
            .order_by("delegacion__nombre", "nombre")
        )
        compromisos_qs = (
            Compromiso.objects.filter(responsable=usuario)
            .exclude(estado__in=["Completado", "Rechazado"])
            .select_related("territorio", "sector", "creado_por", "evidencia_origen")
            .prefetch_related("gestiones_sociales_origen")
            .order_by("fecha_limite", "-fecha", "-id")
        )
        compromisos_abiertos = []
        for comp in compromisos_qs:
            try:
                ev_origen = comp.evidencia_origen
            except Evidencia.DoesNotExist:
                ev_origen = None
            if ev_origen is not None and es_registro_aprobado(ev_origen.estado):
                continue
            if any(es_registro_aprobado(g.validacion) for g in comp.gestiones_sociales_origen.all()):
                continue
            compromisos_abiertos.append(comp)

        payload = {
            "funcionario": {
                "id": usuario.id,
                "username": usuario.get_username(),
                "nombre_completo": usuario.get_full_name().strip() or usuario.get_username(),
                "email": usuario.email or "",
                "rol": "Funcionario",
                "delegacion_id": perfil.delegacion_id if perfil else None,
                "delegacion_nombre": perfil.delegacion.nombre if perfil and perfil.delegacion else None,
                "cargo_id": perfil.cargo_id if perfil else None,
                "cargo_nombre": perfil.cargo.nombre if perfil and perfil.cargo else None,
                "es_area_social": bool(perfil.cargo.es_area_social) if perfil and perfil.cargo else False,
            },
            "trimestre_actual": trimestre_actual,
            "fecha_actual": hoy,
            "fecha_minima_semana": fecha_minima_semana_abierta(hoy),
            "actividades_hoy": actividades_hoy,
            "limite_diario": LIMITE_DIARIO_ACTIVIDADES,
            "disponibles_hoy": disponibles_hoy,
            "asignaciones_meta": asignaciones_qs,
            "subtipos_atencion": subtipos_qs,
            "hitos": hitos_qs,
            "organizaciones": organizaciones_qs,
            "territorios": territorios_qs,
            "compromisos_abiertos": compromisos_abiertos,
        }
        serializer = MisOpcionesResponseSerializer(payload)
        return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema_view(
    list=extend_schema(
        tags=["App Android (Funcionario) - Evidencias"],
        summary="Listar mis evidencias",
        description=(
            "Lista únicamente las evidencias registradas por el **Funcionario** autenticado, "
            "ordenadas por fecha descendente, con estado de verificación, observación del "
            "revisor, puntaje válido y URL protegida de descarga."
        ),
        parameters=[
            OpenApiParameter(
                name="estado",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtra por estado exacto (Pendiente, Aprobada, Rechazada, Solicitud de más antecedentes).",
            ),
            OpenApiParameter(
                name="trimestre",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Filtra por ID de trimestre.",
            ),
            OpenApiParameter(
                name="q",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Búsqueda por código, ítem, solicitud o acción.",
            ),
        ],
        responses={
            200: EvidenciaMovilSerializer(many=True),
            401: OpenApiResponse(description="Token JWT ausente o inválido."),
            403: OpenApiResponse(description="Acceso denegado (solo rol Funcionario)."),
        },
    ),
    retrieve=extend_schema(
        tags=["App Android (Funcionario) - Evidencias"],
        summary="Consultar detalle de una evidencia propia",
        description="Retorna el detalle de una evidencia si pertenece al Funcionario autenticado (403 en caso contrario).",
        responses={
            200: EvidenciaMovilSerializer,
            401: OpenApiResponse(description="Token JWT ausente o inválido."),
            403: OpenApiResponse(description="Acceso denegado (evidencia de otro funcionario o rol no autorizado)."),
            404: OpenApiResponse(description="Evidencia no encontrada."),
        },
    ),
    create=extend_schema(
        tags=["App Android (Funcionario) - Evidencias"],
        summary="Registrar nueva evidencia con fotografía (multipart/form-data)",
        description=(
            "Crea una evidencia para el Funcionario autenticado recibiendo `multipart/form-data` "
            "con fotografía obligatoria (JPG/PNG máx. 5 MB). Asigna `funcionario=request.user`, "
            "`estado='Pendiente'`, trimestre activo y código verificador único en servidor, "
            "ejecutando las reglas de `principal/reglas.py` (límite de 7 actividades diarias, "
            "cierre semanal, bloqueo de trimestre cerrado, puntaje 0 por tarea autoasignada/contacto/coordinación "
            "y vinculación o derivación opcional al Tubo de Seguimiento)."
        ),
        request={"multipart/form-data": EvidenciaMovilCreateSerializer},
        responses={
            201: EvidenciaMovilSerializer,
            400: OpenApiResponse(description="Error de validación o regla operativa incumplida."),
            401: OpenApiResponse(description="Token JWT ausente o inválido."),
            403: OpenApiResponse(description="Acceso denegado (solo rol Funcionario)."),
        },
    ),
)
class EvidenciaMovilViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.CreateModelMixin,
    viewsets.GenericViewSet,
):
    """Endpoints móviles de evidencias exclusivos para el rol Funcionario."""

    permission_classes = [EsFuncionario]
    parser_classes = [MultiPartParser, FormParser]
    http_method_names = ["get", "post", "head", "options"]

    def _base_queryset(self):
        return (
            Evidencia.objects.select_related(
                "funcionario",
                "revisor",
                "subtipo_atencion__tipo_atencion",
                "asignacion_meta__catalogo_meta",
                "hito",
                "trimestre",
                "vecino",
                "compromiso_vinculado",
            )
            .order_by("-fecha_registro", "-id")
        )

    def get_queryset(self):
        qs = self._base_queryset()
        if getattr(self, "swagger_fake_view", False):
            return qs.none()
        if self.action == "list":
            qs = qs.filter(funcionario=self.request.user)
            estado = (self.request.query_params.get("estado") or "").strip()
            if estado:
                qs = qs.filter(estado=estado)
            trimestre_id = (self.request.query_params.get("trimestre") or "").strip()
            if trimestre_id.isdigit():
                qs = qs.filter(trimestre_id=int(trimestre_id))
            q = (self.request.query_params.get("q") or "").strip()
            if q:
                qs = qs.filter(
                    Q(codigo__icontains=q)
                    | Q(item_medir__icontains=q)
                    | Q(solicitud__icontains=q)
                    | Q(accion__icontains=q)
                )
        return qs

    def get_serializer_class(self):
        if self.action == "create":
            return EvidenciaMovilCreateSerializer
        return EvidenciaMovilSerializer

    def _obtener_evidencia_propia(self, pk):
        if not str(pk).isdigit():
            raise NotFound("La evidencia solicitada no existe.")
        evidencia = self._base_queryset().filter(pk=int(pk)).first()
        if evidencia is None:
            raise NotFound("La evidencia solicitada no existe.")
        if evidencia.funcionario_id != self.request.user.id:
            raise PermissionDenied("No tienes permiso para acceder a evidencias de otro funcionario.")
        return evidencia

    def retrieve(self, request, *args, **kwargs):
        evidencia = self._obtener_evidencia_propia(kwargs.get("pk"))
        serializer = EvidenciaMovilSerializer(evidencia, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        evidencia = serializer.save()
        salida = EvidenciaMovilSerializer(evidencia, context={"request": request})
        return Response(salida.data, status=status.HTTP_201_CREATED)

    @extend_schema(
        tags=["App Android (Funcionario) - Evidencias"],
        summary="Descargar fotografía protegida de evidencia",
        description=(
            "Entrega la imagen adjunta de una evidencia verificando el token JWT y "
            "validando que `evidencia.funcionario == request.user` (retorna 403 si pertenece a otro usuario)."
        ),
        responses={
            (200, "image/jpeg"): OpenApiTypes.BINARY,
            401: OpenApiResponse(description="Token JWT ausente o inválido."),
            403: OpenApiResponse(description="Acceso denegado (evidencia de otro funcionario o rol no autorizado)."),
            404: OpenApiResponse(description="Evidencia o archivo de imagen no encontrado."),
        },
    )
    @action(detail=True, methods=["get"], url_path="archivo")
    def archivo(self, request, pk=None):
        evidencia = self._obtener_evidencia_propia(pk)
        if not evidencia.fotografia or not evidencia.fotografia.storage.exists(evidencia.fotografia.name):
            raise NotFound("El archivo fotográfico de esta evidencia no está disponible.")
        content_type, _ = mimetypes.guess_type(evidencia.fotografia.name)
        return FileResponse(
            evidencia.fotografia.open("rb"),
            content_type=content_type or "application/octet-stream",
        )