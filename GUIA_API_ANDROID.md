# Guía de Integración API Móvil SGR — Android Studio (Kotlin)

Contrato técnico para conectar la aplicación móvil nativa (**exclusiva para el rol `Funcionario`**) al backend Django REST del **Sistema de Gestión de Requerimientos (SGR)**.

---

## 1. URL Base y Documentación Interactiva

| Entorno | URL Base |
| :--- | :--- |
| **Producción / EC2 AWS** | `http://54.145.81.243:8000` |
| **Emulador Android (backend local)** | `http://10.0.2.2:8000` |
| **Swagger UI (pruebas en navegador)** | `http://54.145.81.243:8000/api/swagger/` |
| **Esquema OpenAPI (YAML/JSON)** | `http://54.145.81.243:8000/api/schema/` |

### Configuración obligatoria en `AndroidManifest.xml` (HTTP sin TLS)
Mientras el servidor EC2 opere por HTTP (`http://54.145.81.243:8000`), Android 9+ bloquea tráfico sin HTTPS por defecto. Agrega el permiso de red y `android:usesCleartextTraffic="true"`:

```xml
<uses-permission android:name="android.permission.INTERNET" />

<application
    android:usesCleartextTraffic="true"
    ... >
```

> **Nota de despliegue (Docker / EC2):** Verifica en el `docker-compose.yml` del servidor que la carpeta `/app/media` esté montada en un volumen persistente para que las fotografías subidas desde Android no se pierdan al reiniciar el contenedor.

---

## 2. Autenticación JWT (`Bearer Token`)

- **Access token:** válido por **30 minutos**.
- **Refresh token:** válido por **24 horas** (con rotación automática).
- En el campo `username` se acepta **correo institucional**, **RUT** (con o sin puntos, ej. `12.345.678-9` o `12345678-9`) o nombre de usuario.
- **Nota UI en Android:** el campo de login (`username`) debe aceptar **texto normal** (`android:inputType="text"` en XML o `KeyboardType.Text` en Jetpack Compose), **sin** restringirlo a formato email ni exigir `@`, para permitir el acceso indistintamente con correo institucional o RUT.
- Los endpoints `/api/` están excluidos de redirecciones HTML por contraseña temporal.

### Obtener tokens — `POST /api/token/`
**Request (`application/json`):**
```json
{
  "username": "gestor.demo@laserena.cl",
  "password": "DemoSGR2026!"
}
```
**Response `200 OK`:**
```json
{
  "refresh": "eyJhbGciOiJIUzI1NiIs...",
  "access": "eyJhbGciOiJIUzI1NiIs..."
}
```

### Renovar token — `POST /api/token/refresh/`
**Request (`application/json`):**
```json
{
  "refresh": "eyJhbGciOiJIUzI1NiIs..."
}
```

### Header requerido en todos los endpoints `/api/v1/`
```http
Authorization: Bearer <access_token>
```

---

## 3. Endpoints Móviles (Rol `Funcionario`)

Todos los endpoints de esta sección requieren un usuario perteneciente al grupo **`Funcionario`** (cualquier otro rol recibe `403 Forbidden`).

### 3.1. Catálogos y estado diario — `GET /api/v1/mis-opciones/`
Devuelve el perfil del funcionario, el trimestre abierto actual, el cupo diario (`7` actividades combinando evidencias y gestiones sociales), la fecha mínima permitida por cierre semanal, los catálogos activos para poblar los `Spinner` de Android y **`compromisos_abiertos`** con **todas** las tareas/compromisos pendientes del funcionario (tanto `en_tubo: true` del Tubo de Seguimiento como `en_tubo: false` de asignación directa). Cada elemento incluye el booleano `es_autogestionada` (`true` si fue autoasignada por el propio funcionario, `false` si fue asignada por un **Delegado**) para que la app muestre el aviso de que las tareas autoasignadas no contabilizan puntaje.

**Response `200 OK`:**
```json
{
  "funcionario": {
    "id": 4,
    "username": "gestor_demo",
    "nombre_completo": "Matías Rojas",
    "email": "gestor.demo@laserena.cl",
    "rol": "Funcionario",
    "delegacion_id": 1,
    "delegacion_nombre": "Delegación Antena - La Florida",
    "cargo_id": 1,
    "cargo_nombre": "Gestor Territorial",
    "es_area_social": false
  },
  "trimestre_actual": {
    "id": 1,
    "codigo": "2026-Q4",
    "nombre": "Trimestre Oct - Dic 2026",
    "fecha_inicio": "2026-10-01",
    "fecha_termino": "2026-12-31",
    "cerrado": false
  },
  "fecha_actual": "2026-12-07",
  "fecha_minima_semana": "2026-11-30",
  "actividades_hoy": 2,
  "limite_diario": 7,
  "disponibles_hoy": 5,
  "asignaciones_meta": [
    {
      "id": 10,
      "catalogo_meta_id": 1,
      "codigo": "M-TER-01",
      "nombre": "Atención a organizaciones comunitarias",
      "trimestre_id": 1,
      "trimestre_codigo": "2026-Q4",
      "cantidad_exigida": 30,
      "ponderacion": 40,
      "es_porcentual": false
    }
  ],
  "subtipos_atencion": [
    {
      "id": 1,
      "nombre": "Visita en terreno",
      "tipo_atencion_id": 1,
      "tipo_atencion_nombre": "Gestión Territorial",
      "area": "Territorial",
      "es_coordinacion": false,
      "etiqueta": "Gestión Territorial - Visita en terreno"
    }
  ],
  "hitos": [
    {
      "id": 2,
      "nombre": "Operativo Plaza Antena",
      "estado": "En ejecución",
      "fecha_comprometida": "2026-12-20",
      "territorio_id": 1,
      "territorio_nombre": "Antena (Delegación Antena - La Florida)"
    }
  ],
  "organizaciones": [
    {
      "id": 3,
      "nombre": "JJVV Villa Antena",
      "tipo_nombre": "Junta de Vecinos",
      "territorio_id": 1,
      "territorio_nombre": "Antena"
    }
  ],
  "territorios": [
    {
      "id": 1,
      "nombre": "Antena",
      "delegacion_id": 1,
      "delegacion_nombre": "Delegación Antena - La Florida"
    }
  ],
  "compromisos_abiertos": [
    {
      "id": 15,
      "codigo": "TAR-12A4B",
      "titulo": "Catastro de luminarias sector norte",
      "estado": "Pendiente",
      "prioridad": "Alta",
      "area": "Asignación directa",
      "fecha": "2026-12-05",
      "fecha_limite": "2026-12-12",
      "en_tubo": false,
      "es_autogestionada": false,
      "delegacion_id": 1,
      "delegacion_nombre": "Delegación Antena - La Florida",
      "sector_id": 1,
      "sector_nombre": "Antena"
    },
    {
      "id": 16,
      "codigo": "AUTO-9F8C1",
      "titulo": "Seguimiento interno de contacto vecinal",
      "estado": "Pendiente",
      "prioridad": "Media",
      "area": "Tarea autogestionada",
      "fecha": "2026-12-06",
      "fecha_limite": "2026-12-10",
      "en_tubo": false,
      "es_autogestionada": true,
      "delegacion_id": 1,
      "delegacion_nombre": "Delegación Antena - La Florida",
      "sector_id": 1,
      "sector_nombre": "Antena"
    }
  ]
}
```

---

### 3.2. Listar mis evidencias — `GET /api/v1/evidencias/`
Retorna únicamente las evidencias del usuario autenticado (ordenadas por fecha descendente).

**Filtros opcionales por query string:**
- `?estado=Pendiente` (`Pendiente`, `Aprobada`, `Rechazada`, `Solicitud de más antecedentes`)
- `?trimestre=1`
- `?q=luminaria`

**Response `200 OK`:**
```json
[
  {
    "id": 42,
    "codigo": "EVI-8A3F1",
    "fecha_registro": "2026-12-07",
    "item_medir": "Atención a organizaciones comunitarias",
    "solicitud": "Revisión de luminaria en pasaje norte",
    "accion": "Se levantó registro fotográfico y se notificó a cuadrilla eléctrica",
    "estado": "Pendiente",
    "observacion_revision": "",
    "revisor_nombre": null,
    "fecha_revision": null,
    "puntaje_valido": 0,
    "motivos_sin_puntaje": [],
    "es_autogestionada": false,
    "contacto_nombre": "Rosa Morales",
    "contacto_telefono": "+56 9 8123 4567",
    "subtipo_atencion_id": 1,
    "subtipo_atencion_nombre": "Gestión Territorial - Visita en terreno",
    "asignacion_meta_id": 10,
    "asignacion_meta_nombre": "Atención a organizaciones comunitarias",
    "hito_id": 2,
    "hito_nombre": "Operativo Plaza Antena",
    "trimestre_id": 1,
    "trimestre_codigo": "2026-Q4",
    "compromiso_vinculado_id": null,
    "compromiso_vinculado_codigo": null,
    "archivo_url": "http://54.145.81.243:8000/api/v1/evidencias/42/archivo/"
  }
]
```

> También está disponible `GET /api/v1/evidencias/{id}/` para consultar una evidencia específica (retorna `403` si pertenece a otro funcionario).

---

### 3.3. Subir evidencia con fotografía — `POST /api/v1/evidencias/`
**Content-Type:** `multipart/form-data`

El servidor asigna automáticamente `funcionario = request.user`, `estado = "Pendiente"`, el trimestre correspondiente y un código único `EVI-XXXXX`.

| Campo | Tipo | Obligatorio | Descripción |
| :--- | :--- | :---: | :--- |
| `fotografia` | File (JPG/JPEG/PNG, máx. 5 MB) | **Sí** | Fotografía tomada o elegida desde el dispositivo. |
| `solicitud` | String | **Sí** | Actividad, solicitud o problema atendido. |
| `accion` | String | **Sí** | Acción realizada por el funcionario. |
| `fecha_registro` | String (`YYYY-MM-DD`) | No | Si se omite, el servidor usa la fecha actual. |
| `rut_vecino` | String | No | Crea o actualiza automáticamente el `Vecino` en BD. |
| `contacto_nombre` | String | No | Nombre del solicitante (requerido junto a teléfono para puntuar). |
| `contacto_telefono` | String | No | Teléfono del solicitante (requerido junto a nombre para puntuar). |
| `asignacion_meta` | Int (ID) | No | ID de `asignaciones_meta` (debe pertenecer al funcionario). |
| `subtipo_atencion` | Int (ID) | No | ID de `subtipos_atencion`. |
| `hito` | Int (ID) | No | ID de `hitos`. |
| `sector` | Int (ID) | No | ID de `territorios`. |
| `junta_vecinos` | Int (ID) | No | ID de `organizaciones` (vincula al vecino como socio vigente). |
| `compromiso_vinculado` | Int (ID) | No | ID de un ítem de `compromisos_abiertos` del funcionario (incluye tareas `en_tubo=true` y `en_tubo=false`). Si tiene `es_autogestionada=true`, otorga 0 puntos; si fue asignada por un **Delegado** (`es_autogestionada=false`), contabiliza puntaje normalmente al aprobarse. |
| `crear_compromiso` | Boolean (`true`/`false`) | No | Si es `true`, crea un `Compromiso` derivado explícitamente en el Tubo de Seguimiento (`en_tubo=true`). |
| `delegacion_compromiso` | Int (ID) | No | Delegación del compromiso (por defecto la del funcionario). |
| `fecha_limite_compromiso` | String (`YYYY-MM-DD`) | No | Plazo del compromiso (`>= fecha_registro`). |
| `area_compromiso` | String | No | Por defecto `"Gestión territorial"`. |
| `prioridad_compromiso` | String | No | `Baja`, `Media`, `Alta` o `Urgente` (por defecto `"Media"`). |

> **Regla de puntaje vigente:** Las tareas asignadas por un **Delegado** (`es_autogestionada: false`) **sí suman puntaje** al ser aprobadas (siempre que incluyan nombre y teléfono del ciudadano y no sean coordinación preparatoria). Las tareas **autoasignadas** por el propio funcionario **no suman puntaje** (0 pts), vienen marcadas con `es_autogestionada: true` (tanto en `compromisos_abiertos` de `GET /api/v1/mis-opciones/` como en la respuesta de la evidencia) e informan `"Autogestionada · Sin puntaje"` dentro de `motivos_sin_puntaje`.

**Ejemplo rápido con `curl`:**
```bash
curl -X POST "http://54.145.81.243:8000/api/v1/evidencias/" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -F "solicitud=Revisión de luminaria en pasaje norte" \
  -F "accion=Registro fotográfico en terreno y derivación" \
  -F "contacto_nombre=Rosa Morales" \
  -F "contacto_telefono=+56 9 8123 4567" \
  -F "asignacion_meta=10" \
  -F "subtipo_atencion=1" \
  -F "fotografia=@/ruta/foto.jpg;type=image/jpeg"
```

**Ejemplo de interfaz Retrofit (Kotlin):**
```kotlin
interface SgrApiService {
    @POST("api/token/")
    suspend fun login(@Body body: LoginRequest): TokenResponse

    @GET("api/v1/mis-opciones/")
    suspend fun getMisOpciones(): MisOpcionesResponse

    @GET("api/v1/evidencias/")
    suspend fun getMisEvidencias(
        @Query("estado") estado: String? = null
    ): List<EvidenciaDto>

    @Multipart
    @POST("api/v1/evidencias/")
    suspend fun crearEvidencia(
        @Part("solicitud") solicitud: RequestBody,
        @Part("accion") accion: RequestBody,
        @Part("fecha_registro") fechaRegistro: RequestBody?,
        @Part("contacto_nombre") contactoNombre: RequestBody?,
        @Part("contacto_telefono") contactoTelefono: RequestBody?,
        @Part("asignacion_meta") asignacionMeta: RequestBody?,
        @Part("subtipo_atencion") subtipoAtencion: RequestBody?,
        @Part("compromiso_vinculado") compromisoVinculado: RequestBody?,
        @Part("crear_compromiso") crearCompromiso: RequestBody?,
        @Part fotografia: MultipartBody.Part
    ): EvidenciaDto
}
```

---

### 3.4. Descarga protegida de imagen — `GET /api/v1/evidencias/{id}/archivo/`
Entrega los bytes de la fotografía (`image/jpeg` o `image/png`) validando el header `Authorization: Bearer <access_token>` y que `evidencia.funcionario == request.user`.

- Si la evidencia pertenece a otro funcionario → **`403 Forbidden`** (JSON).
- Al renderizar `archivo_url` con **Coil** o **Glide**, agrega el header `Authorization: Bearer <access_token>` mediante el `OkHttpClient` compartido con Retrofit.

---

## 4. Formato Uniforme de Errores JSON

Todos los errores (`400`, `401`, `403`, `404`, `405`, `429`) devuelven la misma estructura JSON:

```json
{
  "error": true,
  "codigo_http": 400,
  "mensaje": "Datos de entrada inválidos. Revise los campos enviados.",
  "detalle": {
    "non_field_errors": [
      "Límite diario alcanzado: no se pueden registrar más de 7 actividades para el día 07/12/2026."
    ]
  }
}
```

### Reglas operativas validadas en servidor
1. **Tope diario:** máximo **7 actividades por día** (evidencias + gestiones sociales).
2. **Cierre semanal:** la semana anterior permanece abierta todo el lunes y se bloquea desde el martes.
3. **Trimestre cerrado:** no se permite registrar evidencias en trimestres cerrados.
4. **Puntaje 0:** las tareas **autoasignadas** por el propio funcionario (`es_autogestionada: true`), las coordinaciones preparatorias o la falta de nombre/teléfono del ciudadano otorgan **0 puntos** y se informan en `motivos_sin_puntaje`. Las tareas asignadas por un **Delegado** (`es_autogestionada: false`) **sí contabilizan puntaje** al ser aprobadas.
5. **Fotografía obligatoria:** solo `.jpg`, `.jpeg` o `.png`, tamaño máximo **5 MB**.
