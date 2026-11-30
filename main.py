from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from src.adapters import InstagramAdapter, KufarAdapter, OnlinerAdapter, TwoGisAdapter, YandexMapsAdapter
from src.config import SEARCH_QUERIES, Settings
from src.deduplicator import (
    append_checkpoint,
    deduplicate_records,
    get_processed_urls,
    load_checkpoint,
    save_checkpoint_full,
)
from src.exporter import export_records
from src.models import ContactRecord
from src.normalizer import filter_without_website

app = typer.Typer(add_completion=False, help="Парсер плиточников Минска и Минской области (Яндекс Карты + Куфар + Instagram)")
console = Console()


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


@app.command()
def run(
    sources: str = typer.Option(
        "yandex,kufar,instagram",
        "--sources",
        "-s",
        help="Источники через запятую: yandex, kufar, instagram",
    ),
    limit: Optional[int] = typer.Option(
        None,
        "--limit",
        "-l",
        help="Максимум записей с каждого источника (удобно для тестового прогона, например --limit 5)",
    ),
    headless: Optional[bool] = typer.Option(
        None,
        "--headless/--no-headless",
        help="Запуск браузера в скрытом режиме (по умолчанию берётся из .env)",
    ),
    resume: bool = typer.Option(
        False,
        "--resume",
        "-r",
        help="Режим дозагрузки: пропустить уже собранные ссылки из чекпоинта",
    ),
    proxy: Optional[str] = typer.Option(
        None,
        "--proxy",
        help="Переопределить PROXY_URL из .env (например http://user:pass@host:port)",
    ),
    output_name: str = typer.Option(
        "tilers_minsk",
        "--output",
        "-o",
        help="Базовое имя выходных файлов (.csv и .xlsx)",
    ),
    only_without_website: bool = typer.Option(
        True,
        "--only-without-website/--include-with-website",
        help="Оставлять только мастеров и компании без собственного сайта (по умолчанию включено)",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Подробное логирование"),
) -> None:
    _setup_logging(verbose=verbose)
    logger = logging.getLogger("cli")

    settings = Settings()
    if headless is not None:
        settings.headless = headless
    if proxy is not None:
        settings.proxy_url = proxy.strip()
    settings.ensure_dirs()

    selected = [s.strip().lower() for s in sources.split(",") if s.strip()]
    valid_sources = {"yandex", "kufar", "instagram", "onliner", "2gis"}
    unknown = [s for s in selected if s not in valid_sources]
    if unknown:
        console.print(f"[red]Неизвестные источники: {', '.join(unknown)}. Доступны: {', '.join(sorted(valid_sources))}[/red]")
        raise typer.Exit(code=2)

    checkpoint_file = settings.checkpoints_dir / "records.jsonl"
    existing_records: list[ContactRecord] = []
    seen_urls: set[str] = set()
    if resume:
        existing_records = load_checkpoint(checkpoint_file)
        for rec in existing_records:
            rec.is_new = False
        seen_urls = get_processed_urls(existing_records)
        logger.info("Режим --resume: загружено %d записей из чекпоинта (%d URL в кэше)", len(existing_records), len(seen_urls))

    adapter_map = {
        "kufar": KufarAdapter(settings),
        "yandex": YandexMapsAdapter(settings),
        "instagram": InstagramAdapter(settings),
        "onliner": OnlinerAdapter(settings),
        "2gis": TwoGisAdapter(settings),
    }

    collected_by_source: dict[str, int] = {}
    new_records: list[ContactRecord] = []
    errors_by_source: dict[str, str] = {}

    for src_key in selected:
        adapter = adapter_map[src_key]
        console.rule(f"[bold cyan]Сбор: {src_key}[/bold cyan]")
        try:
            def _on_cli_record(rec: ContactRecord) -> None:
                append_checkpoint(checkpoint_file, [rec])
                if rec.source_url:
                    seen_urls.add(rec.source_url)

            items = adapter.collect(
                queries=SEARCH_QUERIES,
                limit=limit,
                seen_urls=seen_urls,
                on_record=_on_cli_record,
            )
            collected_by_source[src_key] = len(items)
            new_records.extend(items)
            logger.info("Источник '%s': собрано %d записей (чекпоинт обновлён)", src_key, len(items))
        except Exception as exc:
            errors_by_source[src_key] = str(exc)
            collected_by_source[src_key] = 0
            logger.error("Источник '%s' завершился с ошибкой (продолжаем остальные): %s", src_key, exc)

    combined = [*existing_records, *new_records]
    deduped, merged_count = deduplicate_records(combined)
    save_checkpoint_full(checkpoint_file, deduped)

    excluded_with_site = 0
    export_list = deduped
    if only_without_website:
        export_list, excluded_with_site = filter_without_website(deduped)

    csv_path, xlsx_path = export_records(export_list, settings.output_dir, base_name=output_name)

    table = Table(title="Сводка прогона парсера плиточников (Минск и Минская обл.)")
    table.add_column("Параметр", style="cyan")
    table.add_column("Значение", style="green")

    for src_key in selected:
        status = f"{collected_by_source.get(src_key, 0)} записей"
        if src_key in errors_by_source:
            status += f" (ошибка: {errors_by_source[src_key]})"
        table.add_row(f"Источник: {src_key}", status)

    table.add_row("Всего записей до дедупликации", str(len(combined)))
    table.add_row("Склеено дублей", str(merged_count))
    if only_without_website:
        table.add_row("Отфильтровано (есть сайт)", str(excluded_with_site))
    table.add_row("Итого уникальных контактов", str(len(export_list)))
    table.add_row("HTML отчёт (в браузере)", str(csv_path.with_suffix(".html")))
    table.add_row("CSV файл", str(csv_path))
    table.add_row("Excel файл", str(xlsx_path))
    console.print(table)


if __name__ == "__main__":
    app()
