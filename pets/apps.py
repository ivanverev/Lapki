from django.apps import AppConfig


class PetsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "pets"

    def ready(self):
        from django.db.backends.signals import connection_created

        from .identity import register_functions

        connection_created.connect(register_functions)
