import time
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from . import client
from .models import Medication, RegistryCheckpoint, SyncRun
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


REGISTRY_FIELDS = [
    f.name
    for f in Medication._meta.concrete_fields
    if f.name
    not in ("id", "external_uuid", "synced_at", "illustration", "reference", "from_registry")
]


def changed_record(original, current):
    return (
        not original
        or not original.from_registry
        or any(getattr(original, k) != getattr(current, k) for k in REGISTRY_FIELDS)
    )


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
    # The source sorts by date without a snapshot token. Before reconciling
    # absences, verify the ordered records in a second pass over multi-page results.
    if max_pages is None and run.pages > 1:
        ids = list(catalog)
        for number in range(1, last + 1):
            time.sleep(delay)
            _, _, records = client.validate_page(fetch(number), number, run.total)
            start = (number - 1) * client.PAGE_SIZE
            checked = [normalize(r) for r in records]
            if (
                any(changed_record(catalog.get(r.external_uuid), r) for r in checked)
                or [r.external_uuid for r in checked] != ids[start : start + client.PAGE_SIZE]
            ):
                raise RegistryShift("Состав страниц изменился. Повторите сверку.")
    return catalog


class RegistryShift(RegistryError):
    pass


def checkpoint(run, catalog, complete):
    ids = list(map(str, catalog))
    previous = RegistryCheckpoint.objects.filter(pk=1).first()
    if run.registry_page and run.registry_page > 1:
        offset = (run.registry_page - 1) * client.PAGE_SIZE
        if not previous or previous.total != run.total or len(previous.ids) != offset:
            raise RegistryShift("Изменилось число записей. Повторите загрузку.")
        if set(ids).intersection(previous.ids):
            raise RegistryError("Повтор UUID на границе страниц. Каталог неполный.")
        ids = previous.ids + ids
    elif (
        not complete
        and previous
        and previous.total == run.total
        and previous.ids[: len(ids)] == ids
    ):
        return
    RegistryCheckpoint.objects.update_or_create(
        pk=1, defaults={"total": run.total, "ids": ids, "checked": len(ids) if complete else 0}
    )


@transaction.atomic
def apply_catalog(run, catalog, preview, *, complete):
    if not SyncRun.objects.select_for_update().filter(pk=run.pk, finished=None).exists():
        raise RegistryError("Истекло время выполнения синхронизации.")
    existing = Medication.objects.in_bulk(catalog, field_name="external_uuid")
    fields = REGISTRY_FIELDS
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
        checkpoint(run, catalog, complete)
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


def verify_page(run, previous, fetch):
    # Keep interactive requests bounded even for a registry of thousands of pages.
    start = previous.checked
    number = start // client.PAGE_SIZE + 1
    run.total = previous.total
    total, _, records = client.validate_page(fetch(number), number, 0)
    checked = [normalize(row) for row in records]
    ids = [str(r.external_uuid) for r in checked]
    if total != previous.total or ids != previous.ids[start : start + client.PAGE_SIZE]:
        raise RegistryShift("Состав страниц изменился. Повторите сверку.")
    with transaction.atomic():
        if not SyncRun.objects.filter(pk=run.pk, finished=None).update(
            pages=1, total=total, finished=timezone.now()
        ):
            raise RegistryError("Истекло время выполнения сверки.")
        local = Medication.objects.in_bulk(ids, field_name="external_uuid")
        if any(changed_record(local.get(item.external_uuid), item) for item in checked):
            raise RegistryShift("Изменились сведения реестра. Повторите сверку.")
        previous.checked += len(ids)
        previous.save(update_fields=["checked"])
    run.refresh_from_db()
    return run


def execute(run, *, max_pages=None, delay=2, preview=None, fetch=None, progress=None):
    try:
        if run.registry_page and run.registry_page > 1:
            previous = RegistryCheckpoint.objects.get(pk=1)
            if len(previous.ids) == previous.total:
                return verify_page(run, previous, fetch)
            number = run.registry_page - 1
            total, _, records = client.validate_page(fetch(number), number, 0)
            if (
                total != previous.total
                or [str(normalize(r).external_uuid) for r in records]
                != previous.ids[-client.PAGE_SIZE :]
            ):
                raise RegistryShift("Границы страниц изменились. Начните загрузку заново.")
            run.total = total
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
        with transaction.atomic():
            active = SyncRun.objects.filter(pk=run.pk, finished=None).update(
                pages=run.pages, total=run.total, error=error, finished=timezone.now()
            )
            if active and not run.dry_run and isinstance(exc, RegistryShift):
                RegistryCheckpoint.objects.filter(pk=1).delete()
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
    current = RegistryCheckpoint.objects.filter(pk=1).first()
    if not current:
        # Standalone offline fixtures have no sync history to resume.
        if not SyncRun.objects.filter(dry_run=False).exists():
            count = Medication.objects.filter(from_registry=True).count()
            if count:
                return {"next": None, "count": count, "total": 0}
        return {"next": 1, "count": 0, "total": 0}
    count = len(current.ids)
    if count == current.total and not current.complete:
        pages = (count + client.PAGE_SIZE - 1) // client.PAGE_SIZE
        return {
            "next": pages + current.checked // client.PAGE_SIZE + 1,
            "count": count,
            "total": current.total,
            "checking": True,
            "checked": current.checked,
        }
    following = count // client.PAGE_SIZE + 1 if count < current.total else None
    return {"next": following, "count": count, "total": current.total}


def extend_catalog(expected):
    # Reserve exactly the next page, then release the DB transaction before HTTP.
    with transaction.atomic():
        page = registry_progress()["next"]
        if not page or page != expected:
            return
        run = start_run(False, registry_page=page)
    execute(run, max_pages=1, fetch=lambda n: client.fetch(n, interactive=True))
