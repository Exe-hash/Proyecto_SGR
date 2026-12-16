import io
import shutil
import tempfile
from datetime import date, timedelta

from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.signals import request_finished
from django.db import close_old_connections
from django.test import override_settings
from django.utils import timezone
from PIL import Image
from rest_framework import status
from rest_framework.test import APITestCase

from principal.models import (
    AsignacionMeta,
    Cargo,
    CasoSocial,
    CatalogoMeta,
    Compromiso,
    Delegacion,
    Dirigencia,
    Evidencia,
    GestionSocial,
    Hito,
    JuntaVecinos,
    PerfilUsuario,
    SubtipoAtencion,
    Territorio,
    TipoAtencion,
    TipoOrganizacion,
    Trimestre,
    Vecino,
)
from principal.reglas import fecha_minima_semana_abierta


class ApiRestfulSGRTests(APITestCase):
    def setUp(self):
        self.grupo_admin, _ = Group.objects.get_or_create(name="Administrador")
        self.grupo_func, _ = Group.objects.get_or_create(name="Funcionario")

        self.delegacion = Delegacion.objects.create(nombre="Delegación Antena", activa=True)
        self.territorio = Territorio.objects.create(
            delegacion=self.delegacion,
            nombre="Sector La Florida",
            activo=True,
        )
        self.cargo = Cargo.objects.create(nombre="Gestor Territorial")

        self.admin = User.objects.create_user(
            username="11.111.111-1",
            email="admin@laserena.cl",
            password="Inacap2026!",
            first_name="Carlos",
            last_name="Mendoza",
        )
        self.admin.groups.add(self.grupo_admin)
        PerfilUsuario.objects.create(
            usuario=self.admin,
            delegacion=self.delegacion,
            cargo=self.cargo,
            debe_cambiar_clave=False,
        )

        self.usuario = User.objects.create_user(
            username="33.333.333-3",
            email="funcionario@laserena.cl",
            password="Inacap2026!",
            first_name="Sebastián",
            last_name="Araya",
        )
        self.usuario.groups.add(self.grupo_func)
        PerfilUsuario.objects.create(
            usuario=self.usuario,
            delegacion=self.delegacion,
            cargo=self.cargo,
            debe_cambiar_clave=True,
        )

        self.vecino = Vecino.objects.create(
            rut="15.234.567-8",
            nombre_completo="Ana María Soto",
            telefono="+56 9 8765 4321",
            correo="ana.soto@ejemplo.cl",
            direccion="Av. Balmaceda 1234",
            territorio=self.territorio,
            activo=True,
        )

        self.compromiso = Compromiso.objects.create(
            codigo="COM-TEST-01",
            titulo="Reparación de luminaria",
            descripcion="Cambio de foco LED en esquina principal.",
            territorio=self.delegacion,
            sector=self.territorio,
            vecino=self.vecino,
            responsable=self.usuario,
            creado_por=self.admin,
            estado="Pendiente",
            prioridad="Alta",
            area="Gestión Territorial",
            solicitante="JJVV Sector Antena",
            fecha=date(2026, 12, 2),
            plazo="15 DÍAS",
            fecha_limite=date(2026, 12, 17),
        )

    def _obtener_tokens(self, username, password):
        resp = self.client.post(
            "/api/token/",
            {"username": username, "password": password},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        return resp.data["access"], resp.data["refresh"]

    def _autenticar(self, username, password):
        access, _ = self._obtener_tokens(username, password)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    def test_acceso_sin_token_retorna_401_json(self):
        resp = self.client.get("/api/v1/vecinos/")
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertTrue(resp.data["error"])
        self.assertEqual(resp.data["codigo_http"], 401)

    def test_jwt_obtener_y_renovar_token(self):
        access, refresh = self._obtener_tokens("11.111.111-1", "Inacap2026!")
        self.assertTrue(access)
        resp = self.client.post("/api/token/refresh/", {"refresh": refresh}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn("access", resp.data)

    def test_proteccion_datos_sensibles_vecinos_por_rol(self):
        # Administrador visualiza todos los campos sensibles
        self._autenticar("11.111.111-1", "Inacap2026!")
        resp_admin = self.client.get(f"/api/v1/vecinos/{self.vecino.id}/")
        self.assertEqual(resp_admin.status_code, status.HTTP_200_OK)
        for campo in ("rut", "telefono", "correo", "direccion"):
            self.assertIn(campo, resp_admin.data)

        # Usuario normal NO visualiza campos sensibles
        self._autenticar("33.333.333-3", "Inacap2026!")
        resp_user = self.client.get(f"/api/v1/vecinos/{self.vecino.id}/")
        self.assertEqual(resp_user.status_code, status.HTTP_200_OK)
        self.assertIn("nombre_completo", resp_user.data)
        for campo in ("rut", "telefono", "correo", "direccion"):
            self.assertNotIn(campo, resp_user.data)

    def test_permisos_crud_mantenedor_delegaciones_y_conflicto_409(self):
        # Usuario no puede crear delegaciones (403)
        self._autenticar("33.333.333-3", "Inacap2026!")
        resp_forbidden = self.client.post(
            "/api/v1/delegaciones/",
            {"nombre": "Delegación Norte", "activa": True},
            format="json",
        )
        self.assertEqual(resp_forbidden.status_code, status.HTTP_403_FORBIDDEN)

        # Administrador puede crear, actualizar y eliminar delegación libre
        self._autenticar("11.111.111-1", "Inacap2026!")
        resp_post = self.client.post(
            "/api/v1/delegaciones/",
            {"nombre": "Delegación Rural", "activa": True},
            format="json",
        )
        self.assertEqual(resp_post.status_code, status.HTTP_201_CREATED)
        nueva_id = resp_post.data["id"]

        resp_put = self.client.put(
            f"/api/v1/delegaciones/{nueva_id}/",
            {"nombre": "Delegación Rural Actualizada", "activa": True},
            format="json",
        )
        self.assertEqual(resp_put.status_code, status.HTTP_200_OK)

        resp_del = self.client.delete(f"/api/v1/delegaciones/{nueva_id}/")
        self.assertEqual(resp_del.status_code, status.HTTP_200_OK)

        # Eliminar delegación con registros asociados retorna 409 Conflict
        resp_409 = self.client.delete(f"/api/v1/delegaciones/{self.delegacion.id}/")
        self.assertEqual(resp_409.status_code, status.HTTP_409_CONFLICT)

    def test_transaccion_compromiso_roles_datos_y_validaciones(self):
        # Usuario ve datos operacionales sin campos sensibles y puede crear/editar, pero no borrar
        self._autenticar("33.333.333-3", "Inacap2026!")
        resp_get = self.client.get(f"/api/v1/compromisos/{self.compromiso.id}/")
        self.assertEqual(resp_get.status_code, status.HTTP_200_OK)
        for campo_sensible in ("vecino_rut", "vecino_telefono", "vecino_correo", "responsable_email"):
            self.assertNotIn(campo_sensible, resp_get.data)

        resp_invalido = self.client.post(
            "/api/v1/compromisos/",
            {
                "titulo": "Fecha incoherente",
                "territorio": self.delegacion.id,
                "vecino": self.vecino.id,
                "responsable": self.usuario.id,
                "area": "Territorial",
                "solicitante": "Vecino",
                "fecha": "2026-12-20",
                "plazo": "5 DÍAS",
                "fecha_limite": "2026-12-10",
            },
            format="json",
        )
        self.assertEqual(resp_invalido.status_code, status.HTTP_400_BAD_REQUEST)

        resp_delete_user = self.client.delete(f"/api/v1/compromisos/{self.compromiso.id}/")
        self.assertEqual(resp_delete_user.status_code, status.HTTP_403_FORBIDDEN)

        # Administrador sí ve datos sensibles y puede eliminar
        self._autenticar("11.111.111-1", "Inacap2026!")
        resp_admin = self.client.get(f"/api/v1/compromisos/{self.compromiso.id}/")
        self.assertEqual(resp_admin.data["vecino_rut"], "15.234.567-8")
        self.assertEqual(resp_admin.data["responsable_email"], "funcionario@laserena.cl")

        resp_delete_admin = self.client.delete(f"/api/v1/compromisos/{self.compromiso.id}/")
        self.assertEqual(resp_delete_admin.status_code, status.HTTP_200_OK)

    def test_middleware_no_redirige_rutas_api_con_clave_temporal(self):
        # self.usuario tiene debe_cambiar_clave=True, pero /api/ debe devolver 200 JSON (no 302)
        self._autenticar("33.333.333-3", "Inacap2026!")
        resp = self.client.get("/api/v1/delegaciones/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

    def test_documentacion_swagger_y_esquema_activos(self):
        self.assertEqual(self.client.get("/api/schema/").status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get("/api/swagger/").status_code, status.HTTP_200_OK)


class ApiMovilAndroidTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.hoy = timezone.localdate()

        cls.grupo_func, _ = Group.objects.get_or_create(name="Funcionario")
        cls.grupo_deleg, _ = Group.objects.get_or_create(name="Delegado")
        cls.grupo_coord, _ = Group.objects.get_or_create(name="Coordinador")
        cls.grupo_admin, _ = Group.objects.get_or_create(name="Administrador")

        cls.delegacion = Delegacion.objects.create(nombre="Delegación Antena Móvil", activa=True)
        cls.territorio = Territorio.objects.create(
            delegacion=cls.delegacion,
            nombre="Sector Antena",
            activo=True,
        )
        cls.cargo = Cargo.objects.create(nombre="Gestor Territorial Móvil")

        cls.func_a = User.objects.create_user(
            username="func_movil_a",
            email="func.a@laserena.cl",
            password="DemoSGR2026!",
            first_name="Matías",
            last_name="Rojas",
        )
        cls.func_a.groups.add(cls.grupo_func)
        PerfilUsuario.objects.create(
            usuario=cls.func_a,
            delegacion=cls.delegacion,
            cargo=cls.cargo,
            debe_cambiar_clave=False,
        )

        cls.func_b = User.objects.create_user(
            username="func_movil_b",
            email="func.b@laserena.cl",
            password="DemoSGR2026!",
            first_name="Valentina",
            last_name="Pizarro",
        )
        cls.func_b.groups.add(cls.grupo_func)
        PerfilUsuario.objects.create(
            usuario=cls.func_b,
            delegacion=cls.delegacion,
            cargo=cls.cargo,
            debe_cambiar_clave=False,
        )

        cls.delegado = User.objects.create_user(
            username="delegado_movil",
            email="delegado.movil@laserena.cl",
            password="DemoSGR2026!",
        )
        cls.delegado.groups.add(cls.grupo_deleg)
        PerfilUsuario.objects.create(usuario=cls.delegado, delegacion=cls.delegacion, cargo=cls.cargo)

        cls.coordinador = User.objects.create_user(
            username="coord_movil",
            email="coord.movil@laserena.cl",
            password="DemoSGR2026!",
        )
        cls.coordinador.groups.add(cls.grupo_coord)
        PerfilUsuario.objects.create(usuario=cls.coordinador, delegacion=cls.delegacion, cargo=cls.cargo)

        cls.admin = User.objects.create_user(
            username="admin_movil",
            email="admin.movil@laserena.cl",
            password="DemoSGR2026!",
        )
        cls.admin.groups.add(cls.grupo_admin)
        PerfilUsuario.objects.create(usuario=cls.admin, delegacion=cls.delegacion, cargo=cls.cargo)

        cls.trimestre_abierto = Trimestre.objects.create(
            codigo="2026-MOV-Q4",
            nombre="Trimestre Móvil Abierto",
            fecha_inicio=cls.hoy - timedelta(days=30),
            fecha_termino=cls.hoy + timedelta(days=30),
            dias_computables=60,
            cerrado=False,
        )
        cls.catalogo_meta = CatalogoMeta.objects.create(
            codigo="META-MOV-01",
            nombre="Atención a organizaciones comunitarias",
            cargo_sugerido=cls.cargo,
            activa=True,
        )
        cls.asig_a = AsignacionMeta.objects.create(
            funcionario=cls.func_a,
            trimestre=cls.trimestre_abierto,
            catalogo_meta=cls.catalogo_meta,
            cantidad_exigida=20,
            ponderacion=50,
        )
        cls.asig_b = AsignacionMeta.objects.create(
            funcionario=cls.func_b,
            trimestre=cls.trimestre_abierto,
            catalogo_meta=cls.catalogo_meta,
            cantidad_exigida=15,
            ponderacion=50,
        )

        cls.tipo_atencion = TipoAtencion.objects.create(
            nombre="Terreno Móvil",
            area="Territorial",
            activo=True,
        )
        cls.subtipo_normal = SubtipoAtencion.objects.create(
            tipo_atencion=cls.tipo_atencion,
            nombre="Visita domiciliaria",
            es_coordinacion=False,
            activo=True,
        )
        cls.subtipo_coord = SubtipoAtencion.objects.create(
            tipo_atencion=cls.tipo_atencion,
            nombre="Coordinación telefónica previa",
            es_coordinacion=True,
            activo=True,
        )
        cls.subtipo_inactivo = SubtipoAtencion.objects.create(
            tipo_atencion=cls.tipo_atencion,
            nombre="Subtipo inactivo",
            es_coordinacion=False,
            activo=False,
        )

        cls.hito_activo = Hito.objects.create(
            nombre="Operativo Plaza Antena",
            territorio=cls.territorio,
            responsable=cls.func_a,
            fecha_comprometida=cls.hoy + timedelta(days=10),
            estado="En ejecución",
        )
        cls.hito_suspendido = Hito.objects.create(
            nombre="Operativo Suspendido",
            territorio=cls.territorio,
            responsable=cls.func_a,
            fecha_comprometida=cls.hoy + timedelta(days=15),
            estado="Suspendido",
        )

        cls.tipo_org = TipoOrganizacion.objects.create(nombre="Junta de Vecinos Móvil", activo=True)
        cls.organizacion_activa = JuntaVecinos.objects.create(
            nombre="JJVV Villa Antena",
            tipo=cls.tipo_org,
            territorio=cls.territorio,
            activa=True,
        )
        cls.organizacion_inactiva = JuntaVecinos.objects.create(
            nombre="JJVV Inactiva",
            tipo=cls.tipo_org,
            territorio=cls.territorio,
            activa=False,
        )

    def setUp(self):
        self.temp_media = tempfile.mkdtemp(prefix="sgr_api_media_")
        self._media_override = override_settings(MEDIA_ROOT=self.temp_media)
        self._media_override.enable()
        self.addCleanup(self._limpiar_media)

    def _limpiar_media(self):
        self._media_override.disable()
        shutil.rmtree(self.temp_media, ignore_errors=True)

    def _autenticar(self, identificador, password="DemoSGR2026!"):
        resp = self.client.post(
            "/api/token/",
            {"username": identificador, "password": password},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.data['access']}")
        return resp.data

    def _crear_imagen(self, nombre="evidencia.png", formato="PNG", content_type="image/png", extra_bytes=0):
        buffer = io.BytesIO()
        img = Image.new("RGB", (64, 64), color=(173, 0, 7))
        img.save(buffer, format=formato)
        contenido = buffer.getvalue()
        if extra_bytes > 0:
            contenido += b"\x00" * extra_bytes
        return SimpleUploadedFile(nombre, contenido, content_type=content_type)

    def test_jwt_login_con_correo_institucional(self):
        tokens = self._autenticar("func.a@laserena.cl", "DemoSGR2026!")
        self.assertIn("access", tokens)
        self.assertIn("refresh", tokens)

    def test_mis_opciones_retorna_contexto_y_catalogos_activos(self):
        self._autenticar("func.a@laserena.cl")
        resp = self.client.get("/api/v1/mis-opciones/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.data
        self.assertEqual(data["funcionario"]["email"], "func.a@laserena.cl")
        self.assertEqual(data["funcionario"]["delegacion_id"], self.delegacion.id)
        self.assertEqual(data["trimestre_actual"]["codigo"], "2026-MOV-Q4")
        self.assertEqual(data["actividades_hoy"], 0)
        self.assertEqual(data["limite_diario"], 7)
        self.assertEqual(data["disponibles_hoy"], 7)

        asig_ids = [item["id"] for item in data["asignaciones_meta"]]
        self.assertIn(self.asig_a.id, asig_ids)
        self.assertNotIn(self.asig_b.id, asig_ids)

        subtipo_ids = [item["id"] for item in data["subtipos_atencion"]]
        self.assertIn(self.subtipo_normal.id, subtipo_ids)
        self.assertIn(self.subtipo_coord.id, subtipo_ids)
        self.assertNotIn(self.subtipo_inactivo.id, subtipo_ids)

        hito_ids = [item["id"] for item in data["hitos"]]
        self.assertIn(self.hito_activo.id, hito_ids)
        self.assertNotIn(self.hito_suspendido.id, hito_ids)

        org_ids = [item["id"] for item in data["organizaciones"]]
        self.assertIn(self.organizacion_activa.id, org_ids)
        self.assertNotIn(self.organizacion_inactiva.id, org_ids)

        self.assertIn("compromisos_abiertos", data)

    def test_mis_opciones_incluye_todas_las_tareas_pendientes_con_es_autogestionada(self):
        # Tarea asignada por Delegado en el Tubo (en_tubo=True, es_autogestionada=False)
        comp_tubo_delegado = Compromiso.objects.create(
            codigo="TAR-TUBO-01",
            titulo="Tarea Delegado en Tubo",
            territorio=self.delegacion,
            sector=self.territorio,
            responsable=self.func_a,
            creado_por=self.delegado,
            estado="Pendiente",
            en_tubo=True,
            area="Tubo de trabajo",
            solicitante="Delegado",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )
        # Tarea asignada por Delegado fuera del Tubo (en_tubo=False, es_autogestionada=False)
        comp_directa_delegado = Compromiso.objects.create(
            codigo="TAR-DIR-02",
            titulo="Asignación directa Delegado",
            territorio=self.delegacion,
            sector=self.territorio,
            responsable=self.func_a,
            creado_por=self.delegado,
            estado="En proceso",
            en_tubo=False,
            area="Asignación directa",
            solicitante="Delegado",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=3),
        )
        # Tarea autoasignada por el propio funcionario (en_tubo=False, es_autogestionada=True)
        comp_autogestionada = Compromiso.objects.create(
            codigo="AUTO-DIR-03",
            titulo="Tarea autoasignada propia",
            territorio=self.delegacion,
            sector=self.territorio,
            responsable=self.func_a,
            creado_por=self.func_a,
            estado="Pendiente",
            en_tubo=False,
            area="Tarea autogestionada",
            solicitante="Matías Rojas",
            fecha=self.hoy,
            plazo="3 días",
            fecha_limite=self.hoy + timedelta(days=2),
        )
        # Compromiso cerrado y compromiso de otro funcionario NO deben aparecer
        comp_cerrado = Compromiso.objects.create(
            codigo="TAR-CERR-04",
            titulo="Tarea completada",
            territorio=self.delegacion,
            responsable=self.func_a,
            creado_por=self.delegado,
            estado="Completado",
            en_tubo=True,
            area="Tubo de trabajo",
            solicitante="Delegado",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )
        comp_otro = Compromiso.objects.create(
            codigo="TAR-OTRO-05",
            titulo="Tarea de Funcionario B",
            territorio=self.delegacion,
            responsable=self.func_b,
            creado_por=self.delegado,
            estado="Pendiente",
            en_tubo=False,
            area="Asignación directa",
            solicitante="Delegado",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )

        self._autenticar("func.a@laserena.cl")
        resp = self.client.get("/api/v1/mis-opciones/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        por_id = {item["id"]: item for item in resp.data["compromisos_abiertos"]}
        self.assertIn(comp_tubo_delegado.id, por_id)
        self.assertIn(comp_directa_delegado.id, por_id)
        self.assertIn(comp_autogestionada.id, por_id)
        self.assertNotIn(comp_cerrado.id, por_id)
        self.assertNotIn(comp_otro.id, por_id)

        self.assertTrue(por_id[comp_tubo_delegado.id]["en_tubo"])
        self.assertFalse(por_id[comp_tubo_delegado.id]["es_autogestionada"])

        self.assertFalse(por_id[comp_directa_delegado.id]["en_tubo"])
        self.assertFalse(por_id[comp_directa_delegado.id]["es_autogestionada"])

        self.assertFalse(por_id[comp_autogestionada.id]["en_tubo"])
        self.assertTrue(por_id[comp_autogestionada.id]["es_autogestionada"])

    def test_endpoints_moviles_exclusivos_para_rol_funcionario(self):
        # Sin token -> 401
        self.client.credentials()
        self.assertEqual(self.client.get("/api/v1/mis-opciones/").status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self.client.get("/api/v1/evidencias/").status_code, status.HTTP_401_UNAUTHORIZED)

        # Roles distintos a Funcionario -> 403 JSON
        for identificador in ("delegado.movil@laserena.cl", "coord.movil@laserena.cl", "admin.movil@laserena.cl"):
            self._autenticar(identificador)
            r_opc = self.client.get("/api/v1/mis-opciones/")
            self.assertEqual(r_opc.status_code, status.HTTP_403_FORBIDDEN)
            self.assertTrue(r_opc.data["error"])

            r_list = self.client.get("/api/v1/evidencias/")
            self.assertEqual(r_list.status_code, status.HTTP_403_FORBIDDEN)

            r_post = self.client.post(
                "/api/v1/evidencias/",
                {
                    "solicitud": "Intento no autorizado",
                    "accion": "No debe permitirse",
                    "fotografia": self._crear_imagen(),
                },
                format="multipart",
            )
            self.assertEqual(r_post.status_code, status.HTTP_403_FORBIDDEN)

    def test_subir_evidencia_multipart_listar_y_descargar_archivo_protegido(self):
        self._autenticar("func.a@laserena.cl")
        resp = self.client.post(
            "/api/v1/evidencias/",
            {
                "fecha_registro": self.hoy.isoformat(),
                "solicitud": "Revisión de luminaria en pasaje norte",
                "accion": "Se tomó fotografía en terreno y se coordinó cuadrilla",
                "rut_vecino": "16.543.210-9",
                "contacto_nombre": "Rosa Morales",
                "contacto_telefono": "+56 9 8123 4567",
                "asignacion_meta": self.asig_a.id,
                "subtipo_atencion": self.subtipo_normal.id,
                "hito": self.hito_activo.id,
                "sector": self.territorio.id,
                "junta_vecinos": self.organizacion_activa.id,
                "fotografia": self._crear_imagen("terreno.jpg", formato="JPEG", content_type="image/jpeg"),
            },
            format="multipart",
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED)
        ev_data = resp.data
        self.assertTrue(ev_data["codigo"].startswith("EVI-"))
        self.assertEqual(ev_data["estado"], "Pendiente")
        self.assertEqual(ev_data["trimestre_codigo"], "2026-MOV-Q4")
        self.assertEqual(ev_data["motivos_sin_puntaje"], [])
        self.assertTrue(ev_data["archivo_url"].endswith(f"/api/v1/evidencias/{ev_data['id']}/archivo/"))

        # Verifica creación de vecino y vinculación a organización
        vecino = Vecino.objects.get(rut="16.543.210-9")
        self.assertTrue(
            Dirigencia.objects.filter(
                vecino=vecino,
                junta_vecinos=self.organizacion_activa,
                vigente=True,
            ).exists()
        )

        # Listado incluye la evidencia y actualiza contador en mis-opciones
        resp_list = self.client.get("/api/v1/evidencias/")
        self.assertEqual(resp_list.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp_list.data), 1)
        self.assertEqual(resp_list.data[0]["codigo"], ev_data["codigo"])

        resp_opc = self.client.get("/api/v1/mis-opciones/")
        self.assertEqual(resp_opc.data["actividades_hoy"], 1)
        self.assertEqual(resp_opc.data["disponibles_hoy"], 6)

        # Descarga protegida de la imagen con JWT válido del propietario
        resp_file = self.client.get(f"/api/v1/evidencias/{ev_data['id']}/archivo/")
        self.assertEqual(resp_file.status_code, status.HTTP_200_OK)
        self.assertIn("image/jpeg", resp_file["Content-Type"])
        contenido = b"".join(resp_file.streaming_content)
        request_finished.disconnect(close_old_connections)
        try:
            resp_file.close()
        finally:
            request_finished.connect(close_old_connections)
        self.assertGreater(len(contenido), 0)

    def test_bloqueo_403_entre_funcionarios_distintos(self):
        self._autenticar("func.a@laserena.cl")
        resp_crea = self.client.post(
            "/api/v1/evidencias/",
            {
                "solicitud": "Evidencia privada de Funcionario A",
                "accion": "Registro en terreno A",
                "contacto_nombre": "Pedro Gómez",
                "contacto_telefono": "+56 9 7777 8888",
                "fotografia": self._crear_imagen(),
            },
            format="multipart",
        )
        self.assertEqual(resp_crea.status_code, status.HTTP_201_CREATED)
        ev_id = resp_crea.data["id"]

        # Funcionario B no ve la evidencia en listado y recibe 403 en detalle y archivo
        self._autenticar("func.b@laserena.cl")
        resp_list_b = self.client.get("/api/v1/evidencias/")
        self.assertEqual(resp_list_b.status_code, status.HTTP_200_OK)
        self.assertEqual(len(resp_list_b.data), 0)

        resp_det_b = self.client.get(f"/api/v1/evidencias/{ev_id}/")
        self.assertEqual(resp_det_b.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(resp_det_b.data["error"])
        self.assertEqual(resp_det_b.data["codigo_http"], 403)

        resp_arch_b = self.client.get(f"/api/v1/evidencias/{ev_id}/archivo/")
        self.assertEqual(resp_arch_b.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(resp_arch_b.data["error"])

        # Funcionario B tampoco puede asignar una meta de Funcionario A
        resp_meta_ajena = self.client.post(
            "/api/v1/evidencias/",
            {
                "solicitud": "Intento con meta ajena",
                "accion": "Acción B",
                "asignacion_meta": self.asig_a.id,
                "fotografia": self._crear_imagen(),
            },
            format="multipart",
        )
        self.assertEqual(resp_meta_ajena.status_code, status.HTTP_400_BAD_REQUEST)

    def test_validaciones_fotografia_obligatoria_formato_y_tamano(self):
        self._autenticar("func.a@laserena.cl")

        # Sin fotografía -> 400
        resp_sin_foto = self.client.post(
            "/api/v1/evidencias/",
            {"solicitud": "Sin foto", "accion": "No debería guardar"},
            format="multipart",
        )
        self.assertEqual(resp_sin_foto.status_code, status.HTTP_400_BAD_REQUEST)

        # Formato GIF no permitido -> 400
        resp_gif = self.client.post(
            "/api/v1/evidencias/",
            {
                "solicitud": "Foto GIF",
                "accion": "Formato inválido",
                "fotografia": self._crear_imagen("anim.gif", formato="GIF", content_type="image/gif"),
            },
            format="multipart",
        )
        self.assertEqual(resp_gif.status_code, status.HTTP_400_BAD_REQUEST)

        # Archivo mayor a 5 MB -> 400
        resp_grande = self.client.post(
            "/api/v1/evidencias/",
            {
                "solicitud": "Foto pesada",
                "accion": "Excede 5 MB",
                "fotografia": self._crear_imagen(
                    "pesada.jpg",
                    formato="JPEG",
                    content_type="image/jpeg",
                    extra_bytes=(5 * 1024 * 1024) + 1024,
                ),
            },
            format="multipart",
        )
        self.assertEqual(resp_grande.status_code, status.HTTP_400_BAD_REQUEST)

    def test_reglas_operativas_en_api_limite_diario_y_cierre_semanal(self):
        self._autenticar("func.a@laserena.cl")

        # Regla 4: semana cerrada -> 400
        fecha_cerrada = fecha_minima_semana_abierta(self.hoy) - timedelta(days=1)
        resp_cerrada = self.client.post(
            "/api/v1/evidencias/",
            {
                "fecha_registro": fecha_cerrada.isoformat(),
                "solicitud": "Actividad atrasada",
                "accion": "Semana cerrada",
                "fotografia": self._crear_imagen(),
            },
            format="multipart",
        )
        self.assertEqual(resp_cerrada.status_code, status.HTTP_400_BAD_REQUEST)

        # Regla 3: tope diario de 7 actividades (6 evidencias + 1 gestión social = 7 -> 8ª bloqueada)
        for i in range(6):
            Evidencia.objects.create(
                codigo=f"EVI-LIM-{i}",
                funcionario=self.func_a,
                estado="Pendiente",
                fecha_registro=self.hoy,
                item_medir="Atención territorial",
                solicitud=f"Solicitud {i}",
                accion=f"Acción {i}",
                fotografia=self._crear_imagen(f"lim_{i}.png"),
            )
        caso = CasoSocial.objects.create(
            codigo="SOC-LIM-01",
            rut="12.121.212-3",
            usuario_nombre="Ciudadano Caso",
            telefono="+56 9 1111 2222",
            funcionario=self.func_a,
            delegacion=self.delegacion,
        )
        GestionSocial.objects.create(
            caso=caso,
            sub_atencion="Orientación Social",
            accion_realizada="Orientación social",
            detalle_accion="Atención en terreno registrada el mismo día.",
            fecha_ejecucion=self.hoy,
        )

        resp_octava = self.client.post(
            "/api/v1/evidencias/",
            {
                "fecha_registro": self.hoy.isoformat(),
                "solicitud": "Octava actividad del día",
                "accion": "Debe rechazarse por límite diario",
                "fotografia": self._crear_imagen(),
            },
            format="multipart",
        )
        self.assertEqual(resp_octava.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(resp_octava.data["error"])

    def test_reglas_puntaje_cero_y_derivacion_al_tubo(self):
        self._autenticar("func.a@laserena.cl")

        # Tarea autoasignada + coordinación preparatoria + sin contacto -> 0 puntos y 3 motivos
        tarea_auto = Compromiso.objects.create(
            codigo="AUTO-API-001",
            titulo="Tarea autoasignada desde app",
            territorio=self.delegacion,
            sector=self.territorio,
            responsable=self.func_a,
            creado_por=self.func_a,
            estado="Pendiente",
            area="Tarea autogestionada",
            solicitante=self.func_a.get_full_name() or self.func_a.username,
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )
        resp_cero = self.client.post(
            "/api/v1/evidencias/",
            {
                "solicitud": "Respaldo de tarea autoasignada",
                "accion": "Llamado preparatorio",
                "compromiso_vinculado": tarea_auto.id,
                "subtipo_atencion": self.subtipo_coord.id,
                "fotografia": self._crear_imagen(),
            },
            format="multipart",
        )
        self.assertEqual(resp_cero.status_code, status.HTTP_201_CREATED)
        self.assertEqual(resp_cero.data["puntaje_valido"], 0)
        self.assertTrue(resp_cero.data["es_autogestionada"])
        self.assertEqual(len(resp_cero.data["motivos_sin_puntaje"]), 3)
        self.assertIn("Autogestionada · Sin puntaje", resp_cero.data["motivos_sin_puntaje"])

        ev_cero = Evidencia.objects.get(pk=resp_cero.data["id"])
        ev_cero.estado = "Aprobada"
        ev_cero.save(update_fields=["estado"])
        self.assertEqual(ev_cero.puntaje_valido, 0)

        # Tarea asignada por Delegado SÍ suma puntaje al aprobarse (con datos de contacto válidos)
        tarea_delegado = Compromiso.objects.create(
            codigo="TAR-API-001",
            titulo="Tarea asignada por Delegado",
            territorio=self.delegacion,
            sector=self.territorio,
            responsable=self.func_a,
            creado_por=self.delegado,
            estado="Pendiente",
            area="Asignación directa",
            solicitante="Delegado",
            fecha=self.hoy,
            plazo="5 días",
            fecha_limite=self.hoy + timedelta(days=5),
        )
        resp_delegado = self.client.post(
            "/api/v1/evidencias/",
            {
                "solicitud": "Resolución tarea de Delegado",
                "accion": "Atención ejecutada en terreno",
                "contacto_nombre": "María Lagos",
                "contacto_telefono": "+56 9 7777 8888",
                "compromiso_vinculado": tarea_delegado.id,
                "fotografia": self._crear_imagen("delegado.png"),
            },
            format="multipart",
        )
        self.assertEqual(resp_delegado.status_code, status.HTTP_201_CREATED)
        self.assertFalse(resp_delegado.data["es_autogestionada"])
        self.assertEqual(resp_delegado.data["motivos_sin_puntaje"], [])
        ev_del = Evidencia.objects.get(pk=resp_delegado.data["id"])
        ev_del.estado = "Aprobada"
        ev_del.save(update_fields=["estado"])
        self.assertEqual(ev_del.puntaje_valido, 1)

        # Derivación opcional al Tubo de Seguimiento
        fecha_lim = self.hoy + timedelta(days=7)
        resp_tubo = self.client.post(
            "/api/v1/evidencias/",
            {
                "fecha_registro": self.hoy.isoformat(),
                "solicitud": "Reparación de vereda deteriorada",
                "accion": "Levantamiento fotográfico y derivación al Tubo",
                "contacto_nombre": "Luis Contreras",
                "contacto_telefono": "+56 9 6543 2109",
                "sector": self.territorio.id,
                "crear_compromiso": "true",
                "fecha_limite_compromiso": fecha_lim.isoformat(),
                "prioridad_compromiso": "Alta",
                "fotografia": self._crear_imagen("vereda.png"),
            },
            format="multipart",
        )
        self.assertEqual(resp_tubo.status_code, status.HTTP_201_CREATED)
        self.assertIsNotNone(resp_tubo.data["compromiso_vinculado_id"])
        self.assertTrue(resp_tubo.data["compromiso_vinculado_codigo"].startswith("COM-"))

        comp = Compromiso.objects.get(pk=resp_tubo.data["compromiso_vinculado_id"])
        self.assertEqual(comp.responsable_id, self.func_a.id)
        self.assertEqual(comp.territorio_id, self.delegacion.id)
        self.assertEqual(comp.fecha_limite, fecha_lim)
        self.assertEqual(comp.prioridad, "Alta")
        self.assertTrue(comp.en_tubo)

        # Fecha límite anterior a fecha de registro -> 400
        resp_fecha_mala = self.client.post(
            "/api/v1/evidencias/",
            {
                "fecha_registro": self.hoy.isoformat(),
                "solicitud": "Compromiso con fecha mala",
                "accion": "Debe fallar",
                "crear_compromiso": "true",
                "fecha_limite_compromiso": (self.hoy - timedelta(days=2)).isoformat(),
                "fotografia": self._crear_imagen(),
            },
            format="multipart",
        )
        self.assertEqual(resp_fecha_mala.status_code, status.HTTP_400_BAD_REQUEST)

    def test_bloqueo_trimestre_cerrado_en_api(self):
        Trimestre.objects.filter(pk=self.trimestre_abierto.pk).update(cerrado=True)

        self._autenticar("func.a@laserena.cl")
        resp = self.client.post(
            "/api/v1/evidencias/",
            {
                "fecha_registro": self.hoy.isoformat(),
                "solicitud": "Actividad en trimestre cerrado",
                "accion": "Debe ser bloqueada",
                "fotografia": self._crear_imagen(),
            },
            format="multipart",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_mis_opciones_y_evidencias_filtran_metas_por_usuario_trimestre_activo_y_area(self):
        cargo_social = Cargo.objects.create(
            nombre="Asistente Social API",
            es_area_social=True,
            meta_minima_porcentaje=80,
            activo=True,
        )
        func_social = User.objects.create_user(
            username="func_movil_social",
            email="func.social@laserena.cl",
            password="DemoSGR2026!",
            first_name="Camila",
            last_name="Araya",
        )
        func_social.groups.add(self.grupo_func)
        PerfilUsuario.objects.create(
            usuario=func_social,
            delegacion=self.delegacion,
            cargo=cargo_social,
            debe_cambiar_clave=False,
        )

        trim_otro = Trimestre.objects.create(
            codigo="2026-MOV-Q3",
            nombre="Trimestre Q3 Abierto",
            fecha_inicio=date(2026, 7, 1),
            fecha_termino=date(2026, 9, 30),
            dias_computables=60,
            tope_maximo_porcentaje=120,
            cerrado=False,
        )
        cat_social = CatalogoMeta.objects.create(
            codigo="META-SOC-API",
            nombre="Casos sociales atendidos",
            cargo_sugerido=cargo_social,
            activa=True,
        )
        cat_transversal = CatalogoMeta.objects.create(
            codigo="META-TRV-API",
            nombre="Meta transversal API",
            cargo_sugerido=None,
            activa=True,
        )
        # Asignación en otro trimestre (NO debe hacer fallback si el activo está vacío)
        asig_otro_trim = AsignacionMeta.objects.create(
            funcionario=func_social,
            trimestre=trim_otro,
            catalogo_meta=cat_social,
            cantidad_exigida=10,
            ponderacion=100,
        )
        # Asignación inconsistente de meta territorial en trimestre activo (NO debe aparecer)
        asig_incomp = AsignacionMeta.objects.create(
            funcionario=func_social,
            trimestre=self.trimestre_abierto,
            catalogo_meta=self.catalogo_meta,
            cantidad_exigida=10,
            ponderacion=40,
        )

        self._autenticar("func.social@laserena.cl")
        resp_vacio = self.client.get("/api/v1/mis-opciones/")
        self.assertEqual(resp_vacio.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_vacio.data["asignaciones_meta"], [])

        # POST con meta de otro trimestre o área incompatible -> 400
        for asig_invalida in (asig_otro_trim, asig_incomp, self.asig_a):
            resp_err = self.client.post(
                "/api/v1/evidencias/",
                {
                    "fecha_registro": self.hoy.isoformat(),
                    "solicitud": "Prueba meta inválida",
                    "accion": "Debe fallar",
                    "asignacion_meta": asig_invalida.id,
                    "fotografia": self._crear_imagen(),
                },
                format="multipart",
            )
            self.assertEqual(resp_err.status_code, status.HTTP_400_BAD_REQUEST)

        # Con meta transversal asignada en trimestre activo -> sí aparece y sí acepta POST
        asig_trv = AsignacionMeta.objects.create(
            funcionario=func_social,
            trimestre=self.trimestre_abierto,
            catalogo_meta=cat_transversal,
            cantidad_exigida=5,
            ponderacion=60,
        )
        resp_ok = self.client.get("/api/v1/mis-opciones/")
        self.assertEqual([a["id"] for a in resp_ok.data["asignaciones_meta"]], [asig_trv.id])