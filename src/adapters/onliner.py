from __future__ import annotations

import logging
import re
from typing import Callable
from urllib.parse import quote

from src.adapters.base import BaseAdapter
from src.config import Settings
from src.models import ContactRecord
from src.normalizer import enrich_and_normalize_record, is_minsk_or_region, is_social_or_directory_url

_ONLINER_SYSTEM_HOSTS = (
    "onliner.by",
    "play.google.com",
    "itunes.apple.com",
    "apps.apple.com",
    "docs.google.com",
)
_ONLINER_SYSTEM_SOCIALS = ("onlinerby", "onlinereasy", "RH9nPH0rIHI4Y2Uy")


class OnlinerAdapter(BaseAdapter):
    """Onliner Services (s.onliner.by) adapter using Playwright."""

    source_name = "onliner"

    def __init__(self, settings: Settings, logger: logging.Logger | None = None) -> None:
        super().__init__(settings, logger)

    def _collect_profile_urls(self, page, query: str, max_urls: int) -> list[str]:
        search_url = f"https://s.onliner.by/profiles?query={quote(query)}"
        self.logger.info("Открытие Услуг Onliner: %s", search_url)
        page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
        self.polite_sleep(multiplier=0.7)

        urls: list[str] = []
        seen: set[str] = set()

        for _ in range(max(2, max_urls // 15)):
            for link in page.locator('a[href*="/profiles/"]').all():
                try:
                    href = (link.get_attribute("href") or "").split("?")[0]
                    if not re.search(r"/profiles/\d+$", href):
                        continue
                    full_url = href if href.startswith("http") else f"https://s.onliner.by{href}"
                    if full_url not in seen:
                        seen.add(full_url)
                        urls.append(full_url)
                        if len(urls) >= max_urls:
                            return urls
                except Exception:
                    continue

            # Try clicking "Показать ещё" if present
            try:
                more_btn = page.locator("button:has-text('Показать'), a:has-text('Показать')").first
                if more_btn.count() > 0 and more_btn.is_visible(timeout=800):
                    more_btn.click(timeout=1500)
                    page.wait_for_timeout(1200)
                else:
                    break
            except Exception:
                break

        return urls[:max_urls]

    def _parse_profile(self, page, profile_url: str) -> ContactRecord | None:
        page.goto(profile_url, wait_until="domcontentloaded", timeout=25000)
        self.polite_sleep(multiplier=0.6)

        name = ""
        for sel in (".service-header__title", "h1"):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    txt = " ".join(loc.inner_text(timeout=1500).split())
                    if txt:
                        name = txt
                        break
            except Exception:
                continue
        if not name:
            return None

        rating_orders = ""
        try:
            rev_el = page.locator('[class*="review"]').nth(2)
            if rev_el.count() > 0:
                rating_orders = " ".join(rev_el.inner_text(timeout=1000).split())
        except Exception:
            pass
        if not rating_orders:
            try:
                for el in page.locator('[class*="review"]').all():
                    t = " ".join(el.inner_text(timeout=800).split())
                    if "заказ" in t.lower() or "отзыв" in t.lower():
                        rating_orders = t[:80]
                        break
            except Exception:
                pass

        body_text = ""
        try:
            body_text = " ".join(page.locator("body").inner_text(timeout=2000).split())
        except Exception:
            pass

        # Slice relevant profile section after the contractor's name
        idx = body_text.find(name)
        profile_section = body_text[idx:] if idx != -1 else body_text
        for stop_word in ("Отзывы заказчиков", "Оказываемые услуги", "Похожие исполнители"):
            s_idx = profile_section.find(stop_word)
            if s_idx > 120:
                # Keep services header briefly, trim long footer
                if stop_word == "Оказываемые услуги":
                    profile_section = profile_section[: s_idx + 260]
                else:
                    profile_section = profile_section[:s_idx]
                break
        profile_section = profile_section.replace(
            "Контакты исполнителя видны только его заказчикам. Если вы заинтересованы в услугах этого исполнителя — предложите ему заказ.",
            "",
        ).strip()

        region = "Минск"
        reg_m = re.search(r"Работаю в\s+([^.]+)", profile_section)
        if reg_m:
            region = reg_m.group(1).strip()[:100]

        if not is_minsk_or_region(region, profile_section):
            return None

        # Check links inside main profile content (ignoring Onliner footer links)
        website = ""
        extra_links: list[str] = []
        try:
            for el in page.locator('a[href^="http"]').all():
                href = (el.get_attribute("href") or "").strip()
                if not href:
                    continue
                if any(h in href.lower() for h in _ONLINER_SYSTEM_HOSTS):
                    continue
                if any(s in href for s in _ONLINER_SYSTEM_SOCIALS):
                    continue
                if is_social_or_directory_url(href):
                    extra_links.append(href)
                elif not website:
                    website = href
        except Exception:
            pass

        combined_desc = " ".join([profile_section, *extra_links]).strip()
        low = f"{name} {combined_desc}".lower()
        is_company = any(w in low for w in ("ип ", "ооо", "чуп", "одо", "зао", "бригада", "студия", "компания", "команда"))

        rec = ContactRecord(
            name=name,
            entity_type="компания" if is_company else "частник",
            sources=[self.source_name],
            website=website,
            region=region,
            description=combined_desc[:700],
            rating_or_followers=rating_orders,
            source_url=profile_url,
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
                    urls = self._collect_profile_urls(page, query=query, max_urls=per_query_max)
                    for url in urls:
                        if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                            break
                        if url in visited or url in seen_urls:
                            continue
                        visited.add(url)
                        try:
                            rec = self._parse_profile(page, url)
                            if rec is not None:
                                records.append(rec)
                                if on_record is not None:
                                    on_record(rec)
                        except Exception as exc:
                            self.logger.warning("Ошибка профиля Onliner %s: %s", url, exc)
            finally:
                browser.close()

        return records
