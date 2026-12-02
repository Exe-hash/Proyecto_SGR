from datetime import date

from django.contrib.auth.models import Group, User
from rest_framework import status
from rest_framework.test import APITestCase

from principal.models import Cargo, Compromiso, Delegacion, PerfilUsuario, Territorio, Vecino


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