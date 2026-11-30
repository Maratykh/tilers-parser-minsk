from __future__ import annotations

import logging
from typing import Callable
from urllib.parse import quote

from src.adapters.base import BaseAdapter
from src.config import Settings
from src.models import ContactRecord
from src.normalizer import enrich_and_normalize_record, is_minsk_or_region, is_social_or_directory_url


class TwoGisAdapter(BaseAdapter):
    """2GIS Minsk adapter using Playwright (supports 2gis.by with 2gis.ru fallback)."""

    source_name = "2gis"

    def __init__(self, settings: Settings, logger: logging.Logger | None = None) -> None:
        super().__init__(settings, logger)

    def _collect_firm_urls(self, page, query: str, max_urls: int) -> list[str]:
        opened = False
        base_domain = "https://2gis.by"
        for domain in ("https://2gis.by", "https://2gis.ru"):
            search_url = f"{domain}/minsk/search/{quote(query)}"
            self.logger.info("Открытие 2ГИС: %s", search_url)
            try:
                page.goto(search_url, wait_until="domcontentloaded", timeout=18000)
                page.wait_for_timeout(2000)
                opened = True
                base_domain = domain
                break
            except Exception as exc:
                self.logger.warning("2ГИС %s недоступен (%s), пробуем резервный домен...", domain, exc)

        if not opened:
            raise RuntimeError(
                "2ГИС недоступен с текущего IP/VPN (таймаут). Отключите VPN или укажите PROXY_URL в .env."
            )

        urls: list[str] = []
        seen: set[str] = set()
        for _ in range(max(4, max_urls // 4)):
            for link in page.locator('a[href*="/firm/"]').all():
                try:
                    href = (link.get_attribute("href") or "").split("?")[0]
                    if "/firm/" not in href:
                        continue
                    full_url = href if href.startswith("http") else f"{base_domain}{href}"
                    if full_url not in seen:
                        seen.add(full_url)
                        urls.append(full_url)
                        if len(urls) >= max_urls:
                            return urls
                except Exception:
                    continue
            try:
                page.mouse.wheel(0, 800)
            except Exception:
                pass
            page.wait_for_timeout(1000)

        return urls[:max_urls]

    def _parse_firm_card(self, page, firm_url: str) -> ContactRecord | None:
        page.goto(firm_url, wait_until="domcontentloaded", timeout=20000)
        self.polite_sleep(multiplier=0.7)

        name = ""
        try:
            h1 = page.locator("h1").first
            if h1.count() > 0:
                name = " ".join(h1.inner_text(timeout=1500).split())
        except Exception:
            pass
        if not name:
            return None

        # Reveal phone button if present
        for sel in ("button:has-text('Показать телефон')", "button:has-text('Показать номер')"):
            try:
                btn = page.locator(sel).first
                if btn.count() > 0 and btn.is_visible(timeout=800):
                    btn.click(timeout=1500)
                    page.wait_for_timeout(500)
                    break
            except Exception:
                continue

        phones: list[str] = []
        for el in page.locator('a[href^="tel:"]').all():
            try:
                raw = (el.get_attribute("href") or "").replace("tel:", "").strip() or el.inner_text().strip()
                if raw and raw not in phones:
                    phones.append(raw)
            except Exception:
                continue

        website = ""
        social_links: list[str] = []
        for el in page.locator('a[href^="http"]').all():
            try:
                href = (el.get_attribute("href") or "").strip()
                if not href or "2gis." in href.lower():
                    continue
                if is_social_or_directory_url(href):
                    social_links.append(href)
                elif not website:
                    website = href
            except Exception:
                continue

        body_txt = ""
        try:
            body_txt = " ".join(page.locator("body").inner_text(timeout=1500).split())[:600]
        except Exception:
            pass

        if not is_minsk_or_region("Минск", f"{name} {body_txt}"):
            return None

        is_company = any(w in name.lower() for w in ("ооо", "чуп", "одо", "зао", "ип ", "студия", "компания", "строй", "ремонт"))
        rec = ContactRecord(
            name=name,
            entity_type="компания" if is_company else "неизвестно",
            sources=[self.source_name],
            phone_primary=phones[0] if phones else "",
            phones_extra=phones[1:] if len(phones) > 1 else [],
            website=website,
            region="Минск",
            description=" | ".join([body_txt[:350], *social_links]).strip(" |"),
            source_url=firm_url,
        )
        return enrich_and_normalize_record(rec)

    def collect(
        self,
        queries: list[str],
        limit: int | None = None,
        seen_urls: set[str] | None = None,
        on_record: Callable[[ContactRecord], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[ContactRecord]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Пакет playwright не установлен.") from exc

        seen_urls = seen_urls or set()
        records: list[ContactRecord] = []
        visited: set[str] = set()

        launch_kwargs: dict = {"headless": self.settings.headless}
        if self.settings.proxy_url:
            launch_kwargs["proxy"] = {"server": self.settings.proxy_url}

        with sync_playwright() as pw:
            browser = pw.chromium.launch(**launch_kwargs)
            context = browser.new_context(
                locale="ru-RU",
                viewport={"width": 1366, "height": 900},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            page = context.new_page()
            try:
                per_query_max = max(5, limit or 20)
                for query in queries:
                    if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                        break
                    firm_urls = self._collect_firm_urls(page, query=query, max_urls=per_query_max)
                    for url in firm_urls:
                        if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                            break
                        if url in visited or url in seen_urls:
                            continue
                        visited.add(url)
                        try:
                            rec = self._parse_firm_card(page, url)
                            if rec is not None:
                                records.append(rec)
                                if on_record is not None:
                                    on_record(rec)
                        except Exception as exc:
                            self.logger.warning("Ошибка карточки 2ГИС %s: %s", url, exc)
            finally:
                browser.close()

        return records
