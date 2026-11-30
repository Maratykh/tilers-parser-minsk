from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from src.adapters.base import BaseAdapter
from src.config import Settings
from src.models import ContactRecord
from src.normalizer import enrich_and_normalize_record, is_minsk_or_region

_KUFAR_SEARCH_ENDPOINTS = (
    "https://api.kufar.by/search-api/v2/search/rendered-paginated",
    "https://cre-api.kufar.by/ads-search/v1/engine/v1/search/rendered-paginated",
)

_VACANCY_KEYWORDS = (
    "требуется",
    "требуются",
    "вакансия",
    "ищем сотрудника",
    "приглашаем на работу",
    "на постоянную работу",
)


def _matches_query(text: str, query: str) -> bool:
    """Flexible keyword check supporting any niche entered by the user."""
    words = [w.strip().lower() for w in re.split(r"\s+", query) if len(w.strip()) >= 3]
    if not words:
        return True
    stems = [w[:5] if len(w) >= 6 else w for w in words]
    return any(stem in text for stem in stems)


class KufarAdapter(BaseAdapter):
    """Kufar.by Services adapter using public search JSON API with HTML __NEXT_DATA__ fallback."""

    source_name = "kufar"

    def __init__(self, settings: Settings, logger: logging.Logger | None = None) -> None:
        super().__init__(settings, logger)

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=3,
            backoff_factor=1.0,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                "Origin": "https://www.kufar.by",
                "Referer": "https://www.kufar.by/",
            }
        )
        if self.settings.proxy_url:
            session.proxies.update({"http": self.settings.proxy_url, "https": self.settings.proxy_url})
        return session

    def _fetch_ads_api(self, session: requests.Session, query: str, rgn: int, size: int = 30) -> list[dict[str, Any]]:
        params = {
            "query": query,
            "lang": "ru",
            "size": str(size),
            "rgn": str(rgn),
            "sort": "lst.d",
        }
        for endpoint in _KUFAR_SEARCH_ENDPOINTS:
            try:
                resp = session.get(endpoint, params=params, timeout=15)
                if resp.status_code == 200:
                    data = resp.json()
                    ads = data.get("ads") or []
                    if isinstance(ads, list):
                        return ads
            except Exception as exc:
                self.logger.debug("Kufar API %s ошибка: %s", endpoint, exc)
        return []

    def _fetch_ads_html_fallback(self, session: requests.Session, query: str) -> list[dict[str, Any]]:
        url = f"https://www.kufar.by/l/r~minsk/uslugi?query={quote(query)}"
        try:
            resp = session.get(url, timeout=15)
            if resp.status_code != 200:
                return []
            m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.DOTALL)
            if not m:
                return []
            payload = json.loads(m.group(1))
            props = payload.get("props", {}).get("initialState", {})
            listing = props.get("listing", {})
            ads = listing.get("ads") or []
            return ads if isinstance(ads, list) else []
        except Exception as exc:
            self.logger.debug("Kufar HTML fallback ошибка: %s", exc)
            return []

    def _fetch_item_details(self, session: requests.Session, ad_id: str | int) -> tuple[str, list[str]]:
        """Try to fetch full description and phone from Kufar item endpoints."""
        body_text = ""
        phones: list[str] = []
        try:
            resp = session.get(
                f"https://api.kufar.by/search-api/v2/item/{ad_id}/rendered",
                params={"lang": "ru"},
                timeout=12,
            )
            if resp.status_code == 200:
                data = resp.json()
                result = data.get("result") or data
                body_text = result.get("body") or result.get("body_short") or ""
                phone = result.get("phone") or ""
                if phone:
                    phones.append(str(phone))
                account = result.get("account_parameters") or []
                for p in account:
                    if isinstance(p, dict) and p.get("p") == "phone" and p.get("v"):
                        phones.append(str(p["v"]))
        except Exception:
            pass
        return body_text, phones

    @staticmethod
    def _extract_param(params_list: Any, key: str) -> str:
        if not isinstance(params_list, list):
            return ""
        for item in params_list:
            if isinstance(item, dict) and item.get("p") == key:
                val = item.get("vl") or item.get("v") or ""
                if isinstance(val, list):
                    return ", ".join(str(x) for x in val)
                return str(val)
        return ""

    def collect(
        self,
        queries: list[str],
        limit: int | None = None,
        seen_urls: set[str] | None = None,
        on_record: Callable[[ContactRecord], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[ContactRecord]:
        seen_urls = seen_urls or set()
        session = self._build_session()
        records: list[ContactRecord] = []
        seen_ad_ids: set[str] = set()
        seen_accounts: set[str] = set()

        # rgn=7 (Minsk), rgn=5 (Minsk Region)
        regions = (7, 5)
        per_query_size = min(40, max(15, limit or 30))

        for query in queries:
            if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                break
            for rgn in regions:
                if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                    break
                self.logger.info("Поиск Kufar: '%s' (rgn=%s) ...", query, rgn)
                ads = self._fetch_ads_api(session, query=query, rgn=rgn, size=per_query_size)
                if not ads and rgn == 7:
                    ads = self._fetch_ads_html_fallback(session, query=query)

                for ad in ads:
                    if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                        break
                    ad_id = str(ad.get("ad_id") or "")
                    if not ad_id or ad_id in seen_ad_ids:
                        continue
                    seen_ad_ids.add(ad_id)

                    ad_link = ad.get("ad_link") or f"https://www.kufar.by/item/{ad_id}"
                    account_id = str(ad.get("account_id") or "").strip()
                    seller_url = f"https://www.kufar.by/user/{account_id}" if account_id else ""
                    if ad_link in seen_urls or (seller_url and seller_url in seen_urls):
                        continue
                    if account_id and account_id in seen_accounts:
                        continue
                    if account_id:
                        seen_accounts.add(account_id)

                    subject = str(ad.get("subject") or "").strip()
                    body_short = str(ad.get("body_short") or ad.get("body") or "").strip()
                    ad_params = ad.get("ad_parameters") or []
                    acc_params = ad.get("account_parameters") or []

                    region_str = (
                        self._extract_param(ad_params, "region")
                        or self._extract_param(ad_params, "area")
                        or self._extract_param(acc_params, "company_address")
                    )
                    if not region_str:
                        region_str = "Минск" if rgn == 7 else "Минская область"

                    author_name = self._extract_param(acc_params, "name") or subject
                    vat_number = self._extract_param(acc_params, "vat_number")
                    is_company = bool(ad.get("company_ad")) or bool(vat_number)

                    price_raw = ad.get("price_byn")
                    price_str = ""
                    if isinstance(price_raw, (int, float)) and price_raw > 0:
                        price_str = f"{price_raw / 100:.0f} BYN"

                    paid_services = ad.get("paid_services") or {}
                    is_promoted = bool(
                        isinstance(paid_services, dict)
                        and any(paid_services.values())
                    )

                    self.polite_sleep(multiplier=0.5)
                    full_body, extra_phones = self._fetch_item_details(session, ad_id)
                    description = full_body or body_short or subject
                    combined_text = f"{subject} {description}".lower()

                    if not _matches_query(combined_text, query):
                        continue
                    if any(vk in combined_text for vk in _VACANCY_KEYWORDS):
                        continue
                    if not is_minsk_or_region(region_str, description):
                        continue

                    full_desc = f"{subject}. {description}".strip(". ")
                    if vat_number:
                        full_desc = f"{full_desc} (УНП: {vat_number})"
                    if is_promoted:
                        full_desc = f"[Продвигается на Куфаре] {full_desc}"

                    all_urls = [ad_link]
                    if seller_url:
                        all_urls.append(seller_url)

                    rec = ContactRecord(
                        name=author_name,
                        entity_type="компания" if is_company else "частник",
                        sources=[self.source_name],
                        phone_primary=extra_phones[0] if extra_phones else "",
                        phones_extra=extra_phones[1:] if len(extra_phones) > 1 else [],
                        region=region_str,
                        description=full_desc,
                        price=price_str,
                        source_url=ad_link,
                        all_source_urls=all_urls,
                    )
                    norm_rec = enrich_and_normalize_record(rec)
                    records.append(norm_rec)
                    if on_record is not None:
                        on_record(norm_rec)

                self.polite_sleep(multiplier=0.8)

        return records
