from drf_spectacular.utils import OpenApiExample, OpenApiResponse, extend_schema, extend_schema_view
from rest_framework import status, viewsets
from rest_framework.response import Response

from principal.models import Compromiso, Delegacion, Vecino

from .permissions import EsAdminOLECTURA, PermisoCompromisoPorRol, es_administrador
from .serializers import (
    CompromisoAdminSerializer,
    CompromisoUsuarioSerializer,
    DelegacionSerializer,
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