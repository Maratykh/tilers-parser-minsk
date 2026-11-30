from __future__ import annotations

import logging
import random
import time
from abc import ABC, abstractmethod
from typing import Callable

from src.config import Settings
from src.models import ContactRecord


class BaseAdapter(ABC):
    """Abstract base class for source adapters with error isolation and polite delays."""

    source_name: str = "base"

    def __init__(self, settings: Settings, logger: logging.Logger | None = None) -> None:
        self.settings = settings
        self.logger = logger or logging.getLogger(f"adapter.{self.source_name}")

    def polite_sleep(self, multiplier: float = 1.0) -> None:
        delay = random.uniform(self.settings.delay_min, self.settings.delay_max) * multiplier
        time.sleep(max(0.2, delay))

    @abstractmethod
    def collect(
        self,
        queries: list[str],
        limit: int | None = None,
        seen_urls: set[str] | None = None,
        on_record: Callable[[ContactRecord], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> list[ContactRecord]:
        """Collect raw/normalized ContactRecord items from the source."""
        raise NotImplementedError
