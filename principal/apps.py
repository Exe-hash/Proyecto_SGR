from django.apps import AppConfig
from django.db.models.signals import post_migrate

def crear_roles_por_defecto(sender, **kwargs):
    """Consolida los 4 roles base protegidos y migra 'Supervisor' -> 'Delegado' sin duplicar."""
    from django.contrib.auth.models import Group

    grupo_supervisor = Group.objects.filter(name="Supervisor").first()
    grupo_delegado = Group.objects.filter(name="Delegado").first()

    if grupo_supervisor:
        if grupo_delegado is None:
            grupo_supervisor.name = "Delegado"
            grupo_supervisor.save(update_fields=["name"])
        else:
            for usuario in grupo_supervisor.user_set.all():
                usuario.groups.add(grupo_delegado)
                usuario.groups.remove(grupo_supervisor)
            grupo_supervisor.delete()

    roles_base = ["Funcionario", "Delegado", "Coordinador", "Administrador"]
    for rol in roles_base:
        Group.objects.get_or_create(name=rol)

    print("Verificación de roles completada: Funcionario, Delegado, Coordinador, Administrador confirmados.")

class PrincipalConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'principal'

    def ready(self):
        post_migrate.connect(crear_roles_por_defecto, sender=self)