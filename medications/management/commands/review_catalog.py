from django.core.management.base import BaseCommand, CommandError

from medications.models import CatalogProposal, Medication
from medications.photos import directory
from medications.proposals import decide
from medications.sources import SOURCES


class Command(BaseCommand):
    help = "Проверить заявки, добавить карточку или связать с существующей."

    def add_arguments(self, parser):
        parser.add_argument("--source", choices=["user", *SOURCES])
        parser.add_argument("--show", type=int, metavar="ID")
        parser.add_argument(
            "--verified",
            action="store_true",
            help="Фото проверено. При публикации подтверждается отдельный вариант препарата",
        )
        parser.add_argument("--replace", action="store_true", help="Заменить изображение")
        actions = parser.add_mutually_exclusive_group()
        actions.add_argument("--publish", type=int, metavar="ID")
        actions.add_argument("--link", type=int, nargs=2, metavar=("ID", "MEDICATION_ID"))
        actions.add_argument("--reject", type=int, metavar="ID")

    def handle(self, **options):
        for action in ("publish", "link", "reject"):
            value = options[action]
            if value is None:
                continue
            if options["show"] is not None or options["source"]:
                raise CommandError("Фильтры доступны только при просмотре.")
            pk, target = value if action == "link" else (value, None)
            try:
                item = decide(
                    pk, action, target, verified=options["verified"], replace=options["replace"]
                )
            except (Medication.DoesNotExist, CatalogProposal.DoesNotExist) as exc:
                raise CommandError("Проверьте номера заявки и препарата.") from exc
            except (ValueError, OSError) as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(f"Карточка №{item.pk}" if item else "Отклонено.")
            return

        entries = CatalogProposal.objects.filter(state=CatalogProposal.State.PENDING)
        if options["source"]:
            entries = entries.filter(source=options["source"])
        if options["show"] is not None:
            entries = entries.filter(pk=options["show"])
        self.stdout.write(f"На проверке · {entries.count()}")
        for entry in entries[:30]:
            self.stdout.write(f"{entry.pk} · {entry.source} · {entry.name!r}")
            if options["show"] is not None:
                for key in ("producer", "form", "strength", "package", "url"):
                    if value := getattr(entry, key):
                        self.stdout.write(f"{entry._meta.get_field(key).verbose_name} · {value!r}")
                if entry.digest:
                    self.stdout.write(str(directory() / f"{entry.digest}.webp"))
                for item in Medication.objects.search(entry.name.split()[0].strip("®,"))[:10]:
                    self.stdout.write(
                        f"№{item.pk} · {item.name!r} · {item.form!r} · {item.strength!r} · {item.package!r} · {item.producer!r}"
                    )
