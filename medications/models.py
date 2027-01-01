import re

from django.conf import settings
from django.db import models
from django.utils import timezone

REGISTRY = "https://galen.vetrf.ru/#/registry/pharm/registry"
SPECIES = {"cat": ("кошка", "кошки"), "dog": ("собака", "собаки")}


def folded(value):
    return value.casefold().replace("ё", "е")


def release_key(text):
    import unicodedata

    value = folded(unicodedata.normalize("NFKC", text)).replace(",", ".")
    return re.sub(r"\s+", "", value)


class MedicationQuerySet(models.QuerySet):
    def suggestions(self, query):
        key = release_key(query)
        fields = ("number", "strength", "package")
        aliases = {
            f"normalized_{field}": models.Func(
                field, function="lapki_release", output_field=models.TextField()
            )
            for field in fields
        }
        match = models.Q(search_text__contains=folded(query.strip()))
        if not key:
            return self.none()
        split = re.search(r"\s+(?=\d)", query)
        if split:
            name = folded(query[: split.start()])
            release = release_key(query[split.end() :])
            if release:
                match |= models.Q(search_text__contains=name) & (
                    models.Q(normalized_strength=release) | models.Q(normalized_package=release)
                )
        for field in aliases:
            if key[0].isdigit():
                match |= models.Q(
                    **{
                        field + "__regex": r"(?<![\d.])"
                        + re.escape(key)
                        + (r"(?![\d.])" if key[-1].isdigit() else "")
                    }
                )
            else:
                match |= models.Q(**{field + "__contains": key})
        return self.alias(**aliases).filter(match)

    def search(self, query):
        return self.filter(search_text__contains=folded(query.strip())) if query.strip() else self

    def for_species(self, species):
        if species in SPECIES:
            return self.filter(**{f"for_{species}": True})
        if species:
            return self.filter(species_keys__contains=f"\n{folded(species)}\n")
        return self


class Medication(models.Model):
    external_uuid = models.UUIDField("UUID записи", unique=True)
    from_registry = models.BooleanField("Из реестра", default=True)
    reference = models.URLField("Источник вне реестра", max_length=1000, blank=True)
    layouts = models.JSONField("Макеты упаковки", default=list, blank=True)
    illustration = models.JSONField("Изображение", default=dict, blank=True)
    source_id = models.UUIDField("ID карточки", null=True, blank=True)
    name = models.CharField("Торговое наименование", max_length=512, db_index=True)
    chemical_name = models.TextField("МНН или химическое название", blank=True)
    substances = models.TextField("Действующие вещества", blank=True)
    composition = models.TextField("Состав", blank=True)
    form = models.TextField("Лекарственная форма", blank=True, db_index=True)
    strength = models.TextField("Дозировка выпуска", blank=True)
    package = models.TextField("Упаковка", blank=True)
    group = models.TextField("Фармакологическая группа", blank=True, db_index=True)
    indications = models.TextField("Показания", blank=True)
    contraindications = models.TextField("Противопоказания", blank=True)
    side_effects = models.TextField("Побочные действия", blank=True)
    species = models.JSONField("Виды животных", default=list, blank=True)
    for_cat = models.BooleanField("Кошки", default=False, db_index=True)
    for_dog = models.BooleanField("Собаки", default=False, db_index=True)
    producer = models.TextField("Производитель", blank=True)
    country = models.TextField("Страна происхождения", blank=True)
    prescription = models.BooleanField("По рецепту", null=True, db_index=True)
    sales = models.TextField("Условия отпуска", blank=True)
    shelf_life = models.TextField("Срок годности", blank=True)
    storage = models.TextField("Условия хранения", blank=True)
    number = models.TextField("Регистрационный номер", blank=True, db_index=True)
    status = models.TextField("Статус регистрации", blank=True, db_index=True)
    registered = models.DateField("Дата регистрации", null=True)
    expires = models.DateField("Окончание регистрации", null=True)
    instructions = models.JSONField("Инструкции", default=list, blank=True)
    synced_at = models.DateTimeField("Синхронизация", default=timezone.now)
    updated_at = models.DateTimeField("Изменение в реестре", null=True)
    missing = models.BooleanField("Не найден при полной сверке", default=False)
    is_current = models.BooleanField("Актуальность подтверждена", null=True)
    search_text = models.TextField(editable=False)
    species_keys = models.TextField(editable=False)
    objects = MedicationQuerySet.as_manager()

    class Meta:
        ordering = ["name", "pk"]
        verbose_name = "препарат"
        verbose_name_plural = "Препараты"

    def __str__(self):
        return self.name

    def prepare_search(self):
        # SQLite LIKE does not fold Cyrillic. Match species as whole names only.
        self.search_text = folded(f"{self.name}\n{self.substances}\n{self.chemical_name}")
        names = {folded(name) for name in self.species}
        self.species_keys = "\n" + "\n".join(sorted(names)) + "\n"
        self.for_cat = not names.isdisjoint(SPECIES["cat"])
        self.for_dog = not names.isdisjoint(SPECIES["dog"])

    def save(self, *args, **kwargs):
        self.prepare_search()
        if kwargs.get("update_fields"):
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {
                "search_text",
                "species_keys",
                "for_cat",
                "for_dog",
            }
        super().save(*args, **kwargs)

    @property
    def source_url(self):
        if not self.from_registry:
            return self.reference
        return f"{REGISTRY}/{self.source_id}" if self.source_id else REGISTRY

    @property
    def warning(self):
        if not self.from_registry:
            return "Добавлено вне реестра. Регистрация не подтверждена."
        if self.missing:
            return "Не найден при последней полной сверке. Перепроверьте запись в реестре."
        if self.is_current is False:
            return "Регистрация не действует или приостановлена. Проверьте статус в реестре."
        if self.expires and self.expires < timezone.localdate():
            return "Указанный срок регистрации истёк. Проверьте сведения в реестре."
        if not self.is_current:
            return "Актуальность регистрации не подтверждена."
        return ""

    @property
    def display_strength(self):
        # Some registry records use a row of hash signs for missing data.
        return self.strength if self.strength.strip("# \n\r\t") else ""

    @property
    def release_label(self):
        form = self.form
        if form and re.search(rf"(?<!\w){re.escape(folded(form))}(?!\w)", folded(self.name)):
            form = ""
        return " · ".join(filter(None, (form, self.display_strength)))

    @property
    def dispensing(self):
        return {True: "По рецепту", False: "Без рецепта", None: "Отпуск не указан"}[
            self.prescription
        ]

    def species_note(self, species):
        if species not in SPECIES or not self.species:
            return "Недостаточно данных о целевом виде животного."
        if getattr(self, f"for_{species}"):
            return "Вид указан в реестре. Это не гарантирует безопасность применения."
        return "Вид питомца не указан среди целевых."


def species_choices(items=None):
    if items is None:
        items = Medication.objects.all()
    values = items.order_by().values_list("species", flat=True).distinct()
    return sorted({name for names in values for name in names}, key=str.casefold)


class RegistryCheckpoint(models.Model):
    """Ordered UUIDs from the current verified prefix, independent of historical cards."""

    total = models.PositiveIntegerField()
    ids = models.JSONField()
    checked = models.PositiveIntegerField("Повторно сверено UUID", default=0)

    @property
    def complete(self):
        return 0 < self.total == len(self.ids) == self.checked


class SyncRun(models.Model):
    started = models.DateTimeField("Начало", default=timezone.now)
    finished = models.DateTimeField("Завершение", null=True)
    dry_run = models.BooleanField("Предпросмотр", default=False)
    registry_page = models.PositiveIntegerField("Страница автозагрузки", null=True, blank=True)
    pages = models.PositiveIntegerField("Страниц", default=0)
    total = models.PositiveIntegerField("Всего в источнике", default=0)
    created = models.PositiveIntegerField("Новых", default=0)
    updated = models.PositiveIntegerField("Изменено", default=0)
    unchanged = models.PositiveIntegerField("Без изменений", default=0)
    error = models.TextField("Ошибка", blank=True)

    class Meta:
        ordering = ["-started"]
        verbose_name = "синхронизация"
        verbose_name_plural = "Синхронизации"
        constraints = [
            models.UniqueConstraint(
                models.Value(1), condition=models.Q(finished=None), name="one_catalog_sync"
            )
        ]

    def __str__(self):
        return f"Гален · {timezone.localtime(self.started):%d.%m.%Y %H:%M}"

    @property
    def processed(self):
        return self.created + self.updated + self.unchanged


class CatalogProposal(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "На проверке"
        ACCEPTED = "accepted", "Добавлено"
        REJECTED = "rejected", "Отклонено"

    key = models.CharField(max_length=64, unique=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    source = models.CharField(max_length=30, default="user")
    name = models.CharField("Название", max_length=300)
    producer = models.CharField("Производитель", max_length=250, blank=True)
    form = models.CharField("Форма выпуска", max_length=150, blank=True)
    strength = models.CharField("Дозировка выпуска", max_length=150, blank=True)
    package = models.CharField("Фасовка", max_length=150, blank=True)
    url = models.URLField("Страница препарата", max_length=1000, blank=True)
    digest = models.CharField(max_length=64, blank=True)
    state = models.CharField(max_length=12, choices=State, default=State.PENDING)
    medication = models.ForeignKey(Medication, null=True, on_delete=models.PROTECT)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        verbose_name = "предложение для каталога"
        verbose_name_plural = "Предложения для каталога"
