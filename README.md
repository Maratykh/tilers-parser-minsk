# Парсер плиточников (Минск и Минская область)

Модульный CLI-инструмент на Python для сбора B2B-базы мастеров-плиточников и ремонтных бригад из трёх источников:
- **Яндекс Карты** — парсинг карточек организаций через Playwright (раскрытие телефонов, сбор адресов, соцсетей, рейтинга; поддержка `--no-headless` для ручного прохождения SmartCaptcha).
- **Куфар (Услуги)** — сбор объявлений по Минску и Минской области (`rgn=7`, `rgn=5`) через публичный JSON API с `Retry`-сессией и HTML fallback (`__NEXT_DATA__`).
- **Instagram** — поиск по профильным хештегам Минска и парсинг bio через `instagrapi` с сохранением сессии (`ig_session.json`), случайными паузами и поддержкой прокси.

### Ключевые возможности
- **Фильтр «без сайта» (включён по умолчанию):** отсеивает компании и мастеров, у которых указан собственный сайт (ссылки на соцсети и мессенджеры вроде `t.me`, `instagram.com`, `vk.com`, `wa.me`, `viber.com` сайтом не считаются).
- **Нормализация контактов:** приведение белорусских телефонов к единому формату `+375XXXXXXXXX`, извлечение Telegram, Instagram, Viber/WhatsApp и сайтов из описаний.
- **Геофильтрация:** отбор только по Минску и Минской области с отсевом других регионов.
- **Дедупликация и чекпоинты:** склейка совпадений между площадками по телефону, нику Instagram или названию + ссылке, сохранение прогресса в `data/checkpoints/records.jsonl` и поддержка дозагрузки `--resume`.
- **Экспорт:** готовые таблицы `CSV (UTF-8-SIG)` и `Excel (.xlsx)` с автошириной колонок, шапкой и автофильтрами.

---

## Структура проекта

```text
├── main.py                        # Единая CLI-точка запуска (Typer + Rich)
├── requirements.txt               # Зависимости Python
├── .env.example                   # Шаблон переменных окружения
├── src/
│   ├── config.py                  # Поисковые запросы, хештеги, гео-словари, Settings
│   ├── models.py                  # Pydantic-модель ContactRecord и маппинг колонок
│   ├── normalizer.py              # Нормализация телефонов (+375...), мессенджеров и фильтр сайтов
│   ├── deduplicator.py            # Склейка дублей и работа с JSONL-чекпоинтами
│   ├── exporter.py                # Выгрузка в .csv и .xlsx
│   └── adapters/
│       ├── base.py                # Базовый адаптер с вежливыми паузами
│       ├── yandex_maps.py         # Адаптер Яндекс Карт (Playwright)
│       ├── kufar.py               # Адаптер Куфара (JSON API + HTML fallback)
│       └── instagram.py           # Адаптер Instagram (instagrapi)
└── tests/
    └── test_normalizer_dedup.py   # Модульные тесты нормализации, фильтрации и дедупликации
```

---

## Пошаговый гайд по установке и запуску

### 1. Требования
- Python **3.10+** (проверено на Python 3.12)
- Git (для клонирования)

### 2. Клонирование и установка зависимостей

**Windows (PowerShell):**
```powershell
git clone https://github.com/Maratykh/tilers-parser-minsk.git
cd tilers-parser-minsk

python -m venv .venv
.venv\Scripts\Activate.ps1

pip install -r requirements.txt
playwright install chromium
```

**Linux / macOS:**
```bash
git clone https://github.com/Maratykh/tilers-parser-minsk.git
cd tilers-parser-minsk

python3 -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

> **Примечание:** команда `playwright install chromium` нужна для работы адаптера Яндекс Карт. Если вы планируете парсить только Куфар (`--sources kufar`), этот шаг можно пропустить.

### 3. Настройка `.env`

Скопируйте шаблон конфигурации:
```powershell
copy .env.example .env
```
*(на Linux/macOS: `cp .env.example .env`)*

При необходимости откройте `.env` и заполните параметры:
```env
# Только для --sources instagram (используйте отдельный тестовый аккаунт!)
IG_USERNAME=
IG_PASSWORD=
IG_SESSION_FILE=data/ig_session.json

# Опциональный прокси (HTTP или SOCKS5)
PROXY_URL=

# Настройки по умолчанию
HEADLESS=false
REQUEST_DELAY_MIN=2.0
REQUEST_DELAY_MAX=5.0
```
- Для **Яндекс Карт** и **Куфара** учётные данные в `.env` не требуются.
- Для **Instagram** рекомендуется указывать отдельный тестовый аккаунт, а не основной профиль. После первого входа сессия сохранится в `data/ig_session.json`.

### 4. Примеры запуска

**Быстрый тестовый прогон по Куфару (5 записей):**
```powershell
python main.py --sources kufar --limit 5
```

**Сбор с Яндекс Карт и Куфара в видимом окне браузера (удобно, если Яндекс покажет SmartCaptcha):**
```powershell
python main.py --sources yandex,kufar --limit 20 --no-headless
```

**Полный сбор со всех трёх площадок:**
```powershell
python main.py --sources yandex,kufar,instagram --no-headless
```

**Дозагрузка новых контактов без повторного парсинга уже собранных ссылок (`--resume`):**
```powershell
python main.py --sources yandex,kufar,instagram --resume
```

**Если нужно выгрузить вообще всех (включая компании с сайтом):**
```powershell
python main.py --sources yandex,kufar --include-with-website
```

---

## Все параметры CLI (`main.py`)

| Флаг | Короткий | По умолчанию | Описание |
| --- | --- | --- | --- |
| `--sources` | `-s` | `yandex,kufar,instagram` | Источники через запятую (`yandex`, `kufar`, `instagram`) |
| `--limit` | `-l` | без лимита | Максимум записей с каждого источника |
| `--headless / --no-headless` | — | из `.env` (`false`) | Скрытый или видимый режим браузера Playwright |
| `--resume` | `-r` | `false` | Пропустить URL, уже сохранённые в чекпоинте |
| `--proxy` | — | из `.env` | Переопределить прокси (`http://user:pass@host:port`) |
| `--output` | `-o` | `tilers_minsk` | Базовое имя итоговых файлов `.csv` и `.xlsx` |
| `--only-without-website / --include-with-website` | — | `true` | Оставлять только контакты без собственного сайта |
| `--verbose` | `-v` | `false` | Подробное отладочное логирование |

---

## Где искать результаты

После завершения прогона скрипт выводит в консоль сводную таблицу и сохраняет файлы:
- `data/output/<output>.csv` — таблица в кодировке UTF-8-SIG (открывается в Excel без проблем с кириллицей)
- `data/output/<output>.xlsx` — форматированный Excel-файл с фильтрами
- `data/checkpoints/records.jsonl` — промежуточный чекпоинт для `--resume`

### Колонки выгрузки
`Имя / Бригада`, `Тип`, `Источники`, `Основной телефон`, `Доп. телефоны`, `Instagram`, `Telegram`, `Viber / WhatsApp`, `Сайт`, `Регион / Район`, `Описание / Bio`, `Цена`, `Рейтинг / Подписчики`, `Ссылка`, `Все ссылки`, `Дата сбора`, `Статус`.

---

## Запуск тестов

```powershell
python -c "import tests.test_normalizer_dedup as t, tempfile; from pathlib import Path; t.test_normalize_phone_variants(); t.test_minsk_region_filter(); t.test_deduplication_merges_sources(); t.test_filter_without_website_and_social_urls(); t.test_checkpoint_and_export(Path(tempfile.mkdtemp())); print('ALL UNIT TESTS PASSED')"
```

---

## Частые проблемы

- **`Executable doesn't exist` при запуске `yandex`:** выполните `playwright install chromium`.
- **SmartCaptcha на Яндекс Картах:** запускайте с флагом `--no-headless` — скрипт подождёт до 60 секунд, пока вы решите капчу в окне браузера, и продолжит сбор.
- **Ошибки входа в Instagram:** проверьте `IG_USERNAME` / `IG_PASSWORD` в `.env`, используйте отдельный тестовый аккаунт и при необходимости задайте `PROXY_URL`.
