# Парсер плиточников (Минск и Минская область)

Модульный CLI-парсер мастеров-плиточников и ремонтных бригад из трёх источников:
- **Яндекс Карты** (Playwright, поддержка `--no-headless` для ручного прохождения SmartCaptcha, fallback-селекторы)
- **Куфар (Услуги)** (JSON API + извлечение телефонов и описаний)
- **Instagram** (`instagrapi`, отдельный тестовый аккаунт из `.env`, сохранение `session.json`, случайные паузы, прокси)

Все найденные контакты нормализуются (белорусские номера приводятся к `+375XXXXXXXXX`, извлекаются Telegram/Viber/WhatsApp/сайт), фильтруются по Минску и Минской области, **отсеиваются компании и мастера с собственным сайтом** (по умолчанию включён флаг `--only-without-website`; чтобы включить всех, передайте `--include-with-website`), дедуплицируются между источниками и выгружаются в `CSV (UTF-8)` и `Excel (.xlsx)`.

## Установка

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

## Настройка `.env`

Скопируйте `.env.example` в `.env`:

```powershell
copy .env.example .env
```

Для работы с Instagram укажите в `.env` логин и пароль **отдельного тестового аккаунта** (`IG_USERNAME`, `IG_PASSWORD`) и при необходимости `PROXY_URL`.

## Запуск

Тестовый прогон (по 5 записей с каждого доступного источника):

```powershell
python main.py --sources kufar,yandex --limit 5 --no-headless
```

Запуск всех трёх источников (если заполнен Instagram в `.env`):

```powershell
python main.py --sources yandex,kufar,instagram --no-headless
```

Дозагрузка без повторного парсинга уже собранных ссылок (`--resume`):

```powershell
python main.py --sources yandex,kufar,instagram --resume
```

Результаты сохраняются в `data/output/tilers_minsk.csv` и `data/output/tilers_minsk.xlsx`, а промежуточные чекпоинты — в `data/checkpoints/records.jsonl`.
