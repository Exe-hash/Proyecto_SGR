from rest_framework.permissions import SAFE_METHODS, BasePermission


def es_administrador(user) -> bool:
    """Retorna True si el usuario es superusuario o pertenece al grupo Administrador."""
    if not user or not user.is_authenticated:
        return False
    return user.is_superuser or user.groups.filter(name="Administrador").exists()


def es_funcionario(user) -> bool:
    """Retorna True si el usuario autenticado pertenece al grupo Funcionario."""
    if not user or not user.is_authenticated:
        return False
    return user.groups.filter(name="Funcionario").exists()


class EsFuncionario(BasePermission):
    """Restringe los endpoints móviles exclusivamente al rol Funcionario."""

    message = "Este endpoint móvil es exclusivo para usuarios con rol Funcionario."

    def has_permission(self, request, view):
        return es_funcionario(request.user)


class EsAdminOLECTURA(BasePermission):
    """Permite lectura (GET) a cualquier autenticado; escritura solo a Administrador."""

    message = "Solo el perfil Administrador puede crear, modificar o eliminar este recurso."

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.method in SAFE_METHODS:
            return True
        return es_administrador(request.user)


class PermisoCompromisoPorRol(BasePermission):
    """Permite operar compromisos (GET/POST/PUT) a autenticados; DELETE solo a Administrador."""

    message = "Solo el perfil Administrador está autorizado para eliminar compromisos."

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        if request.method == "DELETE":
            return es_administrador(request.user)
        return True