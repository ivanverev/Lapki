# Публикация на PythonAnywhere

Локальная версия запускается по инструкции в [README](../README.md). Эти шаги относятся к последующей публикации. Общие настройки описаны в документации PythonAnywhere по [существующему Django-проекту](https://help.pythonanywhere.com/pages/DeployExistingDjangoProject/) и [статическим файлам](https://help.pythonanywhere.com/pages/DjangoStaticFiles/).

1. Опубликуйте проверенный репозиторий без локальной базы, паролей и файлов окружения. На хостинге клонируйте его в `/home/USER/lapki`. Замените USER и домен на свои. Подберите одну доступную версию Python для окружения и веб-приложения.
2. В консоли хостинга создайте окружение и установите зависимости.

```bash
cd ~/lapki
python3 -m venv ~/.virtualenvs/lapki
source ~/.virtualenvs/lapki/bin/activate
python -m pip install -r requirements.txt
python -c "import secrets; print(secrets.token_urlsafe(54))"
```

3. Создайте приватный файл `~/lapki/.env`. Укажите `DJANGO_DEBUG=False`, `DJANGO_ALLOWED_HOSTS=USER.pythonanywhere.com` и `DJANGO_SECRET_KEY` с новым значением из предыдущей команды. Ограничьте доступ к файлу командой `chmod 600 .env`. Перед обновлением сохраните резервную копию БД и каталога `~/lapki/media/`, если в нём уже есть фотографии питомцев.
4. Подготовьте БД и статику.

```bash
python manage.py check --deploy
python manage.py migrate
python manage.py collectstatic --noinput
python manage.py createsuperuser
python manage.py seed_demo
```

5. В панели Web создайте приложение с ручной конфигурацией. Укажите окружение `/home/USER/.virtualenvs/lapki`. В WSGI-файле хостинга подключите точку входа проекта.

```python
import sys

sys.path.insert(0, "/home/USER/lapki")
from config.wsgi import application
```

6. Настройте выдачу `/static/` из `/home/USER/lapki/staticfiles/`. Включите HTTPS и перезагрузите приложение. В режиме публикации Django перенаправляет на HTTPS и ставит защищённые cookie.
7. В приватном окне проверьте регистрацию, вход, календарь, загрузку графиков, права второго аккаунта и печать. Убедитесь, что сайт открывается по HTTPS. Затем добавьте фактический адрес в README. Передавайте проверяющему только доступ к вымышленным данным. Пароль администратора остаётся у владельца.

## Локальная проверка настроек публикации

В чистой копии проверены миграции, сборка статики и ответ Django на тестовый HTTPS-запрос при отключённой отладке. Реальный домен и конфигурацию хостинга ещё предстоит проверить. Команда `check --deploy` выдаёт два предупреждения HSTS, W005 и W021. Распространение HSTS на поддомены и предварительная загрузка политики оставлены выключенными. Перед их включением нужно проверить условия конкретного домена и его поддоменов.
