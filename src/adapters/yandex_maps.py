from __future__ import annotations

import logging
import time
from typing import Callable
from urllib.parse import quote

from src.adapters.base import BaseAdapter
from src.config import Settings
from src.models import ContactRecord
from src.normalizer import enrich_and_normalize_record, is_minsk_or_region, is_social_or_directory_url


class YandexMapsAdapter(BaseAdapter):
    """Yandex Maps adapter using Playwright with SmartCaptcha pause and website extraction."""

    source_name = "yandex_maps"

    def __init__(self, settings: Settings, logger: logging.Logger | None = None) -> None:
        super().__init__(settings, logger)

    def _handle_captcha_if_needed(self, page) -> bool:
        """Return True if page is clear (or captcha was solved), False if blocked."""
        url_low = page.url.lower()
        is_captcha = "showcaptcha" in url_low or page.locator(".CheckboxCaptcha, .SmartCaptcha").count() > 0
        if not is_captcha:
            return True

        if self.settings.headless:
            self.logger.warning("Обнаружена SmartCaptcha в headless-режиме. Запустите с --no-headless для ручного ввода.")
            return False

        self.logger.warning("Обнаружена SmartCaptcha! Решите капчу в открытом окне браузера (ожидание до 60 сек)...")
        deadline = time.time() + 60
        while time.time() < deadline:
            time.sleep(2)
            url_low = page.url.lower()
            if "showcaptcha" not in url_low and page.locator(".CheckboxCaptcha, .SmartCaptcha").count() == 0:
                self.logger.info("SmartCaptcha пройдена, продолжаем сбор.")
                return True
        self.logger.warning("Время ожидания SmartCaptcha истекло.")
        return False

    @staticmethod
    def _first_text(page, selectors: tuple[str, ...]) -> str:
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    txt = loc.inner_text(timeout=1500).strip()
                    if txt:
                        return txt
            except Exception:
                continue
        return ""

    def _collect_org_urls(self, page, query: str, max_urls: int) -> list[str]:
        search_url = f"https://yandex.by/maps/157/minsk/search/{quote(query + ' Минск')}/"
        self.logger.info("Открытие Яндекс Карт: %s", search_url)
        page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
        self.polite_sleep(multiplier=1.0)

        if not self._handle_captcha_if_needed(page):
            return []

        urls: list[str] = []
        seen: set[str] = set()
        scroll_attempts = 0
        max_scrolls = max(5, max_urls // 3)

        while len(urls) < max_urls and scroll_attempts < max_scrolls:
            links = page.locator('a[href*="/maps/org/"]').all()
            for link in links:
                try:
                    href = link.get_attribute("href") or ""
                    if "/maps/org/" not in href:
                        continue
                    clean_url = href.split("?")[0]
                    if clean_url.startswith("/"):
                        clean_url = f"https://yandex.by{clean_url}"
                    # Keep organization root URL (/maps/org/slug/id/)
                    parts = [p for p in clean_url.split("/") if p]
                    if "org" in parts:
                        org_idx = parts.index("org")
                        if len(parts) > org_idx + 2:
                            clean_url = f"https://yandex.by/maps/org/{parts[org_idx + 1]}/{parts[org_idx + 2]}/"
                    if clean_url not in seen:
                        seen.add(clean_url)
                        urls.append(clean_url)
                        if len(urls) >= max_urls:
                            break
                except Exception:
                    continue

            if len(urls) >= max_urls:
                break

            # Scroll results container
            try:
                container = page.locator(".scroll__container, .search-list-view__list").first
                if container.count() > 0:
                    container.evaluate("el => el.scrollBy(0, 900)")
                else:
                    page.mouse.wheel(0, 900)
            except Exception:
                pass
            time.sleep(1.2)
            scroll_attempts += 1

        return urls[:max_urls]

    def _parse_org_card(self, page, org_url: str) -> ContactRecord | None:
        page.goto(org_url, wait_until="domcontentloaded", timeout=25000)
        self.polite_sleep(multiplier=0.8)

        if not self._handle_captcha_if_needed(page):
            return None

        name = self._first_text(
            page,
            ("h1.orgpage-header-view__header", "h1.card-title-view__title", "h1"),
        )
        if not name:
            return None

        address = self._first_text(
            page,
            (
                ".business-contacts-view__address-link",
                "[itemprop='address']",
                ".orgpage-header-view__address",
            ),
        )

        # Reveal phone if hidden behind button
        for btn_sel in (
            ".orgpage-phones-view__more",
            "button:has-text('Показать телефон')",
            ".card-phones-view__more",
        ):
            try:
                btn = page.locator(btn_sel).first
                if btn.count() > 0 and btn.is_visible(timeout=1000):
                    btn.click(timeout=2000)
                    time.sleep(0.5)
                    break
            except Exception:
                continue

        phones: list[str] = []
        for phone_sel in (".orgpage-phones-view__phone-number", ".card-phones-view__phone-number", "a[href^='tel:']"):
            try:
                for el in page.locator(phone_sel).all():
                    txt = el.inner_text(timeout=1000).strip() or (el.get_attribute("href") or "").replace("tel:", "")
                    if txt and txt not in phones:
                        phones.append(txt)
            except Exception:
                continue

        # Website and social links
        website = ""
        social_links: list[str] = []
        for url_sel in (".business-urls-view__link", "a[itemprop='url']", ".orgpage-contacts-view__site a"):
            try:
                for el in page.locator(url_sel).all():
                    href = (el.get_attribute("href") or "").strip()
                    if not href:
                        continue
                    if is_social_or_directory_url(href):
                        social_links.append(href)
                    elif not website:
                        website = href
            except Exception:
                continue

        try:
            for el in page.locator(".business-contacts-view__social-links a").all():
                href = (el.get_attribute("href") or "").strip()
                if href:
                    social_links.append(href)
        except Exception:
            pass

        rating = self._first_text(page, (".business-rating-badge-view__rating-text",))
        reviews = self._first_text(page, (".business-header-rating-view__text",))
        rating_str = f"{rating} ({reviews})".strip() if rating else reviews

        category = self._first_text(page, (".business-categories-view__category", ".orgpage-header-view__categories"))
        desc_parts = [p for p in [category, address, *social_links] if p]
        description = " | ".join(desc_parts)

        if not is_minsk_or_region(address, f"{name} {description}"):
            return None

        is_company = any(
            w in name.lower() for w in ("ооо", "чуп", "одо", "зао", "ип ", "студия", "компания", "строй", "ремонт", "бригада")
        )
        rec = ContactRecord(
            name=name,
            entity_type="компания" if is_company else "неизвестно",
            sources=[self.source_name],
            phone_primary=phones[0] if phones else "",
            phones_extra=phones[1:] if len(phones) > 1 else [],
            website=website,
            region=address or "Минск",
            description=description,
            rating_or_followers=rating_str,
            source_url=org_url,
        )
        return enrich_and_normalize_record(rec)

    def collect(
        self,
        queries: list[str],
        limit: int | None = None,
        seen_urls: set[str] | None = None,
        on_record: Callable[[ContactRecord], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        skip_with_website: bool = False,
    ) -> list[ContactRecord]:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Пакет playwright не установлен. Выполните: pip install playwright") from exc

        seen_urls = seen_urls or set()
        records: list[ContactRecord] = []
        visited_orgs: set[str] = set()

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
                base_limit = limit or 20
                per_query_max = min(80, max(15, base_limit * 3)) if skip_with_website else max(5, base_limit)
                for query in queries:
                    if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                        break
                    org_urls = self._collect_org_urls(page, query=query, max_urls=per_query_max)
                    for org_url in org_urls:
                        if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                            break
                        if org_url in visited_orgs or org_url in seen_urls:
                            continue
                        visited_orgs.add(org_url)
                        try:
                            rec = self._parse_org_card(page, org_url)
                            if rec is not None:
                                if skip_with_website and (rec.website or "").strip():
                                    if on_record is not None:
                                        on_record(rec)
                                    continue
                                records.append(rec)
                                if on_record is not None:
                                    on_record(rec)
                        except Exception as exc:
                            self.logger.warning("Ошибка парсинга карточки %s: %s", org_url, exc)
            finally:
                browser.close()

        return records
