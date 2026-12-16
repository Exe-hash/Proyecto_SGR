"""Catálogo canónico oficial de Delegaciones de La Serena y fusión idempotente de duplicados."""

from __future__ import annotations

import re
import unicodedata

from django.db import transaction


# Única convención oficial (alineada con 0013_cargar_catalogos_iniciales.py)
DELEGACIONES_OFICIALES: dict[str, list[str]] = {
    "Casa Central": ["Centro Histórico", "Sector Universitario", "La Recova"],
    "Las Compañías": ["Las Compañías Alta", "Las Compañías Baja", "El Olivar"],
    "La Antena": ["La Antena", "La Florida", "Coll"],
    "La Pampa": ["La Pampa", "San Joaquín", "El Milagro"],
    "Avenida del Mar": ["El Faro", "Avenida del Mar", "Peñuelas Norte"],
    "Sector Rural": ["Algarrobito", "Altovalsol", "Coquimbito"],
}

DELEGACIONES_CANONICAS: tuple[str, ...] = tuple(DELEGACIONES_OFICIALES.keys())

# Alias conocidos (clave normalizada -> nombre canónico oficial)
ALIAS_DELEGACIONES: dict[str, str] = {
    "casa central": "Casa Central",
    "delegacion casa central": "Casa Central",
    "las companias": "Las Compañías",
    "delegacion las companias": "Las Compañías",
    "la antena": "La Antena",
    "antena": "La Antena",
    "antena - la florida": "La Antena",
    "antena-la florida": "La Antena",
    "delegacion la antena": "La Antena",
    "delegacion antena": "La Antena",
    "delegacion antena - la florida": "La Antena",
    "delegacion antena-la florida": "La Antena",
    "delegacion la antena - la florida": "La Antena",
    "la pampa": "La Pampa",
    "delegacion la pampa": "La Pampa",
    "avenida del mar": "Avenida del Mar",
    "delegacion avenida del mar": "Avenida del Mar",
    "sector rural": "Sector Rural",
    "delegacion sector rural": "Sector Rural",
    "delegacion rural": "Sector Rural",
}

# Alias de territorios dentro de una delegación canónica para evitar duplicados semánticos
ALIAS_TERRITORIOS_POR_DELEGACION: dict[str, dict[str, str]] = {
    "La Antena": {
        "antena": "La Antena",
    },
}


def normalizar_texto(texto: str | None) -> str:
    """Convierte a minúsculas sin tildes y con espacios colapsados."""
    raw = (texto or "").strip()
    sin_tildes = "".join(
        ch for ch in unicodedata.normalize("NFKD", raw) if not unicodedata.combining(ch)
    )
    return re.sub(r"\s+", " ", sin_tildes).lower()


def quitar_prefijo_delegacion(texto_normalizado: str) -> str:
    """Elimina el prefijo redundante 'delegacion ' (y separadores iniciales) si existe."""
    limpio = re.sub(r"^delegacion\s*(?:municipal\s*)?(?:de\s+)?", "", texto_normalizado).strip(" -:")
    return re.sub(r"\s+", " ", limpio)


def resolver_nombre_canonico_delegacion(nombre: str | None) -> str | None:
    """
    Si `nombre` corresponde a una de las delegaciones oficiales de La Serena (o a un alias
    conocido con/sin prefijo 'Delegación '), devuelve su nombre canónico oficial.
    En caso contrario devuelve None.
    """
    norm = normalizar_texto(nombre)
    if not norm:
        return None
    if norm in ALIAS_DELEGACIONES:
        return ALIAS_DELEGACIONES[norm]
    sin_prefijo = quitar_prefijo_delegacion(norm)
    if sin_prefijo in ALIAS_DELEGACIONES:
        return ALIAS_DELEGACIONES[sin_prefijo]
    return None


def clave_equivalencia_delegacion(nombre: str | None) -> str:
    """Clave comparable para detectar delegaciones equivalentes (con o sin prefijo 'Delegación ')."""
    canon = resolver_nombre_canonico_delegacion(nombre)
    if canon:
        return normalizar_texto(canon)
    norm = normalizar_texto(nombre)
    return quitar_prefijo_delegacion(norm) or norm


AYUDA_CARGO_POR_ROL: dict[str, str] = {
    "Delegado": "El rol Delegado requiere un cargo de Delegado (por ejemplo, Delegado Territorial).",
    "Funcionario": (
        "Cargos operativos del rol Funcionario (por ejemplo, Gestor Territorial, "
        "Funcionario Territorial o Trabajador Social / Área Social)."
    ),
    "Coordinador": "El rol Coordinador requiere un cargo de Coordinador (por ejemplo, Coordinador Comunal).",
    "Administrador": "El rol Administrador requiere un cargo de Administrador (por ejemplo, Administrador TI).",
}

_EJEMPLO_CARGO_POR_ROL: dict[str, str] = {
    "Delegado": "Delegado Territorial",
    "Coordinador": "Coordinador Comunal",
    "Administrador": "Administrador TI",
}


def rol_esperado_para_cargo(cargo) -> str:
    """
    Determina a qué rol base del sistema corresponde un Cargo de forma coherente:
    - Área social (`es_area_social=True`) -> 'Funcionario'
    - Nombre con 'delegad' -> 'Delegado' (ej. 'Delegado Territorial')
    - Nombre con 'coordinador' -> 'Coordinador' (ej. 'Coordinador Comunal')
    - Nombre con 'administrador' o palabra 'admin' -> 'Administrador' (ej. 'Administrador TI')
    - Cualquier otro cargo operativo -> 'Funcionario' (ej. 'Gestor Territorial', 'Funcionario Territorial', 'Trabajador Social')
    """
    if cargo is None:
        return ""
    if getattr(cargo, "es_area_social", False):
        return "Funcionario"
    norm = normalizar_texto(getattr(cargo, "nombre", ""))
    if "delegad" in norm:
        return "Delegado"
    if "coordinador" in norm:
        return "Coordinador"
    if "administrador" in norm or re.search(r"\badmin\b", norm):
        return "Administrador"
    return "Funcionario"


def es_cargo_de_delegado(cargo) -> bool:
    """
    Indica si un Cargo corresponde coherentemente al rol Delegado.
    Cargos operativos como 'Gestor Territorial', 'Funcionario Territorial' o 'Trabajador Social'
    pertenecen al rol Funcionario, no a Delegado.
    """
    return rol_esperado_para_cargo(cargo) == "Delegado"


def es_cargo_compatible_con_rol(nombre_rol: str | None, cargo) -> bool:
    """Valida si la combinación (Rol/Grupo, Cargo) es coherente según la matriz oficial."""
    rol = (nombre_rol or "").strip()
    if not rol or cargo is None:
        return False
    if rol in AYUDA_CARGO_POR_ROL:
        return rol_esperado_para_cargo(cargo) == rol
    return True


def mensaje_incompatibilidad_rol_cargo(nombre_rol: str, cargo) -> str:
    """Construye un mensaje descriptivo cuando un Cargo no coincide con el Rol elegido."""
    rol = (nombre_rol or "").strip()
    rol_cargo = rol_esperado_para_cargo(cargo)
    nombre_cargo = getattr(cargo, "nombre", str(cargo))
    if rol in _EJEMPLO_CARGO_POR_ROL:
        ejemplo = _EJEMPLO_CARGO_POR_ROL[rol]
        return (
            f"El rol {rol} solo puede asignarse a un cargo de {rol} "
            f"(por ejemplo, '{ejemplo}'). '{nombre_cargo}' corresponde al rol "
            f"{rol_cargo} y no al rol {rol}."
        )
    return (
        f"El cargo '{nombre_cargo}' corresponde al rol {rol_cargo} "
        f"y no al rol {rol}."
    )


def construir_mapa_cargos_por_rol(grupos, cargos) -> dict[str, dict]:
    """
    Genera el mapa JSON (grupo_id -> cargos permitidos y texto de ayuda)
    compartido entre el backend y el filtrado dinámico en frontend.
    """
    cargos_lista = list(cargos)
    mapa: dict[str, dict] = {}
    for grupo in grupos:
        mapa[str(grupo.pk)] = {
            "rol": grupo.name,
            "cargos": [
                str(cargo.pk)
                for cargo in cargos_lista
                if es_cargo_compatible_con_rol(grupo.name, cargo)
            ],
            "ayuda": AYUDA_CARGO_POR_ROL.get(
                grupo.name,
                "Define las metas e indicadores a evaluar.",
            ),
        }
    return mapa


def _obtener_modelos(apps=None):
    if apps is not None:
        return {
            "Group": apps.get_model("auth", "Group"),
            "Delegacion": apps.get_model("principal", "Delegacion"),
            "Territorio": apps.get_model("principal", "Territorio"),
            "Cargo": apps.get_model("principal", "Cargo"),
            "PerfilUsuario": apps.get_model("principal", "PerfilUsuario"),
            "Vecino": apps.get_model("principal", "Vecino"),
            "JuntaVecinos": apps.get_model("principal", "JuntaVecinos"),
            "Dirigencia": apps.get_model("principal", "Dirigencia"),
            "Hito": apps.get_model("principal", "Hito"),
            "Compromiso": apps.get_model("principal", "Compromiso"),
            "CasoSocial": apps.get_model("principal", "CasoSocial"),
            "CartaOficinaPartes": apps.get_model("principal", "CartaOficinaPartes"),
        }
    from django.contrib.auth.models import Group

    from .models import (
        Cargo,
        CartaOficinaPartes,
        CasoSocial,
        Compromiso,
        Delegacion,
        Dirigencia,
        Hito,
        JuntaVecinos,
        PerfilUsuario,
        Territorio,
        Vecino,
    )

    return {
        "Group": Group,
        "Delegacion": Delegacion,
        "Territorio": Territorio,
        "Cargo": Cargo,
        "PerfilUsuario": PerfilUsuario,
        "Vecino": Vecino,
        "JuntaVecinos": JuntaVecinos,
        "Dirigencia": Dirigencia,
        "Hito": Hito,
        "Compromiso": Compromiso,
        "CasoSocial": CasoSocial,
        "CartaOficinaPartes": CartaOficinaPartes,
    }


def _fusionar_territorios(terr_origen, terr_destino, modelos: dict) -> dict:
    """Reasigna todas las relaciones desde `terr_origen` hacia `terr_destino` y elimina `terr_origen`."""
    if terr_origen.pk == terr_destino.pk:
        return {}

    PerfilUsuario = modelos["PerfilUsuario"]
    Vecino = modelos["Vecino"]
    JuntaVecinos = modelos["JuntaVecinos"]
    Dirigencia = modelos["Dirigencia"]
    Hito = modelos["Hito"]
    Compromiso = modelos["Compromiso"]
    Territorio = modelos["Territorio"]

    conteos = {
        "perfiles": PerfilUsuario.objects.filter(territorio_id=terr_origen.pk).update(
            territorio_id=terr_destino.pk
        ),
        "vecinos": Vecino.objects.filter(territorio_id=terr_origen.pk).update(
            territorio_id=terr_destino.pk
        ),
        "hitos": Hito.objects.filter(territorio_id=terr_origen.pk).update(
            territorio_id=terr_destino.pk
        ),
        "compromisos_sector": Compromiso.objects.filter(sector_id=terr_origen.pk).update(
            sector_id=terr_destino.pk
        ),
        "organizaciones": 0,
    }

    # Respetar UniqueConstraint uq_jjvv_por_territorio (territorio, nombre)
    for org in list(JuntaVecinos.objects.filter(territorio_id=terr_origen.pk)):
        existente = JuntaVecinos.objects.filter(
            territorio_id=terr_destino.pk,
            nombre__iexact=org.nombre,
        ).first()
        if existente is not None:
            for dir_obj in list(Dirigencia.objects.filter(junta_vecinos_id=org.pk)):
                duplicada = Dirigencia.objects.filter(
                    vecino_id=dir_obj.vecino_id,
                    junta_vecinos_id=existente.pk,
                    cargo_dirigencia=dir_obj.cargo_dirigencia,
                    fecha_inicio=dir_obj.fecha_inicio,
                ).exists()
                if duplicada:
                    dir_obj.delete()
                else:
                    dir_obj.junta_vecinos_id = existente.pk
                    dir_obj.save(update_fields=["junta_vecinos"])
            if org.activa and not existente.activa:
                existente.activa = True
                existente.save(update_fields=["activa"])
            org.delete()
        else:
            org.territorio_id = terr_destino.pk
            org.save(update_fields=["territorio"])
        conteos["organizaciones"] += 1

    # Respaldo genérico por si algún otro modelo apunta por FK a Territorio
    ya_manejados = {
        (PerfilUsuario._meta.label_lower, "territorio"),
        (Vecino._meta.label_lower, "territorio"),
        (JuntaVecinos._meta.label_lower, "territorio"),
        (Hito._meta.label_lower, "territorio"),
        (Compromiso._meta.label_lower, "sector"),
    }
    for rel in Territorio._meta.get_fields():
        if not (rel.one_to_many or rel.one_to_one) or not hasattr(rel, "field"):
            continue
        clave = (rel.related_model._meta.label_lower, rel.field.name)
        if clave in ya_manejados:
            continue
        rel.related_model.objects.filter(**{f"{rel.field.name}_id": terr_origen.pk}).update(
            **{f"{rel.field.name}_id": terr_destino.pk}
        )

    if terr_origen.activo and not terr_destino.activo:
        terr_destino.activo = True
        terr_destino.save(update_fields=["activo"])

    terr_origen.delete()
    return conteos


def _resolver_territorio_destino(terr_dup, deleg_canon, modelos: dict):
    """
    Busca si en `deleg_canon` ya existe un Territorio con el mismo nombre (o alias canónico)
    para fusionar en lugar de violar `uq_territorio_por_delegacion`.
    """
    Territorio = modelos["Territorio"]
    territorios_destino = list(Territorio.objects.filter(delegacion_id=deleg_canon.pk))
    por_norm = {normalizar_texto(t.nombre): t for t in territorios_destino}

    norm_dup = normalizar_texto(terr_dup.nombre)
    if norm_dup in por_norm and por_norm[norm_dup].pk != terr_dup.pk:
        return por_norm[norm_dup]

    aliases = ALIAS_TERRITORIOS_POR_DELEGACION.get(deleg_canon.nombre, {})
    nombre_alias = aliases.get(norm_dup)
    if nombre_alias:
        objetivo = por_norm.get(normalizar_texto(nombre_alias))
        if objetivo is not None and objetivo.pk != terr_dup.pk:
            return objetivo

    return None


@transaction.atomic
def unificar_delegaciones_canonicas(apps=None) -> dict:
    """
    Garantiza un único catálogo canónico de Delegaciones de La Serena y fusiona
    de forma idempotente cualquier registro duplicado sin perder información.
    """
    modelos = _obtener_modelos(apps=apps)
    Group = modelos["Group"]
    Delegacion = modelos["Delegacion"]
    Territorio = modelos["Territorio"]
    Cargo = modelos["Cargo"]
    PerfilUsuario = modelos["PerfilUsuario"]
    Compromiso = modelos["Compromiso"]
    CasoSocial = modelos["CasoSocial"]
    CartaOficinaPartes = modelos["CartaOficinaPartes"]

    resumen = {
        "delegaciones_fusionadas": [],
        "territorios_fusionados": [],
        "territorios_reasignados": 0,
        "perfiles_reasignados": 0,
        "compromisos_reasignados": 0,
        "casos_sociales_reasignados": 0,
        "cartas_reasignadas": 0,
    }

    # 1. Asegurar que existan las 6 delegaciones canónicas oficiales y sus territorios base
    canonicas_por_nombre = {}
    for nombre_canon, territorios_base in DELEGACIONES_OFICIALES.items():
        deleg, _ = Delegacion.objects.get_or_create(
            nombre=nombre_canon,
            defaults={"activa": True},
        )
        canonicas_por_nombre[nombre_canon] = deleg
        for nombre_terr in territorios_base:
            Territorio.objects.get_or_create(
                delegacion=deleg,
                nombre=nombre_terr,
                defaults={"activo": True},
            )

    # 2. Detectar todas las delegaciones duplicadas (por alias oficial o prefijo 'Delegación ')
    todas = list(Delegacion.objects.all().order_by("id"))
    por_norm_existente = {normalizar_texto(d.nombre): d for d in todas}

    pares_a_fusionar = []
    for deleg in todas:
        nombre_canon = resolver_nombre_canonico_delegacion(deleg.nombre)
        if nombre_canon and deleg.nombre != nombre_canon:
            destino = canonicas_por_nombre[nombre_canon]
            if destino.pk != deleg.pk:
                pares_a_fusionar.append((deleg, destino))
            continue

        # Caso genérico: "Delegación X" existiendo ya "X"
        norm = normalizar_texto(deleg.nombre)
        sin_prefijo = quitar_prefijo_delegacion(norm)
        if sin_prefijo and sin_prefijo != norm and sin_prefijo in por_norm_existente:
            destino = por_norm_existente[sin_prefijo]
            if destino.pk != deleg.pk:
                pares_a_fusionar.append((deleg, destino))

    # 3. Reasignar todas las relaciones y eliminar cada Delegacion duplicada
    ya_manejados_deleg = {
        (PerfilUsuario._meta.label_lower, "delegacion"),
        (Compromiso._meta.label_lower, "territorio"),
        (CasoSocial._meta.label_lower, "delegacion"),
        (CartaOficinaPartes._meta.label_lower, "delegacion"),
        (Territorio._meta.label_lower, "delegacion"),
    }

    for dup, destino in pares_a_fusionar:
        # Verificar que siga existiendo
        if not Delegacion.objects.filter(pk=dup.pk).exists():
            continue

        resumen["perfiles_reasignados"] += PerfilUsuario.objects.filter(
            delegacion_id=dup.pk
        ).update(delegacion_id=destino.pk)
        resumen["compromisos_reasignados"] += Compromiso.objects.filter(
            territorio_id=dup.pk
        ).update(territorio_id=destino.pk)
        resumen["casos_sociales_reasignados"] += CasoSocial.objects.filter(
            delegacion_id=dup.pk
        ).update(delegacion_id=destino.pk)
        resumen["cartas_reasignadas"] += CartaOficinaPartes.objects.filter(
            delegacion_id=dup.pk
        ).update(delegacion_id=destino.pk)

        # Territorios de la delegación duplicada (respetando uq_territorio_por_delegacion)
        for terr_dup in list(Territorio.objects.filter(delegacion_id=dup.pk).order_by("id")):
            terr_destino = _resolver_territorio_destino(terr_dup, destino, modelos)
            if terr_destino is not None:
                _fusionar_territorios(terr_dup, terr_destino, modelos)
                resumen["territorios_fusionados"].append(
                    f"{terr_dup.nombre} ({dup.nombre}) -> {terr_destino.nombre} ({destino.nombre})"
                )
            else:
                terr_dup.delegacion_id = destino.pk
                terr_dup.save(update_fields=["delegacion"])
                resumen["territorios_reasignados"] += 1

        # Respaldo genérico para cualquier otra FK hacia Delegacion
        for rel in Delegacion._meta.get_fields():
            if not (rel.one_to_many or rel.one_to_one) or not hasattr(rel, "field"):
                continue
            clave = (rel.related_model._meta.label_lower, rel.field.name)
            if clave in ya_manejados_deleg:
                continue
            rel.related_model.objects.filter(**{f"{rel.field.name}_id": dup.pk}).update(
                **{f"{rel.field.name}_id": destino.pk}
            )

        if dup.activa and not destino.activa:
            destino.activa = True
            destino.save(update_fields=["activa"])

        nombre_dup = dup.nombre
        dup.delete()
        resumen["delegaciones_fusionadas"].append(f"{nombre_dup} -> {destino.nombre}")

    # 4. Fusionar territorios alias dentro de la misma delegación (ej. 'Antena' -> 'La Antena')
    for nombre_canon, aliases in ALIAS_TERRITORIOS_POR_DELEGACION.items():
        deleg = canonicas_por_nombre.get(nombre_canon)
        if deleg is None:
            continue
        for alias_norm, nombre_oficial_terr in aliases.items():
            terrs = list(Territorio.objects.filter(delegacion_id=deleg.pk).order_by("id"))
            por_norm_t = {normalizar_texto(t.nombre): t for t in terrs}
            terr_origen = por_norm_t.get(alias_norm)
            terr_destino = por_norm_t.get(normalizar_texto(nombre_oficial_terr))
            if terr_origen and terr_destino and terr_origen.pk != terr_destino.pk:
                _fusionar_territorios(terr_origen, terr_destino, modelos)
                resumen["territorios_fusionados"].append(
                    f"{terr_origen.nombre} ({deleg.nombre}) -> {terr_destino.nombre} ({deleg.nombre})"
                )

    # 5. Asegurar consistencia mínima de rol/cargo Delegado
    Cargo.objects.get_or_create(
        nombre="Delegado Territorial",
        defaults={
            "es_area_social": False,
            "meta_minima_porcentaje": 80,
            "activo": True,
        },
    )
    grupo_delegado = Group.objects.filter(name="Delegado").first()
    if grupo_delegado is not None:
        PerfilUsuario.objects.filter(usuario__groups=grupo_delegado, es_delegado=False).update(
            es_delegado=True
        )

    return resumen
