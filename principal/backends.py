from django.contrib.auth import get_user_model
from django.contrib.auth.backends import ModelBackend
from django.db.models import Q

from .reglas import normalizar_rut

UserModel = get_user_model()


class CorreoInstitucionalBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if not username or not password:
            return None

        identificador = username.strip()
        filtro = Q(email__iexact=identificador) | Q(username__iexact=identificador)

        if "@" not in identificador and all(c in "0123456789.-kK " for c in identificador):
            rut_normalizado = normalizar_rut(identificador)
            if rut_normalizado:
                filtro |= Q(username__iexact=rut_normalizado) | Q(
                    username__iexact=rut_normalizado.replace(".", "")
                )

        usuario = UserModel.objects.filter(filtro).order_by("id").first()
        if usuario and usuario.check_password(password) and self.user_can_authenticate(usuario):
            return usuario
        return None