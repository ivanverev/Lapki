import hashlib
import json
import re
from uuid import uuid4

from django.db import transaction

from .models import CatalogProposal, Medication, folded
from .photos import directory, photo_for, photo_index, save_thumbnail, signature


def proposal_key(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def propose_product(key, url, name, producer, picture):
    return CatalogProposal.objects.get_or_create(
        key=proposal_key(key, url),
        defaults={
            "source": key,
            "url": url,
            "name": name,
            "producer": producer,
            "digest": (lambda: save_thumbnail(picture)) if picture else "",
        },
    )


def submit(form, user):
    fields = {name: form.cleaned_data[name] for name in form.Meta.fields}
    key = proposal_key(user.pk, *(folded(value) for value in fields.values()))
    picture = form.cleaned_data["picture"]
    if picture:
        fields["digest"] = lambda: save_thumbnail(picture)
    return CatalogProposal.objects.get_or_create(key=key, defaults={**fields, "author": user})


def check_link(entry, item, verified, replace):
    incomplete = False
    for field in ("name", "producer", "form", "strength", "package"):
        proposed, current = (
            folded(" ".join(getattr(obj, field).split())).strip("# ") for obj in (entry, item)
        )
        if not proposed or not current:
            incomplete = True
        elif proposed != current:
            label = item._meta.get_field(field).verbose_name
            raise ValueError(f"Не совпадает поле «{label}». Выберите другую карточку.")
        elif field in ("form", "strength", "package") and re.search(
            r";|\||(?<!\d),|,(?!\d)|\sили\s|\s/\s", proposed
        ):
            incomplete = True
    if entry.digest:
        if incomplete and not verified:
            raise ValueError("Данные неполные или неоднозначные. Проверьте вариант на фото.")
        existing = photo_for(item, photo_index())
        if existing and existing["digest"] != entry.digest and not replace:
            raise ValueError("Подтвердите замену существующего изображения.")


@transaction.atomic
def decide(pk, action, medication_id=None, *, verified=False, replace=False):
    entry = CatalogProposal.objects.select_for_update().get(pk=pk)
    if entry.state != CatalogProposal.State.PENDING:
        raise ValueError("Предложение уже рассмотрено.")
    if action == "reject":
        entry.state = CatalogProposal.State.REJECTED
        entry.save(update_fields=["state"])
        return None

    if action == "link":
        item = Medication.objects.select_for_update().get(pk=medication_id)
        check_link(entry, item, verified, replace)
    elif action == "publish":
        fields = {
            name: getattr(entry, name)
            for name in ("name", "form", "strength", "package", "producer")
        }
        if Medication.objects.filter(**fields).exists():
            raise ValueError("Такая карточка уже есть. Используйте --link.")
        item = Medication.objects.create(
            external_uuid=uuid4(), from_registry=False, reference=entry.url, **fields
        )
    else:
        raise ValueError("Неизвестное действие.")

    if entry.digest:
        file = directory() / f"{entry.digest}.webp"
        if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != entry.digest:
            raise ValueError("Изображение отсутствует или повреждено.")
        item.illustration = {
            "record": signature(item),
            "digest": entry.digest,
            "source": entry.url,
            "kind": "pack",
            "contributed": True,
        }
        item.save(update_fields=["illustration"])
    entry.medication = item
    entry.state = CatalogProposal.State.ACCEPTED
    entry.save(update_fields=["medication", "state"])
    return item
