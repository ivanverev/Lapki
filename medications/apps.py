from django.apps import AppConfig


class MedicationsConfig(AppConfig):
    name = "medications"

    def ready(self):
        from django.db.backends.signals import connection_created

        connection_created.connect(register_search)

    verbose_name = "Медикаменты"


def register_search(sender, connection, **kwargs):
    from .models import release_key

    if connection.vendor == "sqlite":
        connection.connection.create_function("lapki_release", 1, release_key, deterministic=True)
