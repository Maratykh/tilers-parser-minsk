from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal
from pydantic import BaseModel, Field


class ContactRecord(BaseModel):
    """Unified normalized record for a tiler / renovation crew."""

    name: str = ""
    entity_type: Literal["частник", "компания", "неизвестно"] = "неизвестно"
    sources: list[str] = Field(default_factory=list)
    phone_primary: str = ""
    phones_extra: list[str] = Field(default_factory=list)
    instagram: str = ""
    telegram: str = ""
    viber_whatsapp: str = ""
    website: str = ""
    region: str = ""
    description: str = ""
    price: str = ""
    rating_or_followers: str = ""
    source_url: str = ""
    all_source_urls: list[str] = Field(default_factory=list)
    collected_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    )
    is_new: bool = True
    priority: str = "Обычный"
    priority_reason: str = ""

    def to_export_dict(self) -> dict[str, str]:
        return {
            "Имя / Бригада": self.name,
            "Приоритет": self.priority,
            "Тип": self.entity_type,
            "Источники": ", ".join(self.sources),
            "Основной телефон": self.phone_primary,
            "Доп. телефоны": ", ".join(self.phones_extra),
            "Instagram": self.instagram,
            "Telegram": self.telegram,
            "Viber / WhatsApp": self.viber_whatsapp,
            "Сайт": self.website,
            "Регион / Район": self.region,
            "Описание / Bio": self.description,
            "Цена": self.price,
            "Рейтинг / Подписчики": self.rating_or_followers,
            "Ссылка": self.source_url,
            "Все ссылки": ", ".join(self.all_source_urls),
            "Дата сбора": self.collected_at,
            "Статус": "новый" if self.is_new else "существующий",
        }
