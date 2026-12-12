import logging

from django.db.models.deletion import ProtectedError
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import exception_handler

logger = logging.getLogger(__name__)

MENSAJES_HTTP = {
    400: "Datos de entrada inválidos. Revise los campos enviados.",
    401: "No autenticado. Proporcione un token JWT válido.",
    403: "Acceso denegado. No posee permisos para realizar esta acción.",
    404: "El recurso solicitado no existe.",
    405: "Método HTTP no permitido para este endpoint.",
    429: "Demasiadas solicitudes. Intente nuevamente en unos momentos.",
}


def manejador_excepciones_api(exc, context):
    """Devuelve respuestas JSON uniformes y seguras ante errores de la API."""
    if isinstance(exc, ProtectedError):
        return Response(
            {
                "error": True,
                "codigo_http": status.HTTP_409_CONFLICT,
                "mensaje": (
                    "No se puede eliminar este registro porque tiene información "
                    "asociada (territorios, compromisos o usuarios)."
                ),
                "detalle": None,
            },
            status=status.HTTP_409_CONFLICT,
        )

    response = exception_handler(exc, context)

    if response is not None:
        codigo = response.status_code
        return Response(
            {
                "error": True,
                "codigo_http": codigo,
                "mensaje": MENSAJES_HTTP.get(codigo, "Error al procesar la solicitud."),
                "detalle": response.data,
            },
            status=codigo,
            headers=response.headers,
        )

    vista = context.get("view")
    logger.exception("Error no controlado en API (%s): %s", vista, exc)
    return Response(
        {
            "error": True,
            "codigo_http": status.HTTP_500_INTERNAL_SERVER_ERROR,
            "mensaje": "Error interno del servidor. Contacte al administrador.",
            "detalle": None,
        },
        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
    )