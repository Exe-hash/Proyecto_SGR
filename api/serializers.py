import re
import uuid
from typing import Optional

from rest_framework import serializers

from principal.models import Compromiso, Delegacion, Vecino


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