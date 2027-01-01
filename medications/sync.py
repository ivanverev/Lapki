import time
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from . import client
from .models import Medication, SyncRun
from .normalize import RegistryError, normalize


def start_run(dry_run, registry_page=None):
    # The unique constraint serializes workers without locking SQLite during HTTP.
    try:
        with transaction.atomic():
            now = timezone.now()
            SyncRun.objects.filter(finished=None).filter(
                Q(started__lt=now - timedelta(hours=6))
                | Q(registry_page__isnull=False, started__lt=now - timedelta(minutes=2))
            ).update(finished=now, error="Истекло время выполнения.")
            return SyncRun.objects.create(dry_run=dry_run, registry_page=registry_page)
    except IntegrityError as exc:
        raise RegistryError("Синхронизация уже выполняется.") from exc


def collect(run, max_pages, delay, fetch, progress):
    catalog = {}
    page = last = run.registry_page or 1
    while page <= last and (max_pages is None or run.pages < max_pages):
        if run.pages:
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
        run.pages += 1
        if progress:
            progress(f"Гален · страница {page} из {last} · записей {len(catalog)}")
        page += 1
    return catalog


@transaction.atomic
def apply_catalog(run, catalog, preview, *, complete):
    if not SyncRun.objects.select_for_update().filter(pk=run.pk, finished=None).exists():
        raise RegistryError("Истекло время выполнения синхронизации.")
    existing = Medication.objects.in_bulk(catalog, field_name="external_uuid")
    if run.registry_page and len(existing) == len(catalog):
        raise RegistryError("Реестр повторил загруженную страницу.")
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
        if complete:
            Medication.objects.filter(from_registry=True, missing=False).exclude(
                external_uuid__in=catalog
            ).update(missing=True, is_current=None)
    run.created, run.updated, run.unchanged = len(new), len(changed), len(unchanged)
    run.finished = now
    run.save()


def execute(run, *, max_pages=None, delay=2, preview=None, fetch=None, progress=None):
    try:
        catalog = collect(run, max_pages, delay, fetch or client.fetch, progress)
        complete = (
            run.registry_page is None
            and max_pages is None
            and len(catalog) == run.total
            and run.total > 0
        )
        apply_catalog(run, catalog, preview, complete=complete)
    except (Exception, KeyboardInterrupt) as exc:
        error = str(exc) if isinstance(exc, RegistryError) else type(exc).__name__
        SyncRun.objects.filter(pk=run.pk, finished=None).update(
            pages=run.pages, total=run.total, error=error, finished=timezone.now()
        )
        raise
    return run


def synchronize(*, dry_run=False, max_pages=None, delay=2, preview=None, fetch=None, progress=None):
    return execute(
        start_run(dry_run),
        max_pages=max_pages,
        delay=delay,
        preview=preview,
        fetch=fetch,
        progress=progress,
    )


def registry_progress():
    # A later quick import must not rewind a longer successful import.
    last = (
        SyncRun.objects.filter(dry_run=False, error="", finished__isnull=False, pages__gt=0)
        .annotate(following=Coalesce("registry_page", 1) + F("pages"))
        .order_by("-following", "-finished")
        .first()
    )
    count = Medication.objects.filter(from_registry=True).count()
    if not count:
        return {"next": 1, "count": 0, "total": 0}
    if not last:
        return {"next": None, "count": count, "total": 0}
    more = count < last.total and (last.following - 1) * client.PAGE_SIZE < last.total
    return {"next": last.following if more else None, "count": count, "total": last.total}


def extend_catalog(expected):
    # Reserve exactly the next page, then release the DB transaction before HTTP.
    with transaction.atomic():
        page = registry_progress()["next"]
        if not page or page != expected:
            return
        run = start_run(False, registry_page=page)
    execute(run, max_pages=1, fetch=lambda n: client.fetch(n, interactive=True))
