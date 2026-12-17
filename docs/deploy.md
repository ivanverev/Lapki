# Развёртывание «Лапок» на PythonAnywhere

Рабочая конфигурация: **Python 3.13**, проект в `~/lapki`, виртуальное окружение в `~/lapki-venv`. Команды выполняются в **Consoles → Bash**. Замените `USER` на логин PythonAnywhere, а `USER.pythonanywhere.com` на точный домен из вкладки **Web**, если он отличается.

## Первое развёртывание

Клонируйте проверенную версию с GitHub. Локальную базу, фотографии и файл `.env` не переносите в публичный репозиторий.

```bash
git clone https://github.com/ivanverev/Lapki.git ~/lapki
cd ~/lapki
python3.13 -m venv ~/lapki-venv
source ~/lapki-venv/bin/activate
python -m pip install -r requirements.txt
```

Создайте `.env` на хостинге. Эта команда генерирует отдельный ключ, не выводит его в консоль и не перезаписывает существующий файл.

```bash
(
  umask 077
  set -o noclobber
  printf 'DJANGO_SECRET_KEY=%s\nDJANGO_DEBUG=False\nDJANGO_ALLOWED_HOSTS=%s\n' \
    "$(python -c 'import secrets; print(secrets.token_urlsafe(54))')" \
    'USER.pythonanywhere.com' > .env
)
```

Подготовьте схему БД и статические файлы. `seed_demo` создаёт учебные аккаунты и данные. Пароли появятся в консоли один раз: сохраните их приватно, не добавляйте в README. Для демонстрации доступ администратора не нужен.

```bash
python manage.py check --deploy
python manage.py migrate --noinput
python manage.py collectstatic --noinput
python manage.py seed_demo
```

В **Web → Add a new web app** выберите **Manual configuration → Python 3.13**. Укажите:

| Поле | Значение |
| --- | --- |
| Source code | `/home/USER/lapki` |
| Virtualenv | `/home/USER/lapki-venv` |
| Static files | URL `/static/`, каталог `/home/USER/lapki/staticfiles/` |

В **WSGI configuration file** подключите проект:

```python
import sys

sys.path.insert(0, "/home/USER/lapki")
from config.wsgi import application
```

Оставьте каталог `media/` без публичного сопоставления. Фото питомцев выдаёт Django, проверяя права пользователя. Включите **Force HTTPS** и нажмите **Reload**. Откройте сайт в приватном окне и проверьте вход, календарь, фото и отчёт с графиком. Если страница не открывается, начните с **Web → Error log**.

## Безопасное обновление

База SQLite (`~/lapki/db.sqlite3`), каталог `media/` и файл `.env` остаются на сервере между релизами. Не удаляйте каталог проекта ради обновления и не заменяйте серверную БД локальной. Если на сайте уже есть данные, делайте резервную копию в момент, когда никто не добавляет записи или фотографии.

```bash
cd ~/lapki
source ~/lapki-venv/bin/activate
git branch --show-current
git status --short
```

Продолжайте только на ветке `main` с чистой рабочей копией. Сохраните локально на сервере резервную копию SQLite и фотографий; каталог резервной копии не должен быть доступен через сайт.

```bash
backup="$(mktemp -d "$HOME/lapki-backup.XXXXXXXX")"
python - "$backup/db.sqlite3" <<'PY'
import sqlite3
import sys
from contextlib import closing

with closing(sqlite3.connect("file:db.sqlite3?mode=ro", uri=True)) as source:
    with closing(sqlite3.connect(sys.argv[1])) as target:
        source.backup(target)
PY
if [ -d media ]; then cp -a media "$backup/"; fi
```

Если все команды завершились без ошибок, обновите код и зависимости:

```bash
git pull --ff-only origin main && \
python -m pip install -r requirements.txt && \
python manage.py check --deploy && \
python manage.py migrate --noinput && \
python manage.py collectstatic --noinput && \
git log -1 --oneline
```

При ошибке остановитесь и выясните причину до **Reload**. Команда `git pull --ff-only` не переписывает и не сливает расходящиеся ветки. После **Reload** повторите проверку по HTTPS и убедитесь, что сохранились данные и фотографии. Повторно запускать `seed_demo` для обновления не нужно.

`check --deploy` может показать предупреждения HSTS **W005** и **W021**. Поддомены и предварительная загрузка HSTS намеренно не включены; эти настройки оценивают для конкретного домена.

## Продление бесплатного сайта

В панели PythonAnywhere откройте **Web**, выберите приложение и проверьте дату отключения. До этой даты нажмите **Run until 1 month from today**. Убедитесь, что дата изменилась, затем проверьте сайт по HTTPS. **Reload** перезапускает приложение, но не заменяет продление.

Справка PythonAnywhere: [существующий Django-проект](https://help.pythonanywhere.com/pages/DeployExistingDjangoProject/), [настройка статики](https://help.pythonanywhere.com/pages/DjangoStaticFiles/), [бесплатный тариф](https://help.pythonanywhere.com/pages/FreeAccountsFeatures/). Локальный запуск описан в [README](../README.md).
