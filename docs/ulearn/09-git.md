# Рекомендации по работе с Git

Создай `.gitignore` рядом с `manage.py`. Базовый набор правил из курса:

```gitignore
__pycache__/
*.py[cod]
*$py.class
*.log
local_settings.py
db.sqlite3
db.sqlite3-journal
venv/
env/
.env
.venv/
.idea/
.vscode/
*.swp
.DS_Store
```

Фиксируй зависимости в `requirements.txt`, например через `pip freeze > requirements.txt` из окружения проекта. Базу создавай миграциями. Ключ Django, пароли и токены загружай из переменных окружения или локального `.env`, исключённого из Git.

Делай регулярные коммиты по завершённым изменениям. Примеры сообщений: `Add training session model`, `Validate workout form inputs`, `Document local setup`.

Если лишний файл уже отслеживается, добавь правило в `.gitignore` и убери конкретный путь из индекса через `git rm --cached -- db.sqlite3` или `git rm -r --cached -- venv/`. Затем проверь `git status` и закоммить изменение. Если в публичную историю попал секрет, отзови и замени его.

[Источник в Ulearn](https://ulearn.me/course/python-rtf-learning/Rekomendatsii_po_rabote_s_Git_1f9865ae-4fd6-4723-8d22-334f394cc817)
