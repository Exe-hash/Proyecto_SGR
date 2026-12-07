import json

from .models import RegistroAuditoria


def _serializar_valor(valor) -> str:
    """Convierte valores simples o diccionarios a texto limpio y legible para auditoría."""
    if valor is None:
        return ""
    if isinstance(valor, (dict, list, tuple)):
        return json.dumps(valor, ensure_ascii=False, default=str)
    return str(valor)


def registrar_auditoria(
    usuario,
    accion: str,
    entidad: str,
    objeto_id="",
    valor_anterior="",
    valor_nuevo="",
    observacion: str = "",
) -> RegistroAuditoria:
    """
    Registra un evento en la bitácora de auditoría (HU-30, RF-036, CA-09).
    Acepta usuario autenticado o None (operación del sistema).
    """
    actor = usuario if (usuario is not None and getattr(usuario, "is_authenticated", False)) else None
    return RegistroAuditoria.objects.create(
        usuario=actor,
        accion=(accion or "").strip()[:50],
        entidad=(entidad or "").strip()[:60],
        objeto_id=str(objeto_id or "").strip()[:64],
        valor_anterior=_serializar_valor(valor_anterior),
        valor_nuevo=_serializar_valor(valor_nuevo),
        observacion=(observacion or "").strip(),
    )
