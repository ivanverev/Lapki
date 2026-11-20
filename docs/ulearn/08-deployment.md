# Рекомендации по деплою

1. Добавь домен хостинга в `ALLOWED_HOSTS`, настрой `STATIC_ROOT`, production-секреты и `DEBUG=False`. Отправь подготовленный код в GitHub.
2. На PythonAnywhere открой Bash, клонируй репозиторий и перейди в папку с `manage.py`.

```bash
python3 -m venv venv
source venv/bin/activate
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py collectstatic
```

3. На вкладке **Web** создай приложение через **Manual configuration** и выбери подходящую версию Python. В **Virtualenv** укажи путь к `venv`, в **Source code** укажи путь к проекту.
4. Укажи путь к проекту и модуль настроек в WSGI-файле. Замени значения примера своими.

```python
import os
import sys

project_path = "/home/USERNAME/REPOSITORY"
if project_path not in sys.path:
    sys.path.append(project_path)

os.environ["DJANGO_SETTINGS_MODULE"] = "mysite.settings"

from django.core.wsgi import get_wsgi_application

application = get_wsgi_application()
```

5. В **Static files** свяжи `/static/` с абсолютной папкой `STATIC_ROOT`. Если есть публичные загружаемые файлы, настрой раздачу медиа.
6. Нажми **Reload**, открой сайт по HTTPS и проверь страницы, формы, CSS и медиа. Наполни БД 10–15 демонстрационными записями. При ошибке открой **Error log** и проверь пути WSGI и `ALLOWED_HOSTS`.

[Источник в Ulearn](https://ulearn.me/course/python-rtf-learning/Rekomendatsii_po_deployu_66678d5d-2855-4251-9fd3-7966105db31d)
