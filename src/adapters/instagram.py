from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Callable

from src.adapters.base import BaseAdapter
from src.config import INSTAGRAM_HASHTAGS, SEARCH_QUERIES, Settings
from src.models import ContactRecord
from src.normalizer import enrich_and_normalize_record, is_minsk_or_region, is_social_or_directory_url


def _build_relevance_stems(queries: list[str]) -> tuple[str, ...]:
    stems: list[str] = []
    for q in queries:
        for word in re.split(r"\s+", q.strip().lower()):
            if len(word) >= 3:
                stems.append(word[:5] if len(word) >= 6 else word)
    return tuple(dict.fromkeys(stems))


class InstagramAdapter(BaseAdapter):
    """Instagram adapter using instagrapi with test-account session persistence and proxy support."""

    source_name = "instagram"

    def __init__(self, settings: Settings, logger: logging.Logger | None = None) -> None:
        super().__init__(settings, logger)

    def _create_client(self):
        try:
            from instagrapi import Client
        except ImportError as exc:
            raise RuntimeError("Пакет instagrapi не установлен. Выполните: pip install instagrapi") from exc

        cl = Client()
        if self.settings.proxy_url:
            cl.set_proxy(self.settings.proxy_url)

        session_path: Path = self.settings.ig_session_file
        if session_path.exists():
            try:
                cl.load_settings(str(session_path))
                self.logger.info("Загружена сохранённая сессия Instagram из %s", session_path)
            except Exception as exc:
                self.logger.warning("Не удалось загрузить сессию %s: %s", session_path, exc)

        if not self.settings.ig_username or not self.settings.ig_password:
            raise RuntimeError(
                "Не заданы IG_USERNAME / IG_PASSWORD в .env. "
                "Для парсинга Instagram укажите данные отдельного тестового аккаунта."
            )

        cl.login(self.settings.ig_username, self.settings.ig_password)
        session_path.parent.mkdir(parents=True, exist_ok=True)
        cl.dump_settings(str(session_path))
        self.logger.info("Сессия Instagram сохранена в %s", session_path)
        return cl

    def collect(
        self,
        queries: list[str],
        limit: int | None = None,
        seen_urls: set[str] | None = None,
        on_record: Callable[[ContactRecord], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[ContactRecord]:
        seen_urls = seen_urls or set()
        hashtags = [re.sub(r"[^a-zа-яё0-9_]", "", q.lstrip("#").lower()) for q in queries]
        target_tags: list[str] = []
        # Include preset tiler hashtags only when default tiler queries are used
        using_defaults = any(q in SEARCH_QUERIES for q in queries)
        if using_defaults:
            for tag in INSTAGRAM_HASHTAGS:
                if tag and tag not in target_tags:
                    target_tags.append(tag)
        for tag in hashtags:
            if tag and tag not in target_tags:
                target_tags.append(tag)
            if tag and not tag.endswith("минск"):
                minsk_tag = f"{tag}минск"
                if minsk_tag not in target_tags:
                    target_tags.append(minsk_tag)

        relevance_stems = _build_relevance_stems(queries)

        client = self._create_client()
        records: list[ContactRecord] = []
        seen_usernames: set[str] = set()
        per_tag_amount = max(10, (limit or 30))

        for tag in target_tags:
            if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                break
            self.logger.info("Поиск Instagram по хештегу #%s ...", tag)
            try:
                medias = client.hashtag_medias_recent(tag, amount=per_tag_amount)
            except Exception as exc:
                self.logger.warning("Ошибка при получении хештега #%s: %s", tag, exc)
                continue

            for media in medias:
                if (should_stop and should_stop()) or (limit is not None and len(records) >= limit):
                    break
                user = getattr(media, "user", None)
                if not user or not getattr(user, "username", None):
                    continue
                username = user.username.strip().lower()
                if username in seen_usernames:
                    continue
                profile_url = f"https://www.instagram.com/{username}/"
                if profile_url in seen_urls:
                    continue

                seen_usernames.add(username)
                self.polite_sleep(multiplier=1.0)

                try:
                    full_user = client.user_info(user.pk)
                except Exception as exc:
                    self.logger.warning("Не удалось получить профиль @%s: %s", username, exc)
                    continue

                bio = getattr(full_user, "biography", "") or ""
                full_name = getattr(full_user, "full_name", "") or username
                ext_url = str(getattr(full_user, "external_url", "") or "")
                followers = getattr(full_user, "follower_count", None)
                combined_text = f"{full_name} {bio} {ext_url}".lower()

                if relevance_stems and not any(kw in combined_text for kw in relevance_stems):
                    continue
                if not is_minsk_or_region("", combined_text):
                    continue

                is_company = any(w in combined_text for w in ("бригада", "ооо", "ип ", "студия", "компания", "ремонт"))
                rec = ContactRecord(
                    name=full_name,
                    entity_type="компания" if is_company else "частник",
                    sources=[self.source_name],
                    instagram=f"@{username}",
                    website=ext_url if ext_url and not is_social_or_directory_url(ext_url) else "",
                    region="Минск / Минская обл.",
                    description=f"{bio} {ext_url}".strip(),
                    rating_or_followers=f"{followers} подписчиков" if followers is not None else "",
                    source_url=profile_url,
                )
                norm_rec = enrich_and_normalize_record(rec)
                records.append(norm_rec)
                if on_record is not None:
                    on_record(norm_rec)

            self.polite_sleep(multiplier=1.2)

        return records
