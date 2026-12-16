from datetime import date, timedelta

from django.conf import settings
from django.core.mail import EmailMessage
from django.db.models import Q
from django.utils import timezone

from .models import (
    AjusteDesempeno,
    AsignacionMeta,
    Ausencia,
    CartaOficinaPartes,
    Compromiso,
    Evidencia,
    GestionSocial,
    Meta,
    Trimestre,
)
from .reglas import es_registro_aprobado, es_tarea_autogestionada

MESES_ES = (
    "", "Ene", "Feb", "Mar", "Abr", "May", "Jun",
    "Jul", "Ago", "Sep", "Oct", "Nov", "Dic",
)

UMBRAL_DIAS_SIN_INGRESO = 5  # Días hábiles (lun-vie) sin ingresos válidos


def contar_dias_habiles(fecha_inicio: date, fecha_fin: date) -> int:
    """Cuenta los días hábiles (lunes a viernes) inclusivos en [fecha_inicio, fecha_fin]."""
    if fecha_fin < fecha_inicio:
        return 0
    total_dias = (fecha_fin - fecha_inicio).days + 1
    semanas_completas, dias_extra = divmod(total_dias, 7)
    habiles = semanas_completas * 5
    inicio_wd = fecha_inicio.weekday()
    for offset in range(dias_extra):
        if (inicio_wd + offset) % 7 < 5:
            habiles += 1
    return habiles


def calcular_avance_esperado_periodo(
    inicio_periodo: date,
    fin_periodo: date,
    hoy: date | None = None,
) -> dict:
    """
    Calcula dinámicamente los días computables (hábiles lun-vie) totales y transcurridos
    del trimestre o período y la meta esperada proporcional al día (HU-16, RN-007).
    """
    referencia = hoy or timezone.localdate()
    dias_totales = contar_dias_habiles(inicio_periodo, fin_periodo)

    if dias_totales > 0:
        if referencia < inicio_periodo:
            dias_transcurridos = 0
        elif referencia >= fin_periodo:
            dias_transcurridos = dias_totales
        else:
            dias_transcurridos = contar_dias_habiles(inicio_periodo, referencia)
    else:
        dias_totales = max(1, (fin_periodo - inicio_periodo).days + 1)
        if referencia < inicio_periodo:
            dias_transcurridos = 0
        elif referencia >= fin_periodo:
            dias_transcurridos = dias_totales
        else:
            dias_transcurridos = (referencia - inicio_periodo).days + 1

    meta_esperada_pct = round(min(100.0, (dias_transcurridos / dias_totales) * 100.0), 1)
    return {
        "dias_totales": dias_totales,
        "dias_transcurridos": dias_transcurridos,
        "meta_esperada_pct": meta_esperada_pct,
        "fecha_referencia": referencia,
    }


def _meses_en_rango(inicio: date, fin: date) -> list[tuple[int, int, str]]:
    """Devuelve lista ordenada de (año, mes, etiqueta) dentro del rango."""
    meses = []
    anio, mes = inicio.year, inicio.month
    while (anio, mes) <= (fin.year, fin.month):
        meses.append((anio, mes, f"{MESES_ES[mes]} {anio}"))
        if mes == 12:
            anio += 1
            mes = 1
        else:
            mes += 1
    return meses


def resolver_trimestre_periodo(inicio: date, fin: date) -> Trimestre | None:
    """Busca el Trimestre de BD que coincide o se solapa con el rango seleccionado."""
    exacto = Trimestre.objects.filter(fecha_inicio=inicio, fecha_termino=fin).first()
    if exacto:
        return exacto
    return (
        Trimestre.objects.filter(fecha_inicio__lte=fin, fecha_termino__gte=inicio)
        .order_by("-fecha_inicio")
        .first()
    )


def clasificar_semaforo(
    porcentaje: float,
    meta_minima: int = 80,
    meta_esperada: float | None = None,
) -> dict:
    """
    Devuelve etiqueta y clase Bootstrap del semáforo:
    - Si meta_esperada es entregada (regla proporcional HU-17 / RN-008):
        * meta_esperada <= 0 -> estado neutro 'Sin iniciar'.
        * Verde ('Óptimo'): avance >= meta_esperada
        * Ámbar ('En riesgo'): 0.60 * meta_esperada <= avance < meta_esperada
        * Rojo ('Crítico'): avance < 0.60 * meta_esperada
    - Si meta_esperada is None: conserva la clasificación por defecto basada en meta_minima.
    """
    if meta_esperada is not None:
        if meta_esperada <= 0:
            return {"estado": "Sin iniciar", "badge": "bg-secondary", "bar": "bg-secondary", "color": "#6c757d"}
        if porcentaje >= meta_esperada:
            return {"estado": "Óptimo", "badge": "bg-success", "bar": "bg-success", "color": "#198754"}
        if porcentaje >= round(meta_esperada * 0.60, 4):
            return {"estado": "En riesgo", "badge": "bg-warning text-dark", "bar": "bg-warning", "color": "#ffc107"}
        return {"estado": "Crítico", "badge": "bg-danger", "bar": "bg-danger", "color": "#dc3545"}

    umbral_riesgo = max(40, round(meta_minima * 0.65))
    if porcentaje >= meta_minima:
        return {"estado": "Óptimo", "badge": "bg-success", "bar": "bg-success", "color": "#198754"}
    if porcentaje >= umbral_riesgo:
        return {"estado": "En riesgo", "badge": "bg-warning text-dark", "bar": "bg-warning", "color": "#ffc107"}
    return {"estado": "Crítico", "badge": "bg-danger", "bar": "bg-danger", "color": "#dc3545"}


def calcular_resumen_funcionario(
    usuario,
    inicio_periodo: date,
    fin_periodo: date,
    hoy: date | None = None,
) -> dict:
    """
    Calcula el desempeño completo de un funcionario en el período:
    - Solo contabiliza registros aprobados con puntaje_valido == 1.
    - Ajusta las metas exigidas según días de ausencia informados por el Delegado.
    - Aplica tope máximo de 120% por meta y global.
    - Calcula meta esperada al día y semáforo proporcional (HU-16, HU-17).
    - Calcula actividad reciente, días hábiles sin ingreso, promedio diario y rezago (HU-19, HU-21).
    - Suma felicitaciones únicamente si tienen archivo_respaldo y resta reclamos.
    - Entrega datasets listos para los gráficos del Dashboard.
    """
    referencia = hoy or timezone.localdate()
    perfil = getattr(usuario, "perfil", None)
    meta_minima = perfil.cargo.meta_minima_porcentaje if (perfil and perfil.cargo) else 80
    trimestre_obj = resolver_trimestre_periodo(inicio_periodo, fin_periodo)
    inicio_calculo = trimestre_obj.fecha_inicio if trimestre_obj else inicio_periodo
    fin_calculo = trimestre_obj.fecha_termino if trimestre_obj else fin_periodo

    progreso_periodo = calcular_avance_esperado_periodo(inicio_calculo, fin_calculo, hoy=referencia)
    dias_totales_periodo = progreso_periodo["dias_totales"]
    dias_transcurridos = progreso_periodo["dias_transcurridos"]
    meta_esperada_pct = progreso_periodo["meta_esperada_pct"]

    dias_computables = (
        trimestre_obj.dias_computables
        if (trimestre_obj and trimestre_obj.dias_computables)
        else dias_totales_periodo
    )
    tope_global = trimestre_obj.tope_maximo_porcentaje if trimestre_obj else 120


    evidencias_qs = (
        Evidencia.objects.filter(
            funcionario=usuario,
            fecha_registro__range=(inicio_periodo, fin_periodo),
        )
        .select_related(
            "subtipo_atencion",
            "vecino",
            "meta_relacionada",
            "asignacion_meta",
            "compromiso_vinculado",
        )
    )
    evidencias_lista = list(evidencias_qs)

    ev_aprobadas = sum(1 for e in evidencias_lista if es_registro_aprobado(e.estado))
    ev_puntaje_valido = sum(e.puntaje_valido for e in evidencias_lista)
    ev_revision = sum(
        1 for e in evidencias_lista
        if e.estado in ("Pendiente", "En revisión", "Solicitud de más antecedentes")
    )
    ev_rechazadas = sum(1 for e in evidencias_lista if e.estado == "Rechazada")

    gestiones_qs = (
        GestionSocial.objects.filter(
            caso__funcionario=usuario,
        )
        .filter(
            Q(fecha_ejecucion__range=(inicio_periodo, fin_periodo))
            | Q(fecha_ejecucion__isnull=True, fecha_registro__date__range=(inicio_periodo, fin_periodo))
        )
        .select_related("caso", "subtipo_atencion", "asignacion_meta", "compromiso_derivado")
    )
    gestiones_lista = list(gestiones_qs)


    if trimestre_obj:
        ausencias_qs = Ausencia.objects.filter(
            funcionario=usuario
        ).filter(
            Q(trimestre=trimestre_obj)
            | Q(fecha_inicio__lte=fin_periodo, fecha_termino__gte=inicio_periodo)
        ).distinct()
    else:
        ausencias_qs = Ausencia.objects.filter(
            funcionario=usuario,
            fecha_inicio__lte=fin_periodo,
            fecha_termino__gte=inicio_periodo,
        )
    ausencias_lista = list(ausencias_qs.order_by("-fecha_inicio"))
    dias_ausencia = sum(a.dias_descontados for a in ausencias_lista)
    dias_efectivos = max(1, dias_computables - dias_ausencia)
    factor_asistencia = min(1.0, dias_efectivos / dias_computables) if dias_computables > 0 else 1.0


    asignaciones_qs = AsignacionMeta.objects.filter(funcionario=usuario).select_related(
        "catalogo_meta", "trimestre"
    )
    if trimestre_obj:
        asig_trim = asignaciones_qs.filter(trimestre=trimestre_obj)
        if asig_trim.exists():
            asignaciones_qs = asig_trim

    asignaciones_lista = list(asignaciones_qs)
    metas_calculadas = []
    usa_asignaciones = len(asignaciones_lista) > 0

    if usa_asignaciones:
        for am in asignaciones_lista:
            avance_ev = sum(
                e.puntaje_valido for e in evidencias_lista if e.asignacion_meta_id == am.id
            )
            avance_soc = sum(
                g.puntaje_valido for g in gestiones_lista if g.asignacion_meta_id == am.id
            )
            avance_real = avance_ev + avance_soc

            if am.catalogo_meta.es_porcentual or dias_ausencia == 0:
                meta_ajustada = am.cantidad_exigida
            else:
                meta_ajustada = max(1, round(am.cantidad_exigida * factor_asistencia))

            tope = am.tope_cumplimiento or 120
            cumplimiento = (avance_real / meta_ajustada * 100) if meta_ajustada > 0 else 0
            cumplimiento = min(cumplimiento, tope)
            resultado = (am.ponderacion * cumplimiento) / 100

            metas_calculadas.append({
                "id": am.catalogo_meta.codigo,
                "nombre": am.catalogo_meta.nombre,
                "ponderacion": am.ponderacion,
                "avance": avance_real,
                "meta_original": am.cantidad_exigida,
                "meta": meta_ajustada,
                "ajustada_por_ausencia": meta_ajustada != am.cantidad_exigida,
                "cumplimiento": round(cumplimiento, 1),
                "barra": min(int(cumplimiento), 100),
                "resultado": round(resultado, 1),
                "tope": tope,
            })
    else:
        metas_db = (
            Meta.objects.filter(vigente=True, cargo=perfil.cargo)
            if (perfil and perfil.cargo)
            else Meta.objects.none()
        )
        for m in metas_db:
            avance_real = sum(
                e.puntaje_valido for e in evidencias_lista if e.meta_relacionada_id == m.id
            )
            meta_ajustada = (
                max(1, round(m.valor_objetivo * factor_asistencia))
                if dias_ausencia > 0 and m.valor_objetivo > 0
                else m.valor_objetivo
            )
            cumplimiento = (avance_real / meta_ajustada * 100) if meta_ajustada > 0 else 0
            cumplimiento = min(cumplimiento, 120)
            resultado = (m.ponderacion * cumplimiento) / 100

            metas_calculadas.append({
                "id": m.id,
                "nombre": m.nombre,
                "ponderacion": m.ponderacion,
                "avance": avance_real,
                "meta_original": m.valor_objetivo,
                "meta": meta_ajustada,
                "ajustada_por_ausencia": meta_ajustada != m.valor_objetivo,
                "cumplimiento": round(cumplimiento, 1),
                "barra": min(int(cumplimiento), 100),
                "resultado": round(resultado, 1),
                "tope": 120,
            })

    puntaje_metas = round(sum(item["resultado"] for item in metas_calculadas), 1)

    evidencias_evaluables = [
        e for e in evidencias_lista if not es_tarea_autogestionada(e.compromiso_vinculado)
    ]
    if not metas_calculadas and len(evidencias_evaluables) > 0:
        puntaje_metas = round(min(120.0, (ev_puntaje_valido / len(evidencias_evaluables)) * 100), 1)


    if trimestre_obj:
        ajustes_qs = AjusteDesempeno.objects.filter(funcionario=usuario).filter(
            Q(trimestre=trimestre_obj)
            | Q(fecha_registro__date__range=(inicio_periodo, fin_periodo))
        ).distinct()
    else:
        ajustes_qs = AjusteDesempeno.objects.filter(
            funcionario=usuario,
            fecha_registro__date__range=(inicio_periodo, fin_periodo),
        )
    ajustes_lista = list(ajustes_qs.select_related("registrado_por").order_by("-fecha_registro"))

    felicitaciones_validas = [
        a for a in ajustes_lista if a.tipo == "Felicitación" and bool(a.archivo_respaldo)
    ]
    felicitaciones_sin_respaldo = [
        a for a in ajustes_lista if a.tipo == "Felicitación" and not a.archivo_respaldo
    ]
    reclamos = [a for a in ajustes_lista if a.tipo == "Penalización"]

    bono_felicitaciones = round(sum(abs(float(a.porcentaje_ajuste)) for a in felicitaciones_validas), 2)
    penalizacion_reclamos = round(sum(-abs(float(a.porcentaje_ajuste)) for a in reclamos), 2)

    porcentaje_final = round(
        max(0.0, min(float(tope_global), puntaje_metas + bono_felicitaciones + penalizacion_reclamos)),
        1,
    )
    diferencia_meta_pct = round(porcentaje_final - meta_esperada_pct, 1)
    semaforo = clasificar_semaforo(
        porcentaje_final,
        meta_minima=meta_minima,
        meta_esperada=meta_esperada_pct,
    )

    gestiones_validas = sum(g.puntaje_valido for g in gestiones_lista)
    total_ingresos_validos = ev_puntaje_valido + gestiones_validas

    fechas_validas = [e.fecha_registro for e in evidencias_lista if e.puntaje_valido == 1]
    fechas_validas.extend(
        (g.fecha_ejecucion or g.fecha_registro.date())
        for g in gestiones_lista
        if g.puntaje_valido == 1
    )
    ultimo_ingreso_valido = max(fechas_validas) if fechas_validas else None

    fecha_ref_actividad = min(referencia, fin_calculo)
    if ultimo_ingreso_valido is not None:
        if fecha_ref_actividad >= ultimo_ingreso_valido:
            dias_sin_ingreso = contar_dias_habiles(
                ultimo_ingreso_valido + timedelta(days=1),
                fecha_ref_actividad,
            )
        else:
            dias_sin_ingreso = 0
    else:
        if fecha_ref_actividad < inicio_calculo:
            dias_sin_ingreso = 0
        else:
            dias_sin_ingreso = contar_dias_habiles(inicio_calculo, fecha_ref_actividad)

    promedio_diario = round(total_ingresos_validos / dias_transcurridos, 2) if dias_transcurridos > 0 else 0.0

    rezago_semaforo = semaforo["estado"] == "Crítico"
    rezago_inactividad = dias_transcurridos > 0 and dias_sin_ingreso >= UMBRAL_DIAS_SIN_INGRESO
    en_rezago = bool(dias_transcurridos > 0 and (rezago_semaforo or rezago_inactividad))
    if rezago_semaforo and rezago_inactividad:
        motivo_rezago = f"Semáforo crítico y {dias_sin_ingreso} días hábiles sin ingreso válido"
    elif rezago_semaforo:
        motivo_rezago = "Bajo 60% de la meta esperada al día"
    elif rezago_inactividad:
        motivo_rezago = f"{dias_sin_ingreso} días hábiles sin ingreso válido"
    else:
        motivo_rezago = ""


    compromisos_qs = Compromiso.objects.filter(
        responsable=usuario,
        fecha__range=(inicio_periodo, fin_periodo),
    )
    comp_estados = {
        "Pendiente": compromisos_qs.filter(estado="Pendiente").count(),
        "En proceso": compromisos_qs.filter(estado="En proceso").count(),
        "Completado": compromisos_qs.filter(estado="Completado").count(),
        "Rechazado": compromisos_qs.filter(estado="Rechazado").count(),
    }
    compromisos_vencer = (
        Compromiso.objects.filter(responsable=usuario)
        .exclude(estado__in=["Completado", "Rechazado"])
        .select_related("territorio", "sector")
        .order_by("fecha_limite", "fecha")
    )


    meses = _meses_en_rango(inicio_periodo, fin_periodo)
    tendencia_labels = []
    tendencia_registradas = []
    tendencia_aprobadas = []
    for anio, mes, etiqueta in meses:
        evs_mes = [
            e for e in evidencias_lista
            if e.fecha_registro.year == anio and e.fecha_registro.month == mes
        ]
        tendencia_labels.append(etiqueta)
        tendencia_registradas.append(len(evs_mes))
        tendencia_aprobadas.append(sum(e.puntaje_valido for e in evs_mes))

    charts = {
        "metas": {
            "labels": [m["nombre"] for m in metas_calculadas],
            "values": [m["cumplimiento"] for m in metas_calculadas],
        },
        "compromisos": {
            "labels": list(comp_estados.keys()),
            "values": list(comp_estados.values()),
        },
        "tendencia": {
            "labels": tendencia_labels,
            "registradas": tendencia_registradas,
            "aprobadas": tendencia_aprobadas,
        },
    }

    return {
        "trimestre_obj": trimestre_obj,
        "meta_minima": meta_minima,
        "tope_global": tope_global,
        "dias_computables": dias_computables,
        "dias_totales_periodo": dias_totales_periodo,
        "dias_transcurridos": dias_transcurridos,
        "meta_esperada_pct": meta_esperada_pct,
        "diferencia_meta_pct": diferencia_meta_pct,
        "dias_ausencia": dias_ausencia,
        "dias_efectivos": dias_efectivos,
        "ausencias": ausencias_lista,
        "ev_totales": len(evidencias_lista),
        "ev_aprobadas": ev_aprobadas,
        "ev_puntaje_valido": ev_puntaje_valido,
        "ev_revision": ev_revision,
        "ev_rechazadas": ev_rechazadas,
        "gestiones_totales": len(gestiones_lista),
        "gestiones_validas": gestiones_validas,
        "total_ingresos_validos": total_ingresos_validos,
        "ultimo_ingreso_valido": ultimo_ingreso_valido,
        "dias_sin_ingreso": dias_sin_ingreso,
        "promedio_diario": promedio_diario,
        "en_rezago": en_rezago,
        "motivo_rezago": motivo_rezago,
        "umbral_dias_sin_ingreso": UMBRAL_DIAS_SIN_INGRESO,
        "metas": metas_calculadas,
        "usa_asignaciones": usa_asignaciones,
        "puntaje_metas": puntaje_metas,
        "ajustes": ajustes_lista,
        "cant_felicitaciones": len(felicitaciones_validas),
        "cant_felicitaciones_sin_respaldo": len(felicitaciones_sin_respaldo),
        "bono_felicitaciones": bono_felicitaciones,
        "cant_reclamos": len(reclamos),
        "penalizacion_reclamos": penalizacion_reclamos,
        "porcentaje_avance": porcentaje_final,
        "barra_avance": min(int(porcentaje_final), 100),
        "semaforo": semaforo,
        "compromisos_vencer": compromisos_vencer,
        "comp_estados": comp_estados,
        "charts": charts,
    }


def calcular_resumen_equipo(
    funcionarios_qs,
    inicio_periodo: date,
    fin_periodo: date,
    delegacion=None,
    hoy: date | None = None,
) -> dict:
    """Consolida semáforo proporcional, rezago, alertas operativas, carga y tendencias."""
    referencia = hoy or timezone.localdate()
    trimestre_obj = resolver_trimestre_periodo(inicio_periodo, fin_periodo)
    inicio_calculo = trimestre_obj.fecha_inicio if trimestre_obj else inicio_periodo
    fin_calculo = trimestre_obj.fecha_termino if trimestre_obj else fin_periodo
    progreso_periodo = calcular_avance_esperado_periodo(inicio_calculo, fin_calculo, hoy=referencia)
    meta_esperada_pct = progreso_periodo["meta_esperada_pct"]
    dias_totales_periodo = progreso_periodo["dias_totales"]
    dias_transcurridos = progreso_periodo["dias_transcurridos"]

    equipo_calculado = []
    total_aprobadas = 0
    total_revision = 0
    total_general = 0
    total_puntaje_valido = 0

    for f in funcionarios_qs:
        res = calcular_resumen_funcionario(f, inicio_periodo, fin_periodo, hoy=referencia)
        total_aprobadas += res["ev_aprobadas"]
        total_revision += res["ev_revision"]
        total_general += res["ev_totales"]
        total_puntaje_valido += res["ev_puntaje_valido"]

        iniciales = f"{f.first_name[:1]}{f.last_name[:1]}" if f.first_name else (f.username[:2] or "F")
        perfil = getattr(f, "perfil", None)
        equipo_calculado.append({
            "id": f.id,
            "nombre": f.get_full_name().strip() or f.username,
            "iniciales": iniciales.upper(),
            "cargo": perfil.cargo.nombre if (perfil and perfil.cargo) else "Sin cargo",
            "delegacion": perfil.delegacion.nombre if (perfil and perfil.delegacion) else "Sin delegación",
            "porcentaje": res["porcentaje_avance"],
            "barra": res["barra_avance"],
            "meta_minima": res["meta_minima"],
            "meta_esperada_pct": res["meta_esperada_pct"],
            "diferencia_meta_pct": res["diferencia_meta_pct"],
            "estado": res["semaforo"]["estado"],
            "badge": res["semaforo"]["badge"],
            "bar": res["semaforo"]["bar"],
            "color": res["semaforo"]["color"],
            "ev_totales": res["ev_totales"],
            "ev_aprobadas": res["ev_aprobadas"],
            "ev_puntaje_valido": res["ev_puntaje_valido"],
            "gestiones_validas": res["gestiones_validas"],
            "total_ingresos_validos": res["total_ingresos_validos"],
            "dias_ausencia": res["dias_ausencia"],
            "bono_felicitaciones": res["bono_felicitaciones"],
            "penalizacion_reclamos": res["penalizacion_reclamos"],
            "carga_total": res["ev_totales"] + res["gestiones_totales"],
            "ultimo_ingreso_valido": res["ultimo_ingreso_valido"],
            "dias_sin_ingreso": res["dias_sin_ingreso"],
            "promedio_diario": res["promedio_diario"],
            "en_rezago": res["en_rezago"],
            "motivo_rezago": res["motivo_rezago"],
        })

    avance_global = (
        round(sum(p["porcentaje"] for p in equipo_calculado) / len(equipo_calculado), 1)
        if equipo_calculado
        else 0.0
    )
    diferencia_global_pct = round(avance_global - meta_esperada_pct, 1)
    semaforo_global = clasificar_semaforo(
        avance_global,
        meta_minima=80,
        meta_esperada=meta_esperada_pct,
    )

    comp_qs = Compromiso.objects.filter(fecha__range=(inicio_periodo, fin_periodo))
    cartas_qs = CartaOficinaPartes.objects.filter(fecha_ingreso__range=(inicio_periodo, fin_periodo))
    ev_deleg_qs = Evidencia.objects.filter(fecha_registro__range=(inicio_periodo, fin_periodo))
    gest_pend_qs = GestionSocial.objects.filter(
        validacion__in=["Pendiente", "Solicitud de más antecedentes"]
    ).filter(
        Q(fecha_ejecucion__range=(inicio_periodo, fin_periodo))
        | Q(fecha_ejecucion__isnull=True, fecha_registro__date__range=(inicio_periodo, fin_periodo))
    )

    if delegacion:
        comp_qs = comp_qs.filter(territorio=delegacion)
        cartas_qs = cartas_qs.filter(delegacion=delegacion)
        ev_deleg_qs = ev_deleg_qs.filter(funcionario__perfil__delegacion=delegacion)
        gest_pend_qs = gest_pend_qs.filter(
            Q(caso__delegacion=delegacion) | Q(caso__funcionario__perfil__delegacion=delegacion)
        )

    comp_estados = {
        "Pendiente": comp_qs.filter(estado="Pendiente").count(),
        "En proceso": comp_qs.filter(estado="En proceso").count(),
        "Completado": comp_qs.filter(estado="Completado").count(),
        "Rechazado": comp_qs.filter(estado="Rechazado").count(),
    }

    comp_vencidos_qs = (
        comp_qs.exclude(estado__in=["Completado", "Rechazado"])
        .filter(Q(estado="Vencido") | Q(fecha_limite__lt=referencia))
        .select_related("responsable", "territorio")
        .order_by("fecha_limite", "fecha")
    )
    total_compromisos_vencidos = comp_vencidos_qs.count()
    total_gestiones_pendientes = gest_pend_qs.count()
    total_pendientes_verificacion = total_revision + total_gestiones_pendientes
    funcionarios_rezagados = [p for p in equipo_calculado if p["en_rezago"]]

    alertas_operativas = {
        "compromisos_vencidos": list(comp_vencidos_qs[:8]),
        "total_compromisos_vencidos": total_compromisos_vencidos,
        "total_evidencias_pendientes": total_revision,
        "total_gestiones_pendientes": total_gestiones_pendientes,
        "total_pendientes_verificacion": total_pendientes_verificacion,
        "funcionarios_rezagados": funcionarios_rezagados,
        "total_rezagados": len(funcionarios_rezagados),
        "total_alertas": total_compromisos_vencidos + total_pendientes_verificacion + len(funcionarios_rezagados),
        "umbral_dias_sin_ingreso": UMBRAL_DIAS_SIN_INGRESO,
    }


    ev_deleg_lista = list(ev_deleg_qs.select_related("subtipo_atencion", "vecino", "compromiso_vinculado"))
    meses = _meses_en_rango(inicio_periodo, fin_periodo)
    tend_labels, tend_reg, tend_aprob = [], [], []
    for anio, mes, etiqueta in meses:
        evs_m = [e for e in ev_deleg_lista if e.fecha_registro.year == anio and e.fecha_registro.month == mes]
        tend_labels.append(etiqueta)
        tend_reg.append(len(evs_m))
        tend_aprob.append(sum(e.puntaje_valido for e in evs_m))

    charts = {
        "semaforo_equipo": {
            "labels": [p["nombre"] for p in equipo_calculado],
            "values": [p["porcentaje"] for p in equipo_calculado],
            "colors": [p["color"] for p in equipo_calculado],
        },
        "carga_trabajo": {
            "labels": [p["nombre"] for p in equipo_calculado],
            "registradas": [p["carga_total"] for p in equipo_calculado],
            "validas": [p["ev_puntaje_valido"] for p in equipo_calculado],
        },
        "compromisos": {
            "labels": list(comp_estados.keys()),
            "values": list(comp_estados.values()),
        },
        "tendencia": {
            "labels": tend_labels,
            "registradas": tend_reg,
            "aprobadas": tend_aprob,
        },
    }

    return {
        "equipo": equipo_calculado,
        "avance_global": avance_global,
        "barra_global": min(int(avance_global), 100),
        "meta_esperada_pct": meta_esperada_pct,
        "diferencia_global_pct": diferencia_global_pct,
        "dias_totales_periodo": dias_totales_periodo,
        "dias_transcurridos": dias_transcurridos,
        "semaforo_global": semaforo_global,
        "total_aprobadas": total_aprobadas,
        "total_puntaje_valido": total_puntaje_valido,
        "total_revision": total_revision,
        "total_general": total_general,
        "total_compromisos": sum(comp_estados.values()),
        "total_cartas": cartas_qs.count(),
        "comp_estados": comp_estados,
        "alertas_operativas": alertas_operativas,
        "charts": charts,
    }


def enviar_notificacion_ajuste(ajuste: AjusteDesempeno) -> tuple[bool, str]:
    """
    Envía un correo formal al funcionario cuando el Delegado le hace llegar
    una Felicitación o un Reclamo/Penalización recibido desde fuera del sistema.
    """
    destinatario = (ajuste.funcionario.email or "").strip()
    if not destinatario:
        return False, "El funcionario no tiene correo registrado; el ajuste quedó visible en su Panel."

    delegado_nombre = ajuste.registrado_por.get_full_name().strip() or ajuste.registrado_por.username
    funcionario_nombre = ajuste.funcionario.get_full_name().strip() or ajuste.funcionario.username
    signo = "+" if float(ajuste.porcentaje_ajuste) >= 0 else ""

    asunto = f"[SGR] {ajuste.tipo} registrada en tu desempeño ({ajuste.trimestre.codigo})"
    cuerpo = (
        f"Hola {funcionario_nombre},\n\n"
        f"Tu jefatura ({delegado_nombre}) ha registrado una {ajuste.tipo.lower()} recibida para tu gestión "
        f"en el período {ajuste.trimestre.nombre}.\n\n"
        f"- Tipo: {ajuste.tipo}\n"
        f"- Impacto en semáforo: {signo}{ajuste.porcentaje_ajuste}%\n"
        f"- Motivo / detalle: {ajuste.motivo}\n\n"
        f"Puedes revisar el detalle y su respaldo en tu Panel Operativo del SGR.\n\n"
        f"Sistema de Gestión de Resultados (SGR) · Ilustre Municipalidad de La Serena"
    )

    try:
        correo = EmailMessage(
            subject=asunto,
            body=cuerpo,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[destinatario],
        )
        if ajuste.archivo_respaldo:
            with ajuste.archivo_respaldo.open("rb") as fh:
                correo.attach(ajuste.archivo_respaldo.name.split("/")[-1], fh.read())
        correo.send(fail_silently=False)
        return True, f"Se notificó por correo a {destinatario}."
    except Exception:
        return False, "El ajuste fue guardado, pero no se pudo enviar el correo (revisa configuración SMTP)."