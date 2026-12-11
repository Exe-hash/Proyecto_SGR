from io import StringIO
import shutil
import tempfile
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from principal import urls as principal_urls
from principal import views
from principal.forms import AsignacionMetaForm, ROLES_BASE_SISTEMA, RolForm
from principal.metricas import (
    calcular_avance_esperado_periodo,
    calcular_resumen_equipo,
    calcular_resumen_funcionario,
    clasificar_semaforo,
    contar_dias_habiles,
)
from principal.models import (
    AjusteDesempeno,
    AsignacionMeta,
    Ausencia,
    Cargo,
    CartaOficinaPartes,
    CasoSocial,
    CatalogoMeta,
    Compromiso,
    Delegacion,
    Dirigencia,
    Evidencia,
    GestionSocial,
    JuntaVecinos,
    Observacion,
    PerfilUsuario,
    RegistroAuditoria,
    SubtipoAtencion,
    Territorio,
    TipoAtencion,
    TipoOrganizacion,
    Trimestre,
    Vecino,
)
from principal.reglas import (
    contar_actividades_del_dia,
    motivos_sin_puntaje_evidencia,
    validar_limite_diario,
    validar_registro_editable,
    validar_semana_abierta,
    validar_trimestre_abierto,
    vincular_vecino_a_organizacion,
)

# PNG válido de 1x1 píxel para pruebas de subida sin ensuciar media/
PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _primera_opcion(modelo, campo, respaldo):
    choices = modelo._meta.get_field(campo).choices
    return choices[0][0] if choices else respaldo


def _url_de_vista(vista_func, *args):
    for pattern in principal_urls.urlpatterns:
        if getattr(pattern, "callback", None) == vista_func:
            return reverse(f"principal:{pattern.name}", args=args)
    raise AssertionError(f"No se encontró ruta registrada para {vista_func.__name__}")


def _archivo_png(nombre="evidencia.png"):
    return SimpleUploadedFile(nombre, PNG_1X1, content_type="image/png")


class BaseSGRTestCase(TestCase):
    """Prepara delegaciones, territorios, roles, usuarios y trimestre abierto para las suites."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_tmp = tempfile.mkdtemp(prefix="sgr_test_media_")
        cls._override_media = override_settings(MEDIA_ROOT=cls._media_tmp)
        cls._override_media.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override_media.disable()
        shutil.rmtree(cls._media_tmp, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        self.hoy = timezone.localdate()

        self.g_func, _ = Group.objects.get_or_create(name="Funcionario")
        self.g_sup, _ = Group.objects.get_or_create(name="Delegado")
        self.g_coord, _ = Group.objects.get_or_create(name="Coordinador")
        self.g_admin, _ = Group.objects.get_or_create(name="Administrador")

        self.deleg_a = Delegacion.objects.create(nombre="Delegación Antena", activa=True)
        self.deleg_b = Delegacion.objects.create(nombre="Delegación Las Compañías", activa=True)

        self.terr_a = Territorio.objects.create(delegacion=self.deleg_a, nombre="Antena", activo=True)
        self.terr_b = Territorio.objects.create(delegacion=self.deleg_b, nombre="Las Compañías", activo=True)

        self.cargo_gestor = Cargo.objects.create(
            nombre="Gestor Territorial",
            es_area_social=False,
            meta_minima_porcentaje=80,
            activo=True,
        )

        self.func1 = self._crear_usuario("11.111.111-1", "func1@laserena.cl", self.g_func, self.deleg_a)
        self.func2 = self._crear_usuario("22.222.222-2", "func2@laserena.cl", self.g_func, self.deleg_a)
        self.func_b = self._crear_usuario("25.252.525-5", "funcb@laserena.cl", self.g_func, self.deleg_b)
        self.sup_a = self._crear_usuario("33.333.333-3", "sup_a@laserena.cl", self.g_sup, self.deleg_a)
        self.sup_b = self._crear_usuario("44.444.444-4", "sup_b@laserena.cl", self.g_sup, self.deleg_b)
        self.coord = self._crear_usuario("45.454.545-5", "coord@laserena.cl", self.g_coord, self.deleg_a)
        self.admin = self._crear_usuario("55.555.555-5", "admin@laserena.cl", self.g_admin, self.deleg_a)

        self.trimestre_abierto = Trimestre.objects.create(
            codigo="2026-Q4",
            nombre="Trimestre 4 2026",
            fecha_inicio=date(2026, 10, 1),
            fecha_termino=date(2026, 12, 31),
            dias_computables=60,
            tope_maximo_porcentaje=120,
            cerrado=False,
        )

    def _crear_usuario(self, username, email, grupo, delegacion, debe_cambiar_clave=False):
        user = User.objects.create_user(
            username=username,
            email=email,
            password="ClaveSegura123!",
            first_name="Usuario",
            last_name=username[:6],
        )
        user.groups.add(grupo)
        PerfilUsuario.objects.create(
            usuario=user,
            delegacion=delegacion,
            cargo=self.cargo_gestor,
            debe_cambiar_clave=debe_cambiar_clave,
        )
        return user


class ControlAccesoPorRolTests(TestCase):
    def setUp(self):
        self.funcionario = User.objects.create_user(
            username="funcionario_test",
            password="ClaveDePrueba123",
        )
        self.delegado = User.objects.create_user(
            username="delegado_test",
            password="ClaveDePrueba123",
        )
        self.coordinador = User.objects.create_user(
            username="coordinador_test",
            password="ClaveDePrueba123",
        )
        self.administrador = User.objects.create_user(
            username="admin_test",
            password="ClaveDePrueba123",
        )

        grupo_funcionario, _ = Group.objects.get_or_create(name="Funcionario")
        grupo_delegado, _ = Group.objects.get_or_create(name="Delegado")
        grupo_coordinador, _ = Group.objects.get_or_create(name="Coordinador")
        grupo_administrador, _ = Group.objects.get_or_create(name="Administrador")

        self.funcionario.groups.add(grupo_funcionario)
        self.delegado.groups.add(grupo_delegado)
        self.coordinador.groups.add(grupo_coordinador)
        self.administrador.groups.add(grupo_administrador)

    def test_landing_es_publico(self):
        respuesta = self.client.get(reverse("principal:landing"))
        self.assertEqual(respuesta.status_code, 200)

    def test_funcionario_accede_a_registro_de_actividades(self):
        self.client.force_login(self.funcionario)
        respuesta = self.client.get(reverse("principal:actividades"))
        self.assertEqual(respuesta.status_code, 200)

    def test_funcionario_no_accede_a_resumen_de_equipo_ni_asignar_tareas(self):
        self.client.force_login(self.funcionario)
        self.assertEqual(self.client.get(reverse("principal:equipo")).status_code, 403)
        self.assertEqual(self.client.get(reverse("principal:asignar_tareas")).status_code, 403)

    def test_delegado_accede_a_equipo_verificacion_y_asignar_tareas(self):
        self.client.force_login(self.delegado)
        self.assertEqual(self.client.get(reverse("principal:panel")).status_code, 200)
        self.assertEqual(self.client.get(reverse("principal:equipo")).status_code, 200)
        self.assertEqual(self.client.get(reverse("principal:verificacion")).status_code, 200)
        self.assertEqual(self.client.get(reverse("principal:asignar_tareas")).status_code, 200)

    def test_usuario_sin_sesion_es_redirigido_al_inicio(self):
        respuesta = self.client.get(reverse("principal:panel"))
        self.assertEqual(respuesta.status_code, 302)
        self.assertIn(reverse("principal:inicio"), respuesta.url)


class SeguridadYPermisosTests(BaseSGRTestCase):
    def test_middleware_exige_cambio_de_contrasena_temporal(self):
        nuevo = self._crear_usuario(
            "66.666.666-6",
            "temp@laserena.cl",
            self.g_func,
            self.deleg_a,
            debe_cambiar_clave=True,
        )
        self.client.force_login(nuevo)
        resp = self.client.get(reverse("principal:panel"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("principal:cambiar_password_inicial"), resp.url)

    def test_funcionario_no_accede_a_administracion_ni_organizaciones(self):
        self.client.force_login(self.func1)
        self.assertEqual(self.client.get(reverse("principal:administracion")).status_code, 403)
        self.assertEqual(self.client.get(reverse("principal:organizaciones_lista")).status_code, 403)

    def test_proteccion_descarga_evidencia_por_delegacion(self):
        ev = Evidencia.objects.create(
            codigo="EVI-SEC-01",
            funcionario=self.func1,
            estado="Pendiente",
            fecha_registro=self.hoy,
            item_medir="Atención territorial",
            solicitud="Revisión luminaria",
            accion="Visita en terreno",
            contacto_nombre="María Pérez",
            contacto_telefono="+56912345678",
            fotografia=_archivo_png(),
        )
        url = reverse("principal:descargar_evidencia", args=[ev.id])

        # Delegado de otra delegación debe recibir 403
        self.client.force_login(self.sup_b)
        self.assertEqual(self.client.get(url).status_code, 403)

        # Delegado de la misma delegación sí accede
        self.client.force_login(self.sup_a)
        resp_ok = self.client.get(url)
        self.assertEqual(resp_ok.status_code, 200)
        resp_ok.close()


class ReglasNegocioYVerificacionTests(BaseSGRTestCase):
    def setUp(self):
        super().setUp()
        area_val = _primera_opcion(TipoAtencion, "area", "Territorial")
        self.tipo_at = TipoAtencion.objects.create(nombre="Gestión Comunitaria", area=area_val, activo=True)
        self.subtipo_normal = SubtipoAtencion.objects.create(
            tipo_atencion=self.tipo_at,
            nombre="Operativo en terreno",
            es_coordinacion=False,
            activo=True,
        )
        self.subtipo_coord = SubtipoAtencion.objects.create(
            tipo_atencion=self.tipo_at,
            nombre="Envío de correos / coordinación previa",
            es_coordinacion=True,
            activo=True,
        )

    def test_regla_1_usuario_delegado_no_contabiliza(self):
        ev = Evidencia.objects.create(
            codigo="EVI-R1",
            funcionario=self.func1,
            estado="Aprobada",
            fecha_registro=self.hoy,
            item_medir="Atención",
            solicitud="Solicitud interna del delegado",
            accion="Gestión interna",
            contacto_nombre="Delegado Municipal",
            contacto_telefono="+56911111111",
            subtipo_atencion=self.subtipo_normal,
            es_usuario_delegado=True,
        )
        self.assertEqual(ev.puntaje_valido, 0)
        self.assertTrue(motivos_sin_puntaje_evidencia(ev))

    def test_regla_2_sin_nombre_o_telefono_no_obtiene_puntaje(self):
        ev = Evidencia.objects.create(
            codigo="EVI-R2",
            funcionario=self.func1,
            estado="Aprobada",
            fecha_registro=self.hoy,
            item_medir="Atención",
            solicitud="Consulta sin fono",
            accion="Orientación entregada",
            contacto_nombre="Pedro Soto",
            contacto_telefono="",
            subtipo_atencion=self.subtipo_normal,
        )
        self.assertEqual(ev.puntaje_valido, 0)
        self.assertTrue(motivos_sin_puntaje_evidencia(ev))

    def test_regla_3_bloquea_octava_actividad_en_el_mismo_dia(self):
        for idx in range(7):
            Evidencia.objects.create(
                codigo=f"EVI-DIA-{idx}",
                funcionario=self.func1,
                estado="Pendiente",
                fecha_registro=self.hoy,
                item_medir="Atención",
                solicitud=f"Actividad {idx}",
                accion="Ejecutada",
                contacto_nombre="Vecino Prueba",
                contacto_telefono="+56922222222",
            )
        self.assertEqual(contar_actividades_del_dia(self.func1, self.hoy), 7)
        with self.assertRaises(ValidationError):
            validar_limite_diario(self.func1, self.hoy)

        self.client.force_login(self.func1)
        self.client.post(
            reverse("principal:actividades"),
            {
                "fecha": self.hoy.isoformat(),
                "actividad": "Octava actividad",
                "accion": "No debe guardarse",
                "contacto": "Vecino 8",
                "telefono": "+56988888888",
                "fotografia": _archivo_png("octava.png"),
            },
        )
        self.assertEqual(Evidencia.objects.filter(funcionario=self.func1, fecha_registro=self.hoy).count(), 7)

    def test_regla_4_cierre_semanal_abierto_lunes_y_bloqueado_martes(self):
        viernes_pasado = date(2026, 11, 20)
        lunes_siguiente = date(2026, 11, 23)
        martes_siguiente = date(2026, 11, 24)

        # El lunes aún se permite ingresar la semana anterior
        validar_semana_abierta(viernes_pasado, hoy=lunes_siguiente)

        # Desde el martes queda bloqueada la semana anterior
        with self.assertRaises(ValidationError):
            validar_semana_abierta(viernes_pasado, hoy=martes_siguiente)

    def test_regla_5_coordinacion_preparatoria_no_da_puntaje(self):
        ev = Evidencia.objects.create(
            codigo="EVI-R5",
            funcionario=self.func1,
            estado="Aprobada",
            fecha_registro=self.hoy,
            item_medir="Coordinación",
            solicitud="Coordinación de taller",
            accion="Envío de invitaciones por correo",
            contacto_nombre="Ana Rojas",
            contacto_telefono="+56933333333",
            subtipo_atencion=self.subtipo_coord,
        )
        self.assertEqual(ev.puntaje_valido, 0)
        self.assertTrue(motivos_sin_puntaje_evidencia(ev))

    def test_verificacion_cuatro_estados_e_inmutabilidad_tras_aprobacion(self):
        ev = Evidencia.objects.create(
            codigo="EVI-VER-01",
            funcionario=self.func1,
            estado="Pendiente",
            fecha_registro=self.hoy,
            item_medir="Atención",
            solicitud="Reparación sede",
            accion="Inspección inicial",
            contacto_nombre="Luis Vega",
            contacto_telefono="+56944444444",
            subtipo_atencion=self.subtipo_normal,
        )

        # Delegado pide más antecedentes
        self.client.force_login(self.sup_a)
        self.client.post(
            reverse("principal:verificacion"),
            {
                "tipo_registro": "evidencia",
                "registro_id": ev.id,
                "nuevo_estado": "Solicitud de más antecedentes",
                "observacion": "Falta foto panorámica",
            },
        )
        ev.refresh_from_db()
        self.assertEqual(ev.estado, "Solicitud de más antecedentes")

        # Delegado aprueba
        self.client.post(
            reverse("principal:verificacion"),
            {
                "tipo_registro": "evidencia",
                "registro_id": ev.id,
                "nuevo_estado": "Aprobada",
                "observacion": "Conforme",
            },
        )
        ev.refresh_from_db()
        self.assertEqual(ev.estado, "Aprobada")
        self.assertEqual(ev.puntaje_valido, 1)

        # Ni el funcionario ni el delegado pueden alterar un registro ya aprobado
        with self.assertRaises(ValidationError):
            validar_registro_editable(ev.estado)

        self.client.force_login(self.func1)
        self.client.post(
            reverse("principal:evidencias"),
            {
                "accion": "editar_evidencia",
                "evidencia_id": ev.id,
                "solicitud": "Intento alterar aprobado",
                "accion_realizada": "No debe cambiar",
            },
        )
        ev.refresh_from_db()
        self.assertEqual(ev.solicitud, "Reparación sede")
        self.assertEqual(ev.estado, "Aprobada")


class TuboYPropiedadTests(BaseSGRTestCase):
    def test_funcionario_solo_edita_sus_propios_compromisos_y_no_puede_cerrarlos(self):
        comp = Compromiso.objects.create(
            codigo="COM-PROP-01",
            titulo="Limpieza microbasural",
            territorio=self.deleg_a,
            sector=self.terr_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Carmen Díaz",
            fecha=self.hoy,
            plazo="3 días",
        )

        # Otro funcionario consulta el Tubo (200), pero no puede editar (403)
        self.client.force_login(self.func2)
        self.assertEqual(self.client.get(reverse("principal:agenda")).status_code, 200)
        resp_forbidden = self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp.codigo, "nuevo_estado": "En proceso", "observacion": "Intento ajeno"},
        )
        self.assertEqual(resp_forbidden.status_code, 403)

        # El dueño puede avanzar a "En proceso"
        self.client.force_login(self.func1)
        self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp.codigo, "nuevo_estado": "En proceso", "observacion": "Trabajando"},
        )
        comp.refresh_from_db()
        self.assertEqual(comp.estado, "En proceso")

        # El funcionario NO puede marcar Completado ni Rechazado (403)
        resp_comp = self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp.codigo, "nuevo_estado": "Completado", "observacion": "Intento autocierre"},
        )
        self.assertEqual(resp_comp.status_code, 403)
        resp_rech = self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp.codigo, "nuevo_estado": "Rechazado", "observacion": "Intento autorechazo"},
        )
        self.assertEqual(resp_rech.status_code, 403)
        comp.refresh_from_db()
        self.assertEqual(comp.estado, "En proceso")

        # El Delegado sí puede marcar Completado; luego queda inmutable
        self.client.force_login(self.sup_a)
        self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp.codigo, "nuevo_estado": "Completado", "observacion": "Aprobado por delegado"},
        )
        comp.refresh_from_db()
        self.assertEqual(comp.estado, "Completado")

        # Ya completado no vuelve atrás
        self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp.codigo, "nuevo_estado": "Pendiente", "observacion": "Reabrir"},
        )
        comp.refresh_from_db()
        self.assertEqual(comp.estado, "Completado")

    def test_fecha_limite_tarea_no_se_puede_modificar_ni_por_administrador(self):
        fecha_original = date(2026, 12, 1)
        comp = Compromiso.objects.create(
            codigo="TAR-FIJA-01",
            titulo="Inspección inicial",
            territorio=self.deleg_a,
            sector=self.terr_a,
            responsable=self.func1,
            creado_por=self.sup_a,
            estado="Pendiente",
            prioridad="Media",
            area="Tubo de trabajo",
            solicitante="Delegado",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=fecha_original,
        )

        self.client.force_login(self.admin)
        self.client.post(
            reverse("principal:asignar_tareas"),
            {
                "accion": "editar",
                "tarea_id": comp.id,
                "funcionario_id": self.func2.id,
                "territorio_id": self.terr_a.id,
                "titulo": "Inspección reasignada",
                "descripcion": "Detalle actualizado",
                "prioridad": "Alta",
                "fecha_limite": "2026-12-30",
            },
        )
        comp.refresh_from_db()
        self.assertEqual(comp.titulo, "Inspección reasignada")
        self.assertEqual(comp.responsable, self.func2)
        self.assertEqual(comp.fecha_limite, fecha_original)
        self.assertEqual(comp.plazo, "5 días")

    def test_tubo_cartas_creacion_y_propiedad(self):
        url_crear = _url_de_vista(views.crear_carta)
        url_editar = _url_de_vista(views.editar_carta)

        self.client.force_login(self.func1)
        self.client.post(
            url_crear,
            {
                "numero_carta": "C-101",
                "remitente": "Carlos Muñoz",
                "rut_remitente": "15.432.198-7",
                "telefono": "+56955555555",
                "actividad_tema": "Solicitud de poda de árboles",
                "para": "Alcaldesa",
            },
        )
        carta = CartaOficinaPartes.objects.get(numero_carta="C-101")
        self.assertEqual(carta.responsable, self.func1)

        # Otro funcionario no puede modificar una carta ajena
        self.client.force_login(self.func2)
        resp = self.client.post(
            url_editar,
            {"carta_id": carta.id, "actividad_tema": "Editado sin permiso", "estado": "En proceso"},
        )
        self.assertEqual(resp.status_code, 403)


class OrganizacionesYCatalogosTests(BaseSGRTestCase):
    def test_delegado_gestiona_tipos_organizacion_y_bloquea_doble_presidente(self):
        self.client.force_login(self.sup_a)

        # Crear tipo dinámico de organización
        self.client.post(
            reverse("principal:tipo_organizacion_crear"),
            {"nombre": "Agrupación Ambientalista", "descripcion": "Cuidado de áreas verdes", "activo": "on"},
        )
        tipo = TipoOrganizacion.objects.get(nombre="Agrupación Ambientalista")

        # Crear organización en su delegación
        self.client.post(
            reverse("principal:organizacion_crear"),
            {
                "nombre": "Agrupación Verde Antena",
                "tipo": tipo.id,
                "territorio": self.terr_a.id,
                "direccion": "Av. 18 de Septiembre 123",
                "socios_activos": 25,
                "personalidad_juridica": "4010",
                "activa": "on",
            },
        )
        org = JuntaVecinos.objects.get(nombre="Agrupación Verde Antena")

        # Asignar primer Presidente
        url_dir = reverse("principal:organizacion_directiva", args=[org.id])
        self.client.post(
            url_dir,
            {
                "rut": "12.345.678-5",
                "nombre_completo": "Juana Morales",
                "telefono": "+56966666666",
                "cargo_dirigencia": "Presidente",
                "fecha_inicio": self.hoy.isoformat(),
            },
        )
        # Intentar asignar un segundo Presidente vigente -> debe rechazarse
        self.client.post(
            url_dir,
            {
                "rut": "13.456.789-2",
                "nombre_completo": "Roberto Araya",
                "telefono": "+56977777777",
                "cargo_dirigencia": "Presidente",
                "fecha_inicio": self.hoy.isoformat(),
            },
        )
        self.assertEqual(Dirigencia.objects.filter(junta_vecinos=org, cargo_dirigencia="Presidente", vigente=True).count(), 1)

        # Delegado de otra delegación recibe 403
        self.client.force_login(self.sup_b)
        self.assertEqual(self.client.get(reverse("principal:organizacion_editar", args=[org.id])).status_code, 403)

    def test_vinculacion_rapida_vecino_y_api_autocompletado(self):
        tipo = TipoOrganizacion.objects.create(nombre="Junta de Vecinos", activo=True)
        org = JuntaVecinos.objects.create(nombre="JJVV El Faro", tipo=tipo, territorio=self.terr_a, activa=True)
        vecino = Vecino.objects.create(rut="14.111.222-3", nombre_completo="Elena Flores", telefono="+56910101010")

        # Sin organización ("No pertenece a ninguna") no crea membresía
        vincular_vecino_a_organizacion(vecino, "")
        self.assertEqual(Dirigencia.objects.filter(vecino=vecino).count(), 0)

        # Con organización vincula una sola vez como Socio
        vincular_vecino_a_organizacion(vecino, str(org.id))
        vincular_vecino_a_organizacion(vecino, str(org.id))
        self.assertEqual(Dirigencia.objects.filter(vecino=vecino, junta_vecinos=org, vigente=True).count(), 1)

        # API devuelve el vecino y preselecciona su organización
        self.client.force_login(self.func1)
        resp = self.client.get(reverse("principal:api_buscar_vecino"), {"rut": "14111222-3"})
        datos = resp.json()
        self.assertTrue(datos["encontrado"])
        self.assertEqual(datos["junta_vecinos_id"], org.id)

    def test_asignacion_meta_valida_tope_ponderacion_100_y_roles_protegidos(self):
        m1 = CatalogoMeta.objects.create(codigo="M-01", nombre="Atenciones", cargo_sugerido=self.cargo_gestor, activa=True)
        m2 = CatalogoMeta.objects.create(codigo="M-02", nombre="Terrenos", cargo_sugerido=self.cargo_gestor, activa=True)

        AsignacionMeta.objects.create(
            funcionario=self.func1,
            trimestre=self.trimestre_abierto,
            catalogo_meta=m1,
            cantidad_exigida=10,
            ponderacion=70,
            tope_cumplimiento=120,
        )

        # 70% + 40% = 110% -> el formulario debe rechazarlo
        form_excedido = AsignacionMetaForm(
            data={
                "funcionario": self.func1.id,
                "trimestre": self.trimestre_abierto.id,
                "catalogo_meta": m2.id,
                "cantidad_exigida": 5,
                "ponderacion": 40,
                "tope_cumplimiento": 120,
            }
        )
        self.assertFalse(form_excedido.is_valid())
        self.assertIn("ponderacion", form_excedido.errors)

        # Rol base no puede eliminarse desde el CRUD de Administración
        self.client.force_login(self.admin)
        self.client.post(reverse("principal:catalogo_accion", args=["roles", self.g_func.id]))
        self.assertTrue(Group.objects.filter(pk=self.g_func.id).exists())


class MetasAusenciasYCorreoTests(BaseSGRTestCase):
    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_felicitacion_exige_respaldo_formal_y_envia_correo_al_funcionario(self):
        url_ajuste = _url_de_vista(views.registrar_ajuste_desempeno)
        self.client.force_login(self.sup_a)

        # Sin archivo de respaldo -> rechazada
        self.client.post(
            url_ajuste,
            {
                "funcionario_id": self.func1.id,
                "trimestre_id": self.trimestre_abierto.id,
                "tipo": "Felicitación",
                "porcentaje_ajuste": "5",
                "motivo": "Buen trato en operativo",
            },
        )
        self.assertEqual(AjusteDesempeno.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

        # Con respaldo formal PDF -> aprobada y envía notificación por correo
        respaldo = SimpleUploadedFile("oficio_delegado.pdf", b"%PDF-1.4 respaldo", content_type="application/pdf")
        self.client.post(
            url_ajuste,
            {
                "funcionario_id": self.func1.id,
                "trimestre_id": self.trimestre_abierto.id,
                "tipo": "Felicitación",
                "porcentaje_ajuste": "5",
                "motivo": "Felicitación formal del delegado",
                "archivo_respaldo": respaldo,
            },
        )
        self.assertEqual(AjusteDesempeno.objects.count(), 1)
        ajuste = AjusteDesempeno.objects.first()
        self.assertEqual(ajuste.porcentaje_ajuste, Decimal("5"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(self.func1.email, mail.outbox[0].to)

    def test_ausencia_y_dashboard_funcionan_con_metas_al_tope_120(self):
        cat = CatalogoMeta.objects.create(codigo="M-120", nombre="Atenciones", cargo_sugerido=self.cargo_gestor, activa=True)
        asig = AsignacionMeta.objects.create(
            funcionario=self.func1,
            trimestre=self.trimestre_abierto,
            catalogo_meta=cat,
            cantidad_exigida=10,
            ponderacion=100,
            tope_cumplimiento=120,
        )

        # 15 evidencias aprobadas sobre meta de 10 (150% bruto -> tope 120%)
        for idx in range(15):
            Evidencia.objects.create(
                codigo=f"EVI-CAP-{idx}",
                funcionario=self.func1,
                estado="Aprobada",
                fecha_registro=self.hoy,
                item_medir=cat.nombre,
                solicitud=f"Solicitud {idx}",
                accion="Resuelta",
                contacto_nombre="Vecino",
                contacto_telefono="+56999999999",
                trimestre=self.trimestre_abierto,
                asignacion_meta=asig,
            )

        # Registrar ausencia por el delegado
        url_ausencia = _url_de_vista(views.registrar_ausencia)
        tipo_aus = _primera_opcion(Ausencia, "tipo_ausencia", "Licencia médica")
        self.client.force_login(self.sup_a)
        self.client.post(
            url_ausencia,
            {
                "funcionario_id": self.func1.id,
                "trimestre_id": self.trimestre_abierto.id,
                "tipo_ausencia": tipo_aus,
                "fecha_inicio": self.hoy.isoformat(),
                "fecha_termino": self.hoy.isoformat(),
                "dias_descontados": "10",
                "observacion": "Licencia informada por delegado",
            },
        )
        self.assertEqual(Ausencia.objects.filter(funcionario=self.func1).count(), 1)

        # Verificar que tanto Equipo como Mi Panel rendericen correctamente y muestren tope 120%
        self.assertEqual(self.client.get(reverse("principal:equipo")).status_code, 200)
        self.client.force_login(self.func1)
        resp_panel = self.client.get(reverse("principal:panel"))
        self.assertEqual(resp_panel.status_code, 200)
        self.assertContains(resp_panel, "120")


class Bloque1PanelYTuboTests(BaseSGRTestCase):
    def test_panel_usa_grilla_uniforme_de_3_columnas_y_graficos_controlados(self):
        self.client.force_login(self.func1)
        resp = self.client.get(reverse("principal:panel"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertEqual(html.count('class="panel-cards-grid"'), 2)
        self.assertEqual(html.count('class="panel-chart-wrap"'), 3)
        self.assertEqual(html.count("maintainAspectRatio: false"), 3)
        self.assertNotIn("col-lg-5", html)
        self.assertNotIn("col-lg-3", html)

    def test_aprobar_evidencia_sincroniza_compromiso_a_completado_y_registra_historial(self):
        comp = Compromiso.objects.create(
            codigo="COM-SYNC-EV",
            titulo="Reparación vereda sector Antena",
            territorio=self.deleg_a,
            sector=self.terr_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Juan Pérez",
            fecha=self.hoy,
            plazo=self.hoy.isoformat(),
            fecha_limite=self.hoy,
        )
        ev = Evidencia.objects.create(
            codigo="EVI-SYNC-01",
            funcionario=self.func1,
            estado="Pendiente",
            fecha_registro=self.hoy,
            item_medir="Atención territorial",
            solicitud="Reparación vereda",
            accion="Ejecutada en terreno",
            contacto_nombre="Juan Pérez",
            contacto_telefono="+56912345678",
            compromiso_vinculado=comp,
        )

        self.client.force_login(self.sup_a)
        resp = self.client.post(
            reverse("principal:verificacion"),
            {
                "tipo_registro": "evidencia",
                "registro_id": ev.id,
                "nuevo_estado": "Aprobada",
                "observacion": "Trabajo verificado en terreno",
            },
        )
        self.assertEqual(resp.status_code, 302)

        ev.refresh_from_db()
        comp.refresh_from_db()
        self.assertEqual(ev.estado, "Aprobada")
        self.assertEqual(comp.estado, "Completado")

        obs = comp.observaciones.first()
        self.assertIsNotNone(obs)
        self.assertEqual(obs.autor, self.sup_a)
        self.assertEqual(obs.revisor, self.sup_a)
        self.assertIn("Pendiente → Completado", obs.texto)
        self.assertIn("EVI-SYNC-01", obs.texto)
        self.assertIn("Trabajo verificado en terreno", obs.texto)

    def test_aprobar_gestion_social_sincroniza_compromiso_derivado_a_completado(self):
        caso = CasoSocial.objects.create(
            rut="16.543.210-4",
            usuario_nombre="Rosa Silva",
            telefono="+56933334444",
            delegacion=self.deleg_a,
            funcionario=self.func1,
        )
        comp = Compromiso.objects.create(
            codigo="COM-SYNC-SOC",
            titulo="Derivación Social: Rosa Silva",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Área Social",
            solicitante="Rosa Silva",
            fecha=self.hoy,
            plazo="Por definir",
            fecha_limite=self.hoy,
        )
        gestion = GestionSocial.objects.create(
            caso=caso,
            sub_atencion="Orientación Social",
            accion_realizada="Entrega beneficio",
            fecha_ejecucion=self.hoy,
            detalle_accion="Entrega de canasta familiar",
            evidencia_codigo="SOC-G1",
            validacion="Pendiente",
            derivar_agenda=True,
            compromiso_derivado=comp,
        )

        self.client.force_login(self.sup_a)
        resp = self.client.post(
            reverse("principal:verificacion"),
            {
                "tipo_registro": "social",
                "registro_id": gestion.id,
                "nuevo_estado": "Aprobada",
                "observacion": "Respaldo social conforme",
            },
        )
        self.assertEqual(resp.status_code, 302)

        gestion.refresh_from_db()
        comp.refresh_from_db()
        self.assertEqual(gestion.validacion, "Aprobada")
        self.assertEqual(comp.estado, "Completado")

        obs = comp.observaciones.first()
        self.assertIsNotNone(obs)
        self.assertIn("Pendiente → Completado", obs.texto)
        self.assertIn("SOC-G1", obs.texto)

    def test_comando_sincronizar_compromisos_aprobados_dry_run_e_idempotente(self):
        comp_ev = Compromiso.objects.create(
            codigo="COM-FIX-EV",
            titulo="Pegado con evidencia aprobada",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino 1",
            fecha=self.hoy,
            plazo="Hoy",
        )
        Evidencia.objects.create(
            codigo="EVI-FIX-01",
            funcionario=self.func1,
            estado="Aprobada",
            revisor=self.sup_a,
            fecha_registro=self.hoy,
            item_medir="Atención",
            solicitud="Solicitud",
            accion="Acción",
            contacto_nombre="Vecino 1",
            contacto_telefono="+56911112222",
            compromiso_vinculado=comp_ev,
        )

        caso = CasoSocial.objects.create(
            rut="17.222.333-9",
            usuario_nombre="Pedro Campos",
            telefono="+56955556666",
            delegacion=self.deleg_a,
            funcionario=self.func1,
        )
        comp_soc = Compromiso.objects.create(
            codigo="COM-FIX-SOC",
            titulo="Pegado con gestión aprobada",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="En proceso",
            area="Área Social",
            solicitante="Pedro Campos",
            fecha=self.hoy,
            plazo="Hoy",
        )
        GestionSocial.objects.create(
            caso=caso,
            sub_atencion="Visita domiciliaria",
            accion_realizada="Informe social",
            fecha_ejecucion=self.hoy,
            detalle_accion="Informe emitido",
            evidencia_codigo="SOC-FIX-1",
            validacion="Aprobada",
            revisor=self.sup_a,
            derivar_agenda=True,
            compromiso_derivado=comp_soc,
        )

        comp_pendiente = Compromiso.objects.create(
            codigo="COM-PEND-NORMAL",
            titulo="Pendiente real sin aprobar",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino 2",
            fecha=self.hoy,
            plazo="5 días",
        )

        # Dry-run no debe modificar la BD
        out_dry = StringIO()
        call_command("sincronizar_compromisos_aprobados", "--dry-run", stdout=out_dry)
        comp_ev.refresh_from_db()
        comp_soc.refresh_from_db()
        self.assertEqual(comp_ev.estado, "Pendiente")
        self.assertEqual(comp_soc.estado, "En proceso")
        self.assertIn("DRY-RUN", out_dry.getvalue())

        # Ejecución real sincroniza los 2 desincronizados y respeta el pendiente normal
        out_run = StringIO()
        call_command("sincronizar_compromisos_aprobados", stdout=out_run)
        comp_ev.refresh_from_db()
        comp_soc.refresh_from_db()
        comp_pendiente.refresh_from_db()

        self.assertEqual(comp_ev.estado, "Completado")
        self.assertEqual(comp_soc.estado, "Completado")
        self.assertEqual(comp_pendiente.estado, "Pendiente")
        self.assertEqual(Observacion.objects.filter(compromiso=comp_ev).count(), 1)
        self.assertEqual(Observacion.objects.filter(compromiso=comp_soc).count(), 1)

        # Segunda ejecución es idempotente y no duplica observaciones
        out_idem = StringIO()
        call_command("sincronizar_compromisos_aprobados", stdout=out_idem)
        self.assertIn("No hay compromisos desincronizados", out_idem.getvalue())
        self.assertEqual(Observacion.objects.filter(compromiso=comp_ev).count(), 1)
        self.assertEqual(Observacion.objects.filter(compromiso=comp_soc).count(), 1)

    def test_agenda_registra_historial_en_cada_cambio_de_estado(self):
        comp = Compromiso.objects.create(
            codigo="COM-HIST-01",
            titulo="Seguimiento luminaria",
            territorio=self.deleg_a,
            sector=self.terr_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Luis Morales",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )

        # Cambio de estado sin observación manual debe quedar registrado igualmente
        self.client.force_login(self.func1)
        self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp.codigo, "nuevo_estado": "En proceso", "observacion": ""},
        )
        comp.refresh_from_db()
        self.assertEqual(comp.estado, "En proceso")
        obs1 = comp.observaciones.first()
        self.assertIsNotNone(obs1)
        self.assertEqual(obs1.autor, self.func1)
        self.assertIn("Cambio de estado: Pendiente → En proceso.", obs1.texto)

        # Delegado cierra con observación manual
        self.client.force_login(self.sup_a)
        self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp.codigo, "nuevo_estado": "Completado", "observacion": "Cierre validado"},
        )
        comp.refresh_from_db()
        self.assertEqual(comp.estado, "Completado")
        self.assertEqual(comp.observaciones.count(), 2)
        obs2 = comp.observaciones.first()
        self.assertEqual(obs2.autor, self.sup_a)
        self.assertEqual(obs2.revisor, self.sup_a)
        self.assertIn("Cambio de estado: En proceso → Completado.", obs2.texto)
        self.assertIn("Cierre validado", obs2.texto)

    def test_agenda_destaca_plazos_vencidos_y_proximos_a_vencer_excluyendo_cerrados(self):
        Compromiso.objects.create(
            codigo="COM-VENC-01",
            titulo="Compromiso atrasado",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino A",
            fecha=self.hoy,
            plazo="Atrasado",
            fecha_limite=self.hoy - timedelta(days=2),
        )
        Compromiso.objects.create(
            codigo="COM-PROX-01",
            titulo="Compromiso por vencer",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="En proceso",
            area="Gestión territorial",
            solicitante="Vecino B",
            fecha=self.hoy,
            plazo="2 días",
            fecha_limite=self.hoy + timedelta(days=2),
        )
        Compromiso.objects.create(
            codigo="COM-OK-01",
            titulo="Compromiso con holgura",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino C",
            fecha=self.hoy,
            plazo="10 días",
            fecha_limite=self.hoy + timedelta(days=10),
        )
        Compromiso.objects.create(
            codigo="COM-CERR-01",
            titulo="Compromiso ya cerrado con fecha pasada",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Completado",
            area="Gestión territorial",
            solicitante="Vecino D",
            fecha=self.hoy,
            plazo="Cerrado",
            fecha_limite=self.hoy - timedelta(days=5),
        )

        self.client.force_login(self.func1)
        resp = self.client.get(reverse("principal:agenda"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["total_vencidos"], 1)
        self.assertEqual(resp.context["total_proximos_vencer"], 1)

        por_codigo = {c.codigo: c for c in resp.context["compromisos_reales"]}
        self.assertEqual(por_codigo["COM-VENC-01"].alerta_plazo_ui, "vencido")
        self.assertEqual(por_codigo["COM-PROX-01"].alerta_plazo_ui, "proximo")
        self.assertEqual(por_codigo["COM-OK-01"].alerta_plazo_ui, "")
        self.assertEqual(por_codigo["COM-CERR-01"].alerta_plazo_ui, "")

        html = resp.content.decode("utf-8")
        self.assertIn("commitment-card--vencido", html)
        self.assertIn("commitment-card--proximo", html)
        self.assertIn("Vencido sin cierre", html)
        self.assertIn("Próximo a vencer", html)


class Bloque2RolesDelegadoYCoordinadorTests(BaseSGRTestCase):
    def test_cuatro_roles_base_protegidos_contra_borrado_y_renombrado(self):
        self.assertEqual(
            ROLES_BASE_SISTEMA,
            {"Funcionario", "Delegado", "Coordinador", "Administrador"},
        )
        self.client.force_login(self.admin)
        for grupo in (self.g_func, self.g_sup, self.g_coord, self.g_admin):
            # Protegido contra borrado en vista
            self.client.post(reverse("principal:catalogo_accion", args=["roles", grupo.id]))
            self.assertTrue(Group.objects.filter(pk=grupo.id).exists())

            # Protegido contra renombrado en formulario
            form = RolForm(data={"name": f"{grupo.name}_Renombrado"}, instance=grupo)
            self.assertFalse(form.is_valid())
            self.assertIn("name", form.errors)

    def test_matriz_permisos_coordinador_y_panel_sin_metas_personales(self):
        # Coordinador sin metas personales asignadas carga /panel/ sin errores
        self.client.force_login(self.coord)
        self.assertEqual(AsignacionMeta.objects.filter(funcionario=self.coord).count(), 0)
        resp_panel = self.client.get(reverse("principal:panel"))
        self.assertEqual(resp_panel.status_code, 200)

        # Incluso un Coordinador sin PerfilUsuario ni metas carga /panel/ sin error 500
        coord_sin_perfil = User.objects.create_user(
            username="coord_sin_perfil",
            email="coord.noperfil@laserena.cl",
            password="ClaveSegura123!",
        )
        coord_sin_perfil.groups.add(self.g_coord)
        self.client.force_login(coord_sin_perfil)
        self.assertEqual(self.client.get(reverse("principal:panel")).status_code, 200)

        # Accesos permitidos del Coordinador
        self.client.force_login(self.coord)
        self.assertEqual(self.client.get(reverse("principal:coordinacion")).status_code, 200)
        self.assertEqual(self.client.get(reverse("principal:equipo")).status_code, 200)
        self.assertEqual(self.client.get(reverse("principal:agenda")).status_code, 200)
        self.assertEqual(self.client.get(reverse("principal:catalogo_lista", args=["trimestres"])).status_code, 200)
        self.assertEqual(self.client.get(reverse("principal:catalogo_lista", args=["catalogo-metas"])).status_code, 200)
        self.assertEqual(
            self.client.get(reverse("principal:catalogo_lista", args=["asignaciones-meta"])).status_code,
            200,
        )

        # Accesos bloqueados (403) para Coordinador
        self.assertEqual(self.client.get(reverse("principal:administracion")).status_code, 403)
        self.assertEqual(self.client.get(reverse("principal:listar_usuarios")).status_code, 403)
        self.assertEqual(self.client.get(reverse("principal:catalogo_lista", args=["roles"])).status_code, 403)
        self.assertEqual(self.client.get(reverse("principal:verificacion")).status_code, 403)
        self.assertEqual(self.client.get(reverse("principal:actividades")).status_code, 403)
        self.assertEqual(self.client.get(reverse("principal:asignar_tareas")).status_code, 403)

    def test_coordinador_registra_observaciones_multi_delegacion_pero_no_cierra_compromisos(self):
        comp_b = Compromiso.objects.create(
            codigo="COM-COORD-B",
            titulo="Coordinación sector Las Compañías",
            territorio=self.deleg_b,
            sector=self.terr_b,
            responsable=self.func_b,
            creado_por=self.func_b,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino B",
            fecha=self.hoy,
            plazo="5 días",
        )
        self.client.force_login(self.coord)
        resp_get = self.client.get(reverse("principal:agenda"))
        self.assertEqual(resp_get.status_code, 200)
        self.assertTrue(resp_get.context["es_vista_global"])

        # Puede registrar observación cronológica multi-delegación (HU-24)
        resp_obs = self.client.post(
            reverse("principal:agenda"),
            {
                "codigo": comp_b.codigo,
                "nuevo_estado": "Pendiente",
                "observacion": "Coordinado con Dirección de Tránsito",
            },
        )
        self.assertEqual(resp_obs.status_code, 302)
        obs = comp_b.observaciones.first()
        self.assertIsNotNone(obs)
        self.assertEqual(obs.autor, self.coord)
        self.assertIn("Coordinado con Dirección de Tránsito", obs.texto)

        # No puede cerrar/cambiar estado del compromiso (403)
        resp_cierre = self.client.post(
            reverse("principal:agenda"),
            {"codigo": comp_b.codigo, "nuevo_estado": "Completado", "observacion": "Intento cierre"},
        )
        self.assertEqual(resp_cierre.status_code, 403)
        comp_b.refresh_from_db()
        self.assertEqual(comp_b.estado, "Pendiente")

    def test_delegado_aislamiento_estricto_en_ajustes_ausencias_y_reasignacion_hu15(self):
        respaldo = SimpleUploadedFile("oficio.pdf", b"%PDF-1.4 ok", content_type="application/pdf")
        url_ajuste = reverse("principal:registrar_ajuste_desempeno")
        url_ausencia = reverse("principal:registrar_ausencia")

        # Delegado A no puede registrar ajuste ni ausencia a funcionario de Delegación B (403)
        self.client.force_login(self.sup_a)
        resp_aj_403 = self.client.post(
            url_ajuste,
            {
                "funcionario_id": self.func_b.id,
                "trimestre_id": self.trimestre_abierto.id,
                "tipo": "Felicitación",
                "porcentaje_ajuste": "5",
                "motivo": "Intento otra delegación",
                "archivo_respaldo": respaldo,
            },
        )
        self.assertEqual(resp_aj_403.status_code, 403)

        tipo_aus = _primera_opcion(Ausencia, "tipo_ausencia", "Vacaciones")
        resp_aus_403 = self.client.post(
            url_ausencia,
            {
                "funcionario_id": self.func_b.id,
                "trimestre_id": self.trimestre_abierto.id,
                "tipo_ausencia": tipo_aus,
                "fecha_inicio": self.hoy.isoformat(),
                "fecha_termino": self.hoy.isoformat(),
                "dias_descontados": "2",
            },
        )
        self.assertEqual(resp_aus_403.status_code, 403)

        # Compromiso en Delegación A y compromiso en Delegación B
        comp_a = Compromiso.objects.create(
            codigo="COM-REASIG-A",
            titulo="Atención por cubrir",
            territorio=self.deleg_a,
            sector=self.terr_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino A",
            fecha=self.hoy,
            plazo="4 días",
        )
        comp_b = Compromiso.objects.create(
            codigo="COM-REASIG-B",
            titulo="Compromiso ajeno",
            territorio=self.deleg_b,
            sector=self.terr_b,
            responsable=self.func_b,
            creado_por=self.func_b,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino B",
            fecha=self.hoy,
            plazo="4 días",
        )

        # Delegado A no puede reasignar compromiso de Delegación B (403)
        resp_r1 = self.client.post(
            reverse("principal:agenda"),
            {
                "accion": "reasignar",
                "codigo": comp_b.codigo,
                "nuevo_responsable_id": self.func2.id,
                "motivo_reasignacion": "Intento cruzado",
            },
        )
        self.assertEqual(resp_r1.status_code, 403)

        # Delegado A no puede reasignar compromiso de A hacia funcionario de Delegación B (403)
        resp_r2 = self.client.post(
            reverse("principal:agenda"),
            {
                "accion": "reasignar",
                "codigo": comp_a.codigo,
                "nuevo_responsable_id": self.func_b.id,
                "motivo_reasignacion": "Intento destino cruzado",
            },
        )
        self.assertEqual(resp_r2.status_code, 403)
        comp_a.refresh_from_db()
        self.assertEqual(comp_a.responsable, self.func1)

        # Delegado A sí puede reasignar dentro de su delegación y deja rastro cronológico
        resp_ok = self.client.post(
            reverse("principal:agenda"),
            {
                "accion": "reasignar",
                "codigo": comp_a.codigo,
                "nuevo_responsable_id": self.func2.id,
                "motivo_reasignacion": "Licencia médica del titular",
            },
        )
        self.assertEqual(resp_ok.status_code, 302)
        comp_a.refresh_from_db()
        self.assertEqual(comp_a.responsable, self.func2)
        obs = comp_a.observaciones.first()
        self.assertIsNotNone(obs)
        self.assertIn("Reasignación de compromiso", obs.texto)
        self.assertIn("Licencia médica del titular", obs.texto)

        # Un compromiso ya Completado o bloqueado NUNCA se puede reasignar
        comp_a.estado = "Completado"
        comp_a.save(update_fields=["estado"])
        self.client.post(
            reverse("principal:agenda"),
            {
                "accion": "reasignar",
                "codigo": comp_a.codigo,
                "nuevo_responsable_id": self.func1.id,
                "motivo_reasignacion": "No debería cambiar",
            },
        )
        comp_a.refresh_from_db()
        self.assertEqual(comp_a.responsable, self.func2)

    def test_cargar_metas_periodo_por_cargo_respeta_periodos_cerrados(self):
        CatalogoMeta.objects.create(
            codigo="M-AUTO-1", nombre="Atenciones sede", cargo_sugerido=self.cargo_gestor, activa=True
        )
        CatalogoMeta.objects.create(
            codigo="M-AUTO-2", nombre="Operativos terreno", cargo_sugerido=self.cargo_gestor, activa=True
        )
        trimestre_cerrado = Trimestre.objects.create(
            codigo="2026-Q3",
            nombre="Trimestre 3 Cerrado",
            fecha_inicio=date(2026, 7, 1),
            fecha_termino=date(2026, 9, 30),
            dias_computables=62,
            tope_maximo_porcentaje=120,
            cerrado=True,
        )

        self.client.force_login(self.coord)

        # No permite cargar metas en período cerrado
        self.client.post(
            reverse("principal:cargar_metas_periodo"),
            {"trimestre_id": trimestre_cerrado.id, "cantidad_defecto": "15", "tope_cumplimiento": "120"},
        )
        self.assertEqual(AsignacionMeta.objects.filter(trimestre=trimestre_cerrado).count(), 0)

        # Carga en período abierto crea asignaciones idempotentes con suma 100% por funcionario
        self.client.post(
            reverse("principal:cargar_metas_periodo"),
            {"trimestre_id": self.trimestre_abierto.id, "cantidad_defecto": "15", "tope_cumplimiento": "120"},
        )
        asigs_f1 = AsignacionMeta.objects.filter(funcionario=self.func1, trimestre=self.trimestre_abierto)
        self.assertEqual(asigs_f1.count(), 2)
        self.assertEqual(sum(a.ponderacion for a in asigs_f1), 100)

        # Segunda ejecución es idempotente y no duplica
        total_antes = AsignacionMeta.objects.filter(trimestre=self.trimestre_abierto).count()
        self.client.post(
            reverse("principal:cargar_metas_periodo"),
            {"trimestre_id": self.trimestre_abierto.id, "cantidad_defecto": "15", "tope_cumplimiento": "120"},
        )
        self.assertEqual(AsignacionMeta.objects.filter(trimestre=self.trimestre_abierto).count(), total_antes)

    def test_exportar_informe_csv_alcance_delegado_vs_coordinador(self):
        # Delegado A solo exporta su delegación aunque intente pasar otro delegacion_id
        self.client.force_login(self.sup_a)
        resp_del = self.client.get(
            reverse("principal:exportar_informe_equipo"),
            {"delegacion_id": self.deleg_b.id},
        )
        self.assertEqual(resp_del.status_code, 200)
        contenido_del = resp_del.content.decode("utf-8-sig")
        self.assertIn(self.deleg_a.nombre, contenido_del)
        self.assertNotIn(self.deleg_b.nombre, contenido_del)

        # Coordinador exporta consolidado de todas las delegaciones
        self.client.force_login(self.coord)
        resp_coord = self.client.get(reverse("principal:exportar_informe_equipo"))
        self.assertEqual(resp_coord.status_code, 200)
        contenido_coord = resp_coord.content.decode("utf-8-sig")
        self.assertIn("Todas las delegaciones", contenido_coord)
        self.assertIn(self.deleg_a.nombre, contenido_coord)
        self.assertIn(self.deleg_b.nombre, contenido_coord)

    def test_cargar_datos_demo_migra_supervisor_a_delegado_y_crea_coord_demo_idempotente(self):
        # Simular escenario heredado donde todavía existe el grupo Supervisor con un usuario
        g_legacy, _ = Group.objects.get_or_create(name="Supervisor")
        usr_legacy = User.objects.create_user(username="legacy_sup", password="ClaveSegura123!")
        usr_legacy.groups.add(g_legacy)

        out1 = StringIO()
        call_command("cargar_datos_demo", stdout=out1)

        self.assertFalse(Group.objects.filter(name="Supervisor").exists())
        self.assertTrue(Group.objects.filter(name="Delegado").exists())
        self.assertTrue(Group.objects.filter(name="Coordinador").exists())

        usr_legacy.refresh_from_db()
        self.assertTrue(usr_legacy.groups.filter(name="Delegado").exists())

        coord_demo = User.objects.get(username="coord_demo")
        self.assertEqual(coord_demo.email, "coord.demo@laserena.cl")
        self.assertTrue(coord_demo.groups.filter(name="Coordinador").exists())

        sup_antena = User.objects.get(username="sup_antena")
        self.assertTrue(sup_antena.groups.filter(name="Delegado").exists())

        # Segunda ejecución idempotente
        out2 = StringIO()
        call_command("cargar_datos_demo", stdout=out2)
        self.assertEqual(Group.objects.filter(name="Delegado").count(), 1)
        self.assertEqual(User.objects.filter(username="coord_demo").count(), 1)


class Bloque3BrechasMVPYAjustesTests(BaseSGRTestCase):
    """Pruebas del Bloque 3: Auditoría, Semáforo proporcional, Bloqueo cerrado, CSV, Rezago/Alertas y Ajustes."""

    def test_auditoria_registra_operaciones_criticas_y_vista_solo_lectura_admin(self):
        # 1. Validación de evidencia en /verificacion/
        ev = Evidencia.objects.create(
            codigo="EVI-AUD-01",
            funcionario=self.func1,
            estado="Pendiente",
            fecha_registro=self.hoy,
            item_medir="Atención",
            solicitud="Solicitud auditable",
            accion="Acción realizada",
            contacto_nombre="Vecino",
            contacto_telefono="+56911111111",
            trimestre=self.trimestre_abierto,
        )
        self.client.force_login(self.sup_a)
        self.client.post(
            reverse("principal:verificacion"),
            {
                "tipo_registro": "evidencia",
                "registro_id": str(ev.id),
                "nuevo_estado": "Aprobada",
                "observacion": "Respaldo conforme",
            },
        )
        self.assertTrue(
            RegistroAuditoria.objects.filter(
                accion="VALIDACION",
                entidad="Evidencia",
                objeto_id="EVI-AUD-01",
                usuario=self.sup_a,
            ).exists()
        )

        # 2. Reasignación de compromiso en /agenda/
        func_a2 = self._crear_usuario("func_a2_aud", "func.a2@test.cl", self.g_func, self.deleg_a)
        comp = Compromiso.objects.create(
            codigo="COM-AUD-01",
            titulo="Compromiso auditable",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )
        self.client.post(
            reverse("principal:agenda"),
            {
                "accion": "reasignar",
                "codigo": comp.codigo,
                "nuevo_responsable_id": str(func_a2.id),
                "motivo_reasignacion": "Cobertura por licencia",
            },
        )
        self.assertTrue(
            RegistroAuditoria.objects.filter(
                accion="REASIGNACION",
                entidad="Compromiso",
                objeto_id="COM-AUD-01",
                usuario=self.sup_a,
            ).exists()
        )

        # 3. Cierre y reapertura de trimestre por Coordinador
        self.client.force_login(self.coord)
        self.client.post(reverse("principal:catalogo_accion", args=["trimestres", self.trimestre_abierto.id]))
        self.assertTrue(
            RegistroAuditoria.objects.filter(
                accion="CIERRE_TRIMESTRE",
                entidad="Trimestre",
                objeto_id=self.trimestre_abierto.codigo,
                usuario=self.coord,
            ).exists()
        )
        self.client.post(reverse("principal:catalogo_accion", args=["trimestres", self.trimestre_abierto.id]))
        self.assertTrue(
            RegistroAuditoria.objects.filter(
                accion="REAPERTURA_TRIMESTRE",
                entidad="Trimestre",
                objeto_id=self.trimestre_abierto.codigo,
                usuario=self.coord,
            ).exists()
        )

        # 4. Edición de rol y baja lógica de usuario por Administrador
        self.client.force_login(self.admin)
        self.client.post(
            reverse("principal:editar_usuario", args=[func_a2.id]),
            {
                "username": func_a2.username,
                "email": func_a2.email,
                "first_name": "Nombre",
                "last_name": "Editado",
                "is_active": "on",
                "grupo": str(self.g_sup.id),
                "delegacion": str(self.deleg_a.id),
                "cargo": str(self.cargo_gestor.id),
            },
        )
        self.assertTrue(
            RegistroAuditoria.objects.filter(
                accion="CAMBIO_ROL",
                entidad="Usuario",
                objeto_id=func_a2.username,
                usuario=self.admin,
            ).exists()
        )
        self.client.post(reverse("principal:desactivar_usuario", args=[func_a2.id]))
        self.assertTrue(
            RegistroAuditoria.objects.filter(
                accion="BAJA_LOGICA",
                entidad="Usuario",
                objeto_id=func_a2.username,
                usuario=self.admin,
            ).exists()
        )

        # 5. Vista de auditoría solo lectura exclusiva para Administrador
        url_aud = reverse("principal:auditoria_lista")
        for usr_no_admin in (self.func1, self.sup_a, self.coord):
            self.client.force_login(usr_no_admin)
            self.assertEqual(self.client.get(url_aud).status_code, 403)

        self.client.force_login(self.admin)
        resp_aud = self.client.get(url_aud, {"entidad": "Trimestre", "accion": "REAPERTURA_TRIMESTRE"})
        self.assertEqual(resp_aud.status_code, 200)
        self.assertContains(resp_aud, "REAPERTURA_TRIMESTRE")
        self.assertContains(resp_aud, self.trimestre_abierto.codigo)
        main_html = resp_aud.content.decode("utf-8").split("<main", 1)[1]
        self.assertNotIn('method="post"', main_html.lower())
        self.assertNotIn("Eliminar", main_html)
        self.assertNotIn("Editar", main_html)

    def test_meta_esperada_dinamica_y_semaforo_proporcional_incluyendo_sin_iniciar(self):
        # Lunes 2026-10-05 a Domingo 2026-10-11 -> 5 días hábiles
        self.assertEqual(contar_dias_habiles(date(2026, 10, 5), date(2026, 10, 11)), 5)
        # Sábado y domingo -> 0 días hábiles
        self.assertEqual(contar_dias_habiles(date(2026, 10, 10), date(2026, 10, 11)), 0)

        inicio = date(2026, 10, 1)
        fin = date(2026, 12, 31)
        # Antes del inicio: meta esperada 0.0% y semáforo neutro "Sin iniciar" (no Verde/Óptimo)
        prog_antes = calcular_avance_esperado_periodo(inicio, fin, hoy=date(2026, 9, 25))
        self.assertEqual(prog_antes["dias_transcurridos"], 0)
        self.assertEqual(prog_antes["meta_esperada_pct"], 0.0)

        sem_sin_iniciar = clasificar_semaforo(0.0, meta_esperada=0.0)
        self.assertEqual(sem_sin_iniciar["estado"], "Sin iniciar")
        self.assertEqual(sem_sin_iniciar["badge"], "bg-secondary")

        # Regla proporcional: >= esperada Verde, [60%, 100%) Ámbar, <60% Rojo
        self.assertEqual(clasificar_semaforo(50.0, meta_esperada=50.0)["estado"], "Óptimo")
        self.assertEqual(clasificar_semaforo(30.0, meta_esperada=50.0)["estado"], "En riesgo")
        self.assertEqual(clasificar_semaforo(29.9, meta_esperada=50.0)["estado"], "Crítico")

        # Conserva comportamiento por defecto cuando meta_esperada=None
        self.assertEqual(clasificar_semaforo(80.0, meta_minima=80)["estado"], "Óptimo")
        self.assertEqual(clasificar_semaforo(60.0, meta_minima=80)["estado"], "En riesgo")
        self.assertEqual(clasificar_semaforo(40.0, meta_minima=80)["estado"], "Crítico")

        # Panel, Equipo y Coordinación renderizan meta esperada al día
        self.client.force_login(self.func1)
        resp_panel = self.client.get(reverse("principal:panel"))
        self.assertEqual(resp_panel.status_code, 200)
        self.assertContains(resp_panel, "Esperado al día:")

        self.client.force_login(self.sup_a)
        resp_equipo = self.client.get(reverse("principal:equipo"))
        self.assertEqual(resp_equipo.status_code, 200)
        self.assertContains(resp_equipo, "Esperado:")

        self.client.force_login(self.coord)
        resp_coord = self.client.get(reverse("principal:coordinacion"))
        self.assertEqual(resp_coord.status_code, 200)
        self.assertContains(resp_coord, "Esperado / Dif.")

    def test_bloqueo_trimestre_cerrado_creacion_y_edicion_en_servidor(self):
        # Cerrar el trimestre activo para probar bloqueo de creación y edición en todos los flujos
        cat = CatalogoMeta.objects.create(codigo="M-CERR-01", nombre="Meta Cierre", cargo_sugerido=self.cargo_gestor, activa=True)
        asig = AsignacionMeta.objects.create(
            funcionario=self.func1,
            trimestre=self.trimestre_abierto,
            catalogo_meta=cat,
            cantidad_exigida=10,
            ponderacion=50,
        )
        ev = Evidencia.objects.create(
            codigo="EVI-CERR-01",
            funcionario=self.func1,
            estado="Pendiente",
            fecha_registro=self.hoy,
            item_medir="Atención",
            solicitud="Solicitud original",
            accion="Acción original",
            contacto_nombre="Vecino",
            contacto_telefono="+56912345678",
            trimestre=self.trimestre_abierto,
        )
        caso = CasoSocial.objects.create(
            rut="15.555.444-3",
            usuario_nombre="Persona Social",
            telefono="+56988887777",
            delegacion=self.deleg_a,
            funcionario=self.func1,
        )
        gestion = GestionSocial.objects.create(
            caso=caso,
            sub_atencion="Orientación Social",
            accion_realizada="Visita domiciliaria",
            fecha_ejecucion=self.hoy,
            detalle_accion="Detalle inicial",
            validacion="Pendiente",
        )

        # Cerrar trimestre
        self.trimestre_abierto.cerrado = True
        self.trimestre_abierto.save(update_fields=["cerrado"])

        with self.assertRaises(ValidationError):
            validar_trimestre_abierto(trimestre=self.trimestre_abierto, contexto="prueba")

        # 1. Funcionario no puede editar evidencia en trimestre cerrado
        self.client.force_login(self.func1)
        self.client.post(
            reverse("principal:evidencias"),
            {
                "accion": "editar_evidencia",
                "evidencia_id": str(ev.id),
                "solicitud": "Intento modificado",
                "accion_realizada": "Intento acción",
                "contacto_nombre": "Vecino",
                "contacto_telefono": "+56912345678",
            },
        )
        ev.refresh_from_db()
        self.assertEqual(ev.solicitud, "Solicitud original")

        # 2. Funcionario social no puede actualizar gestión en trimestre cerrado
        self.client.force_login(self.func1)
        self.client.post(
            reverse("principal:editar_caso_social"),
            {
                "caso_id": str(caso.id),
                "modo": "actualizar_gestion",
                "gestion_id": str(gestion.id),
                "sub_atencion": "Orientación Social",
                "accion_realizada": "Visita domiciliaria",
                "detalle_accion": "Intento editar en cerrado",
            },
        )
        gestion.refresh_from_db()
        self.assertEqual(gestion.detalle_accion, "Detalle inicial")

        # 3. Delegado no puede dictaminar evidencia ni gestión, ni registrar ausencia ni ajuste en trimestre cerrado
        self.client.force_login(self.sup_a)
        self.client.post(
            reverse("principal:verificacion"),
            {"tipo_registro": "evidencia", "registro_id": str(ev.id), "nuevo_estado": "Aprobada"},
        )
        ev.refresh_from_db()
        self.assertEqual(ev.estado, "Pendiente")

        self.client.post(
            reverse("principal:verificacion"),
            {"tipo_registro": "social", "registro_id": str(gestion.id), "nuevo_estado": "Aprobada"},
        )
        gestion.refresh_from_db()
        self.assertEqual(gestion.validacion, "Pendiente")

        self.client.post(
            reverse("principal:registrar_ausencia"),
            {
                "funcionario_id": str(self.func1.id),
                "trimestre_id": str(self.trimestre_abierto.id),
                "tipo_ausencia": "Vacaciones",
                "fecha_inicio": self.hoy.isoformat(),
                "fecha_termino": self.hoy.isoformat(),
                "dias_descontados": "1",
            },
        )
        self.assertEqual(Ausencia.objects.filter(trimestre=self.trimestre_abierto).count(), 0)

        self.client.post(
            reverse("principal:registrar_ajuste_desempeno"),
            {
                "funcionario_id": str(self.func1.id),
                "trimestre_id": str(self.trimestre_abierto.id),
                "tipo": "Penalización",
                "porcentaje_ajuste": "5",
                "motivo": "Intento en trimestre cerrado",
            },
        )
        self.assertEqual(AjusteDesempeno.objects.filter(trimestre=self.trimestre_abierto).count(), 0)

        # 4. Coordinador no puede crear, editar ni eliminar AsignacionMeta en trimestre cerrado
        cat2 = CatalogoMeta.objects.create(codigo="M-CERR-02", nombre="Meta 2", cargo_sugerido=self.cargo_gestor, activa=True)
        form_crear = AsignacionMetaForm(
            data={
                "funcionario": self.func1.id,
                "trimestre": self.trimestre_abierto.id,
                "catalogo_meta": cat2.id,
                "cantidad_exigida": 5,
                "ponderacion": 20,
                "tope_cumplimiento": 120,
            }
        )
        self.assertFalse(form_crear.is_valid())
        self.assertIn("trimestre", form_crear.errors)

        form_editar = AsignacionMetaForm(
            data={
                "funcionario": self.func1.id,
                "trimestre": self.trimestre_abierto.id,
                "catalogo_meta": cat.id,
                "cantidad_exigida": 99,
                "ponderacion": 50,
                "tope_cumplimiento": 120,
            },
            instance=asig,
        )
        self.assertFalse(form_editar.is_valid())

        self.client.force_login(self.coord)
        self.client.post(reverse("principal:catalogo_accion", args=["asignaciones-meta", asig.id]))
        self.assertTrue(AsignacionMeta.objects.filter(pk=asig.id).exists())

    def test_rezago_por_dias_habiles_y_alertas_operativas(self):
        # Trimestre con fechas controladas (lunes a viernes)
        t_ctrl = Trimestre.objects.create(
            codigo="2026-CTRL",
            nombre="Trimestre Control Rezago",
            fecha_inicio=date(2026, 3, 2),   # Lunes
            fecha_termino=date(2026, 5, 29), # Viernes
            dias_computables=65,
            cerrado=False,
        )
        cat = CatalogoMeta.objects.create(codigo="M-REZ-01", nombre="Meta Rezago", cargo_sugerido=self.cargo_gestor, activa=True)
        asig = AsignacionMeta.objects.create(
            funcionario=self.func1,
            trimestre=t_ctrl,
            catalogo_meta=cat,
            cantidad_exigida=10,
            ponderacion=100,
        )
        # Último ingreso válido el viernes 2026-03-13 (suficiente para estar sobre la meta esperada)
        for i in range(4):
            Evidencia.objects.create(
                codigo=f"EVI-REZ-{i}",
                funcionario=self.func1,
                estado="Aprobada",
                fecha_registro=date(2026, 3, 13),  # Viernes
                item_medir=cat.nombre,
                solicitud=f"Sol {i}",
                accion="Acción",
                contacto_nombre="Vecino",
                contacto_telefono="+56912345678",
                trimestre=t_ctrl,
                asignacion_meta=asig,
            )

        # Al martes 2026-03-17 pasaron solo 2 días hábiles (lun 16 y mar 17): NO debe marcar rezago por fin de semana
        res_martes = calcular_resumen_funcionario(
            self.func1, t_ctrl.fecha_inicio, t_ctrl.fecha_termino, hoy=date(2026, 3, 17)
        )
        self.assertEqual(res_martes["ultimo_ingreso_valido"], date(2026, 3, 13))
        self.assertEqual(res_martes["dias_sin_ingreso"], 2)
        self.assertFalse(res_martes["en_rezago"])

        # Al viernes 2026-03-20 pasaron 5 días hábiles (lun 16..vie 20): SÍ debe marcar rezago
        res_viernes = calcular_resumen_funcionario(
            self.func1, t_ctrl.fecha_inicio, t_ctrl.fecha_termino, hoy=date(2026, 3, 20)
        )
        self.assertEqual(res_viernes["dias_sin_ingreso"], 5)
        self.assertTrue(res_viernes["en_rezago"])

        # Crear compromiso vencido y evidencia pendiente para verificar alertas_operativas
        Compromiso.objects.create(
            codigo="COM-VENC-ALERT",
            titulo="Compromiso vencido alerta",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Territorial",
            solicitante="Vecino",
            fecha=date(2026, 3, 5),
            plazo="5 días",
            fecha_limite=date(2026, 3, 10),
        )
        Evidencia.objects.create(
            codigo="EVI-PEND-ALERT",
            funcionario=self.func1,
            estado="Pendiente",
            fecha_registro=date(2026, 3, 18),
            item_medir=cat.nombre,
            solicitud="Pendiente revisión",
            accion="Acción",
            trimestre=t_ctrl,
        )

        res_eq = calcular_resumen_equipo(
            User.objects.filter(pk=self.func1.id),
            t_ctrl.fecha_inicio,
            t_ctrl.fecha_termino,
            delegacion=self.deleg_a,
            hoy=date(2026, 3, 20),
        )
        alertas = res_eq["alertas_operativas"]
        self.assertEqual(alertas["total_compromisos_vencidos"], 1)
        self.assertEqual(alertas["total_evidencias_pendientes"], 1)
        self.assertEqual(alertas["total_rezagados"], 1)

    def test_exportar_informe_csv_filtros_combinables_y_encabezados(self):
        self.client.force_login(self.coord)
        resp = self.client.get(
            reverse("principal:exportar_informe_equipo"),
            {
                "delegacion_id": str(self.deleg_a.id),
                "funcionario_id": str(self.func1.id),
                "estado": "Crítico",
            },
        )
        self.assertEqual(resp.status_code, 200)
        # Verificar BOM UTF-8
        self.assertTrue(resp.content.startswith(b"\xef\xbb\xbf"))
        contenido = resp.content.decode("utf-8-sig")
        self.assertIn("Funcionario filtrado", contenido)
        self.assertIn("Estado semáforo filtrado;Crítico", contenido)
        self.assertIn("Meta esperada al día", contenido)
        self.assertIn("Días Hábiles sin Ingreso", contenido)
        self.assertIn("Promedio Diario", contenido)
        self.assertNotIn(self.func2.username, contenido)

    def test_organizaciones_comunales_permisos_admin_vs_delegado_y_causales_ausencia(self):
        tipo_func, _ = TipoOrganizacion.objects.get_or_create(
            nombre="Organización Comunitaria Funcional", defaults={"activo": True}
        )

        # 1. Administrador crea organización comunal (territorio=None)
        self.client.force_login(self.admin)
        resp_crear = self.client.post(
            reverse("principal:organizacion_crear"),
            {
                "nombre": "Agrupación Comunal Sin Sector",
                "tipo": str(tipo_func.id),
                "territorio": "",
                "direccion": "La Serena",
                "socios_activos": "25",
                "activa": "on",
            },
        )
        self.assertEqual(resp_crear.status_code, 302)
        org_comunal = JuntaVecinos.objects.get(nombre="Agrupación Comunal Sin Sector")
        self.assertIsNone(org_comunal.territorio)
        self.assertIn("Alcance comunal", str(org_comunal))

        # 2. Delegado PUEDE ver la organización comunal y vincular vecinos a ella
        self.client.force_login(self.sup_a)
        resp_lista = self.client.get(reverse("principal:organizaciones_lista"), {"territorio_id": "comunal"})
        self.assertEqual(resp_lista.status_code, 200)
        self.assertContains(resp_lista, "Agrupación Comunal Sin Sector")
        self.assertContains(resp_lista, "Alcance comunal")

        vecino = Vecino.objects.create(rut="18.111.222-3", nombre_completo="Vecino Comunal", telefono="+56912340000")
        vinc = vincular_vecino_a_organizacion(vecino, org_comunal.id)
        self.assertEqual(vinc.id, org_comunal.id)

        # 3. Delegado recibe 403 al intentar crear, editar o desactivar organización sin territorio
        resp_del_crear = self.client.post(
            reverse("principal:organizacion_crear"),
            {
                "nombre": "Intento Comunal Delegado",
                "tipo": str(tipo_func.id),
                "territorio": "",
                "socios_activos": "10",
                "activa": "on",
            },
        )
        self.assertEqual(resp_del_crear.status_code, 403)
        self.assertFalse(JuntaVecinos.objects.filter(nombre="Intento Comunal Delegado").exists())

        self.assertEqual(
            self.client.post(
                reverse("principal:organizacion_editar", args=[org_comunal.id]),
                {"nombre": "Hack", "tipo": str(tipo_func.id), "territorio": "", "socios_activos": "10", "activa": "on"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(reverse("principal:organizacion_toggle_estado", args=[org_comunal.id])).status_code,
            403,
        )

        # 4. Administrador SÍ puede desactivar la organización comunal
        self.client.force_login(self.admin)
        self.assertEqual(
            self.client.post(reverse("principal:organizacion_toggle_estado", args=[org_comunal.id])).status_code,
            302,
        )
        org_comunal.refresh_from_db()
        self.assertFalse(org_comunal.activa)

        # 5. Causales de Ausencia: default válido y validación en servidor
        aus_default = Ausencia.objects.create(
            funcionario=self.func1,
            trimestre=self.trimestre_abierto,
            fecha_inicio=self.hoy,
            fecha_termino=self.hoy,
            dias_descontados=1,
            registrado_por=self.sup_a,
        )
        self.assertEqual(aus_default.tipo_ausencia, "Día Libre")

        self.client.force_login(self.sup_a)
        self.client.post(
            reverse("principal:registrar_ausencia"),
            {
                "funcionario_id": str(self.func1.id),
                "trimestre_id": str(self.trimestre_abierto.id),
                "tipo_ausencia": "Causal Inventada",
                "fecha_inicio": self.hoy.isoformat(),
                "fecha_termino": self.hoy.isoformat(),
                "dias_descontados": "1",
            },
        )
        self.assertFalse(Ausencia.objects.filter(tipo_ausencia="Causal Inventada").exists())

        # 6. cargar_datos_demo precarga los 6 tipos exactos y organización comunal de forma idempotente
        call_command("cargar_datos_demo", stdout=StringIO())
        tipos_esperados = {
            "Junta de Vecinos",
            "Organización Comunitaria Funcional",
            "Club de Adulto Mayor",
            "Organización Deportiva",
            "Centro de Madres / Cultural / Agrupación Juvenil",
            "Comité de Vecinos / Allegados / Seguridad",
        }
        tipos_en_bd = set(TipoOrganizacion.objects.values_list("nombre", flat=True))
        self.assertTrue(tipos_esperados.issubset(tipos_en_bd))
        self.assertTrue(JuntaVecinos.objects.filter(territorio__isnull=True).exists())


class MejorasUXYAutomatizacionTests(BaseSGRTestCase):
    """Pruebas para las mejoras de usabilidad (UX) y automatización visual."""

    def test_prellenado_actividades_desde_compromiso_y_organizacion_asociada(self):
        tipo_jjvv = TipoOrganizacion.objects.create(nombre="Junta de Vecinos UX", activo=True)
        org = JuntaVecinos.objects.create(
            nombre="JJVV Vista Hermosa",
            tipo=tipo_jjvv,
            territorio=self.terr_a,
            activa=True,
        )
        vecino = Vecino.objects.create(
            rut="19.123.456-7",
            nombre_completo="Claudia Pardo",
            telefono="+56987654321",
            territorio=self.terr_a,
        )
        Dirigencia.objects.create(
            vecino=vecino,
            junta_vecinos=org,
            cargo_dirigencia="Presidente",
            fecha_inicio=self.hoy - timedelta(days=30),
            vigente=True,
        )
        comp_propio = Compromiso.objects.create(
            codigo="COM-UX-01",
            titulo="Reparación de luminaria pasaje Norte",
            territorio=self.deleg_a,
            sector=self.terr_a,
            vecino=vecino,
            responsable=self.func1,
            creado_por=self.sup_a,
            estado="Pendiente",
            area="Alumbrado público",
            solicitante=vecino.nombre_completo,
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )
        comp_ajeno = Compromiso.objects.create(
            codigo="COM-UX-02",
            titulo="Compromiso de otro funcionario",
            territorio=self.deleg_a,
            responsable=self.func2,
            creado_por=self.sup_a,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Otro Vecino",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )

        self.client.force_login(self.func1)

        # En /agenda/ aparece el acceso directo "Registrar evidencia" solo para su compromiso abierto
        resp_agenda = self.client.get(reverse("principal:agenda"))
        self.assertEqual(resp_agenda.status_code, 200)
        self.assertContains(resp_agenda, f"{reverse('principal:actividades')}?compromiso={comp_propio.id}")
        self.assertNotContains(resp_agenda, f"{reverse('principal:actividades')}?compromiso={comp_ajeno.id}")

        # En /actividades/?compromiso=<id> válido se preseleccionan compromiso y organización asociada
        resp_act = self.client.get(reverse("principal:actividades"), {"compromiso": comp_propio.id})
        self.assertEqual(resp_act.status_code, 200)
        self.assertEqual(resp_act.context["compromiso_preseleccionado"], comp_propio)
        self.assertEqual(resp_act.context["junta_preseleccionada_id"], org.id)
        html_act = resp_act.content.decode("utf-8")
        self.assertIn(comp_propio.codigo, html_act)
        self.assertIn(f'<option value="{org.id}" selected>', html_act)
        self.assertIn("Claudia Pardo", html_act)

        # Con ?compromiso=<id> ajeno no debe preseleccionarse nada
        resp_ajeno = self.client.get(reverse("principal:actividades"), {"compromiso": comp_ajeno.id})
        self.assertEqual(resp_ajeno.status_code, 200)
        self.assertIsNone(resp_ajeno.context["compromiso_preseleccionado"])

        # Al enviar evidencia vinculada al compromiso existente no duplica el compromiso
        total_comp_antes = Compromiso.objects.count()
        resp_post = self.client.post(
            reverse("principal:actividades"),
            {
                "fecha": self.hoy.isoformat(),
                "actividad": comp_propio.titulo,
                "accion": "Cambio de ampolleta ejecutado en terreno",
                "rut_vecino": vecino.rut,
                "contacto": vecino.nombre_completo,
                "telefono": vecino.telefono,
                "junta_vecinos_id": str(org.id),
                "compromiso_existente_id": str(comp_propio.id),
                "fotografia": _archivo_png("ev_comp.png"),
            },
        )
        self.assertEqual(resp_post.status_code, 302)
        self.assertEqual(Compromiso.objects.count(), total_comp_antes)
        ev = Evidencia.objects.get(compromiso_vinculado=comp_propio)
        self.assertEqual(ev.funcionario, self.func1)

    def test_aviso_compromisos_abiertos_al_registrar_ausencia(self):
        # 2 compromisos abiertos durante/pendientes en el rango y 1 ya completado (no debe contarse)
        Compromiso.objects.create(
            codigo="COM-AUS-01",
            titulo="Compromiso pendiente en rango",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino 1",
            fecha=self.hoy,
            plazo="2 días",
            fecha_limite=self.hoy + timedelta(days=1),
        )
        Compromiso.objects.create(
            codigo="COM-AUS-02",
            titulo="Compromiso vencido aún abierto",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="En proceso",
            area="Gestión territorial",
            solicitante="Vecino 2",
            fecha=self.hoy - timedelta(days=4),
            plazo="Vencido",
            fecha_limite=self.hoy - timedelta(days=1),
        )
        Compromiso.objects.create(
            codigo="COM-AUS-CERR",
            titulo="Compromiso cerrado",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Completado",
            area="Gestión territorial",
            solicitante="Vecino 3",
            fecha=self.hoy,
            plazo="Cerrado",
            fecha_limite=self.hoy,
        )

        self.client.force_login(self.sup_a)
        resp = self.client.post(
            reverse("principal:registrar_ausencia"),
            {
                "funcionario_id": str(self.func1.id),
                "trimestre_id": str(self.trimestre_abierto.id),
                "tipo_ausencia": "Licencia Médica",
                "fecha_inicio": self.hoy.isoformat(),
                "fecha_termino": (self.hoy + timedelta(days=2)).isoformat(),
                "dias_descontados": "3",
                "observacion": "Reposo médico",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        mensajes = [str(m) for m in resp.context["messages"]]
        aviso = next((m for m in mensajes if "2 compromisos abiertos" in m), None)
        self.assertIsNotNone(aviso)
        self.assertIn(reverse("principal:agenda"), aviso)
        self.assertIn(f"delegacion_id={self.deleg_a.id}", aviso)

    def test_panel_estado_neutro_sin_metas_individuales_y_accesos_directos(self):
        casos = [
            (self.coord, reverse("principal:coordinacion")),
            (self.admin, reverse("principal:administracion")),
            (self.sup_a, reverse("principal:equipo")),
            (self.func1, reverse("principal:actividades")),
        ]
        for usuario, url_esperada in casos:
            self.client.force_login(usuario)
            resp = self.client.get(reverse("principal:panel"))
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.context["sin_metas_individuales"])
            html = resp.content.decode("utf-8")
            self.assertIn("Sin metas individuales asignadas en este período", html)
            self.assertIn(url_esperada, html)
            self.assertNotIn(">Crítico<", html)
            self.assertEqual(html.count('class="panel-cards-grid"'), 2)

    def test_bloqueo_visual_trimestre_cerrado_badges_laterales_y_filtros(self):
        # Crear evidencia pendiente y compromiso vencido para probar badges laterales
        Evidencia.objects.create(
            codigo="EVI-UX-PEND",
            funcionario=self.func1,
            estado="Pendiente",
            fecha_registro=self.hoy,
            item_medir="Atención",
            solicitud="Solicitud pendiente",
            accion="Acción",
            contacto_nombre="Vecino",
            contacto_telefono="+56912345678",
            trimestre=self.trimestre_abierto,
        )
        Compromiso.objects.create(
            codigo="COM-UX-VENC",
            titulo="Compromiso vencido badge",
            territorio=self.deleg_a,
            responsable=self.func1,
            creado_por=self.func1,
            estado="Pendiente",
            area="Gestión territorial",
            solicitante="Vecino",
            fecha=self.hoy - timedelta(days=5),
            plazo="Vencido",
            fecha_limite=self.hoy - timedelta(days=2),
        )

        # Badges en barra lateral para Delegado
        self.client.force_login(self.sup_a)
        resp_eq = self.client.get(reverse("principal:equipo"))
        self.assertEqual(resp_eq.context["badge_verificacion_pendientes"], 1)
        self.assertEqual(resp_eq.context["badge_agenda_vencidos"], 1)
        self.assertContains(resp_eq, "Tubos del Período")
        self.assertContains(resp_eq, "Compromisos y cartas en seguimiento")

        # Filtros con botón Limpiar filtros en /equipo/, /agenda/ y /administracion/auditoria/
        resp_eq_f = self.client.get(reverse("principal:equipo"), {"estado": "Crítico"})
        self.assertContains(resp_eq_f, "Limpiar filtros")

        resp_ag_f = self.client.get(reverse("principal:agenda"), {"estado": "Pendiente"})
        self.assertContains(resp_ag_f, "Limpiar filtros")
        self.assertContains(resp_ag_f, 'onchange="this.form.submit()"')

        self.client.force_login(self.admin)
        resp_aud_f = self.client.get(reverse("principal:auditoria_lista"), {"entidad": "Evidencia"})
        self.assertContains(resp_aud_f, "Limpiar filtros")

        # Aviso previo de pendientes al cerrar trimestre en /administracion/ y /coordinacion/
        resp_adm = self.client.get(reverse("principal:administracion"), {"tab": "periodos"})
        self.assertContains(resp_adm, 'data-pendientes-total="1"')

        self.client.force_login(self.coord)
        resp_crd = self.client.get(reverse("principal:coordinacion"), {"tab": "periodos"})
        self.assertContains(resp_crd, 'data-pendientes-total="1"')

        # Cerrar trimestre -> banner "Trimestre cerrado — modo solo lectura" en las 5 vistas
        self.trimestre_abierto.cerrado = True
        self.trimestre_abierto.save(update_fields=["cerrado"])

        self.client.force_login(self.func1)
        for url_name in ("principal:actividades", "principal:agenda", "principal:area_social"):
            resp_cerr = self.client.get(reverse(url_name))
            self.assertEqual(resp_cerr.status_code, 200)
            self.assertContains(resp_cerr, "Trimestre cerrado — modo solo lectura")

        self.client.force_login(self.sup_a)
        for url_name in ("principal:verificacion", "principal:equipo"):
            resp_cerr = self.client.get(reverse(url_name))
            self.assertEqual(resp_cerr.status_code, 200)
            self.assertContains(resp_cerr, "Trimestre cerrado — modo solo lectura")


class AjustesFinalesGraficosYTareasAutogestionadasTests(BaseSGRTestCase):
    def test_graficos_etiquetas_completas_y_horizontales_sin_recorte(self):
        nombre_meta_largo = "Atenciones territoriales resueltas con respaldo JJVV"
        cat = CatalogoMeta.objects.create(
            codigo="M-GRAF-01",
            nombre=nombre_meta_largo,
            cargo_sugerido=self.cargo_gestor,
            activa=True,
        )
        AsignacionMeta.objects.create(
            funcionario=self.func1,
            trimestre=self.trimestre_abierto,
            catalogo_meta=cat,
            cantidad_exigida=10,
            ponderacion=100,
        )
        self.func1.first_name = "Alejandra Constanza"
        self.func1.last_name = "Villalobos Contreras"
        self.func1.save(update_fields=["first_name", "last_name"])

        res_func = calcular_resumen_funcionario(
            self.func1,
            self.trimestre_abierto.fecha_inicio,
            self.trimestre_abierto.fecha_termino,
            hoy=self.hoy,
        )
        self.assertEqual(res_func["charts"]["metas"]["labels"], [nombre_meta_largo])

        self.client.force_login(self.func1)
        resp_panel = self.client.get(reverse("principal:panel"))
        self.assertEqual(resp_panel.status_code, 200)
        self.assertContains(resp_panel, nombre_meta_largo)
        self.assertContains(resp_panel, "maxRotation: 0")
        self.assertContains(resp_panel, "minRotation: 0")
        self.assertContains(resp_panel, "autoSkip: false")
        self.assertContains(resp_panel, "dividirEtiquetaHorizontal")

        self.client.force_login(self.sup_a)
        resp_equipo = self.client.get(reverse("principal:equipo"))
        self.assertEqual(resp_equipo.status_code, 200)
        self.assertContains(resp_equipo, "Alejandra Constanza Villalobos Contreras")
        self.assertContains(resp_equipo, "maxRotation: 0")
        self.assertContains(resp_equipo, "minRotation: 0")
        self.assertContains(resp_equipo, "autoSkip: false")
        self.assertContains(resp_equipo, "dividirEtiquetaHorizontal")

    def test_funcionario_crea_tarea_propia_bloquea_terceros_y_trimestre_cerrado(self):
        self.client.force_login(self.func1)
        resp_panel = self.client.get(reverse("principal:panel"))
        self.assertEqual(resp_panel.status_code, 200)
        self.assertContains(resp_panel, "+ Nueva tarea propia")
        self.assertContains(resp_panel, 'id="modalTareaPropia"')

        # 1. Crear tarea propia válida
        fecha_lim = (self.hoy + timedelta(days=4)).isoformat()
        resp_crear = self.client.post(
            reverse("principal:crear_tarea_propia"),
            {
                "titulo": "Seguimiento interno vecinal",
                "descripcion": "Recordatorio operativo propio",
                "prioridad": "Media",
                "fecha_limite": fecha_lim,
                "territorio_id": str(self.terr_a.id),
                "next": "panel",
            },
        )
        self.assertEqual(resp_crear.status_code, 302)
        tarea = Compromiso.objects.get(titulo="Seguimiento interno vecinal")
        self.assertEqual(tarea.responsable, self.func1)
        self.assertEqual(tarea.creado_por, self.func1)
        self.assertTrue(tarea.es_autogestionada)
        self.assertTrue(tarea.codigo.startswith("AUTO-"))

        # Etiqueta sobria visible en /panel/ y /agenda/
        resp_panel_despues = self.client.get(reverse("principal:panel"))
        self.assertContains(resp_panel_despues, "Autogestionada · Sin puntaje")
        resp_agenda = self.client.get(reverse("principal:agenda"))
        self.assertContains(resp_agenda, "Autogestionada · Sin puntaje")

        # 2. Bloqueo en servidor si intenta asignar a otro usuario
        total_antes = Compromiso.objects.count()
        resp_tercero_1 = self.client.post(
            reverse("principal:crear_tarea_propia"),
            {
                "funcionario_id": str(self.func2.id),
                "titulo": "Intento asignar a colega",
                "fecha_limite": fecha_lim,
            },
        )
        self.assertEqual(resp_tercero_1.status_code, 403)
        resp_tercero_2 = self.client.post(
            reverse("principal:crear_tarea_propia"),
            {
                "responsable_id": str(self.func2.id),
                "titulo": "Intento responsable colega",
                "fecha_limite": fecha_lim,
            },
        )
        self.assertEqual(resp_tercero_2.status_code, 403)
        self.assertEqual(Compromiso.objects.count(), total_antes)

        # 3. Bloqueo visual y de servidor cuando el trimestre está cerrado
        self.trimestre_abierto.cerrado = True
        self.trimestre_abierto.save(update_fields=["cerrado"])

        resp_panel_cerrado = self.client.get(reverse("principal:panel"))
        self.assertContains(resp_panel_cerrado, "Trimestre cerrado — modo solo lectura")

        resp_post_cerrado = self.client.post(
            reverse("principal:crear_tarea_propia"),
            {
                "titulo": "Intento en trimestre cerrado",
                "fecha_limite": fecha_lim,
            },
        )
        self.assertEqual(resp_post_cerrado.status_code, 302)
        self.assertFalse(Compromiso.objects.filter(titulo="Intento en trimestre cerrado").exists())

    def test_tarea_autogestionada_suma_cero_puntos_y_no_altera_cumplimiento_ni_semaforo(self):
        cat = CatalogoMeta.objects.create(
            codigo="M-AUTO-01",
            nombre="Atenciones territoriales válidas",
            cargo_sugerido=self.cargo_gestor,
            activa=True,
        )
        asig = AsignacionMeta.objects.create(
            funcionario=self.func1,
            trimestre=self.trimestre_abierto,
            catalogo_meta=cat,
            cantidad_exigida=10,
            ponderacion=100,
        )
        # Evidencia regular válida aprobada (10% de cumplimiento)
        Evidencia.objects.create(
            codigo="EVI-BASE-AUTO",
            funcionario=self.func1,
            estado="Aprobada",
            fecha_registro=self.hoy,
            item_medir=cat.nombre,
            solicitud="Atención regular",
            accion="Resolución territorial",
            contacto_nombre="Vecino Base",
            contacto_telefono="+56911112222",
            trimestre=self.trimestre_abierto,
            asignacion_meta=asig,
        )
        res_antes = calcular_resumen_funcionario(
            self.func1,
            self.trimestre_abierto.fecha_inicio,
            self.trimestre_abierto.fecha_termino,
            hoy=self.hoy,
        )
        self.assertEqual(res_antes["ev_puntaje_valido"], 1)
        self.assertEqual(res_antes["porcentaje_avance"], 10.0)

        # Funcionario crea tarea propia
        self.client.force_login(self.func1)
        self.client.post(
            reverse("principal:crear_tarea_propia"),
            {
                "titulo": "Tarea personal sin puntaje",
                "descripcion": "Gestión de organización interna",
                "fecha_limite": (self.hoy + timedelta(days=3)).isoformat(),
            },
        )
        tarea_auto = Compromiso.objects.get(titulo="Tarea personal sin puntaje")

        # Incluso si se completa la tarea y se aprueba una evidencia vinculada con contacto completo, suma 0 puntos
        tarea_auto.estado = "Completado"
        tarea_auto.save(update_fields=["estado"])
        ev_auto = Evidencia.objects.create(
            codigo="EVI-AUTO-01",
            funcionario=self.func1,
            estado="Aprobada",
            fecha_registro=self.hoy,
            item_medir=cat.nombre,
            solicitud="Respaldo de tarea autogestionada",
            accion="Cierre interno",
            contacto_nombre="Vecino Respaldo",
            contacto_telefono="+56933334444",
            trimestre=self.trimestre_abierto,
            asignacion_meta=asig,
            compromiso_vinculado=tarea_auto,
        )
        self.assertEqual(ev_auto.puntaje_valido, 0)

        res_despues = calcular_resumen_funcionario(
            self.func1,
            self.trimestre_abierto.fecha_inicio,
            self.trimestre_abierto.fecha_termino,
            hoy=self.hoy,
        )
        self.assertEqual(res_despues["ev_puntaje_valido"], res_antes["ev_puntaje_valido"])
        self.assertEqual(res_despues["puntaje_metas"], res_antes["puntaje_metas"])
        self.assertEqual(res_despues["porcentaje_avance"], res_antes["porcentaje_avance"])
        self.assertEqual(res_despues["meta_esperada_pct"], res_antes["meta_esperada_pct"])
        self.assertEqual(res_despues["semaforo"], res_antes["semaforo"])

        # También sin metas asignadas (fallback de metricas.py): una evidencia autogestionada no altera el %
        self.client.force_login(self.func2)
        self.client.post(
            reverse("principal:crear_tarea_propia"),
            {
                "titulo": "Tarea propia sin metas",
                "fecha_limite": (self.hoy + timedelta(days=2)).isoformat(),
            },
        )
        tarea_f2 = Compromiso.objects.get(titulo="Tarea propia sin metas")
        ev_f2 = Evidencia.objects.create(
            codigo="EVI-AUTO-F2",
            funcionario=self.func2,
            estado="Aprobada",
            fecha_registro=self.hoy,
            item_medir="Autogestión",
            solicitud="Actividad propia",
            accion="Cierre",
            contacto_nombre="Vecino F2",
            contacto_telefono="+56944445555",
            trimestre=self.trimestre_abierto,
            compromiso_vinculado=tarea_f2,
        )
        self.assertEqual(ev_f2.puntaje_valido, 0)
        res_f2 = calcular_resumen_funcionario(
            self.func2,
            self.trimestre_abierto.fecha_inicio,
            self.trimestre_abierto.fecha_termino,
            hoy=self.hoy,
        )
        self.assertEqual(res_f2["ev_puntaje_valido"], 0)
        self.assertEqual(res_f2["porcentaje_avance"], 0.0)
