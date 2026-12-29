import time
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import client
from .models import Medication, SyncRun
from .normalize import RegistryError, normalize


def start_run(dry_run):
    # The unique constraint serializes workers without locking SQLite during HTTP.
    try:
        with transaction.atomic():
            now = timezone.now()
            SyncRun.objects.filter(finished=None, started__lt=now - timedelta(hours=6)).update(
                finished=now, error="Истекло время выполнения."
            )
            return SyncRun.objects.create(dry_run=dry_run)
    except IntegrityError as exc:
        raise RegistryError("Синхронизация уже выполняется.") from exc


def collect(run, max_pages, delay, fetch, progress):
    catalog = {}
    page = last = 1
    while page <= last and (max_pages is None or page <= max_pages):
        if page > 1:
            time.sleep(delay)
        try:
            run.total, last, records = client.validate_page(fetch(page), page, run.total)
            for record in records:
                item = normalize(record)
                if item.external_uuid in catalog:
                    raise RegistryError("Повтор UUID или страницы. Проверьте выдачу.")
                catalog[item.external_uuid] = item
        except RegistryError as exc:
            raise RegistryError(f"Страница {page}. {exc}") from exc
        run.pages = page
        if progress:
            progress(f"Гален · страница {page} из {last} · записей {len(catalog)}")
        page += 1
    return catalog


@transaction.atomic
def apply_catalog(run, catalog, preview):
    if not SyncRun.objects.select_for_update().filter(pk=run.pk, finished=None).exists():
        raise RegistryError("Истекло время выполнения синхронизации.")
    existing = Medication.objects.in_bulk(catalog, field_name="external_uuid")
    fields = [
        f.name
        for f in Medication._meta.concrete_fields
        if f.name
        not in ("id", "external_uuid", "synced_at", "illustration", "reference", "from_registry")
    ]
    new, changed, unchanged = [], [], []
    now = timezone.now()
    for uid, item in catalog.items():
        old = existing.get(uid)
        item.synced_at = now
        if not old:
            new.append(item)
        elif not old.from_registry:
            raise RegistryError("UUID совпал с локальной карточкой.")
        elif old.updated_at and not item.updated_at:
            raise RegistryError("В обновляемой записи отсутствует прежняя дата изменения.")
        elif old.updated_at and item.updated_at and item.updated_at < old.updated_at:
            raise RegistryError("Источник вернул более старую версию записи.")
        elif any(getattr(old, k) != getattr(item, k) for k in fields):
            item.pk = old.pk
            changed.append(item)
        else:
            unchanged.append(old.pk)
    if run.dry_run:
        if preview:
            for label, items in (("Добавить", new), ("Обновить", changed)):
                for item in items[:10]:
                    preview(f"{label} · {item.name} · {item.number or item.external_uuid}")
    else:
        Medication.objects.bulk_create(new, batch_size=100)
        Medication.objects.bulk_update(changed, [*fields, "synced_at"], batch_size=12)
        for start in range(0, len(unchanged), 500):
            Medication.objects.filter(pk__in=unchanged[start : start + 500]).update(synced_at=now)
    run.created, run.updated, run.unchanged = len(new), len(changed), len(unchanged)
    run.finished = now
    run.save()


def synchronize(*, dry_run=False, max_pages=None, delay=2, preview=None, fetch=None, progress=None):
    run = start_run(dry_run)
    try:
        catalog = collect(run, max_pages, delay, fetch or client.fetch, progress)
        apply_catalog(run, catalog, preview)
    except (Exception, KeyboardInterrupt) as exc:
        error = str(exc) if isinstance(exc, RegistryError) else type(exc).__name__
        SyncRun.objects.filter(pk=run.pk, finished=None).update(
            pages=run.pages, total=run.total, error=error, finished=timezone.now()
        )
        raise
    return run
