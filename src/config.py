from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


SEARCH_QUERIES: list[str] = [
    "плиточник",
    "укладка плитки",
    "облицовка плиткой",
    "ремонт санузла под ключ",
]

INSTAGRAM_HASHTAGS: list[str] = [
    "плиточникминск",
    "укладкаплиткиминск",
    "плиткаминск",
    "ремонтваннойминск",
    "облицовкаплиткойминск",
]

# Cities and districts belonging to Minsk and Minsk Region (Belarus)
MINSK_REGION_KEYWORDS: tuple[str, ...] = (
    "минск",
    "минская",
    "минский",
    "боровляны",
    "лесной",
    "сеница",
    "ждановичи",
    "колодищи",
    "заславль",
    "фаниполь",
    "дзержинск",
    "жодино",
    "борисов",
    "молодечно",
    "солигорск",
    "слуцк",
    "смолевичи",
    "логойск",
    "вилейка",
    "несвиж",
    "марьина горка",
    "столбцы",
    "узда",
    "червень",
    "березино",
    "крупки",
    "копыль",
    "клецк",
    "воложин",
    "мядель",
    "старые дороги",
    "любань",
    "прилуки",
    "гатово",
    "мачулищи",
    "ратомка",
    "острошицкий городок",
    "тарасово",
    "михановичи",
)

# Explicit non-Minsk regional centers / cities to filter out
NON_MINSK_CITIES: tuple[str, ...] = (
    "брест",
    "гродно",
    "гомель",
    "витебск",
    "могилев",
    "могилёв",
    "барановичи",
    "пинск",
    "бобруйск",
    "орша",
    "новополоцк",
    "полоцк",
    "мозырь",
    "лида",
    "жлобин",
    "речица",
    "светлогорск",
    "слоним",
    "кобрин",
    "волковыск",
    "москва",
    "санкт-петербург",
    "киев",
)


@dataclass
class Settings:
    ig_username: str = field(default_factory=lambda: os.getenv("IG_USERNAME", "").strip())
    ig_password: str = field(default_factory=lambda: os.getenv("IG_PASSWORD", "").strip())
    ig_session_file: Path = field(
        default_factory=lambda: BASE_DIR / os.getenv("IG_SESSION_FILE", "data/ig_session.json")
    )
    proxy_url: str = field(default_factory=lambda: os.getenv("PROXY_URL", "").strip())
    headless: bool = field(
        default_factory=lambda: os.getenv("HEADLESS", "true").strip().lower() in ("1", "true", "yes")
    )
    delay_min: float = field(default_factory=lambda: float(os.getenv("REQUEST_DELAY_MIN", "2.0")))
    delay_max: float = field(default_factory=lambda: float(os.getenv("REQUEST_DELAY_MAX", "5.0")))
    master_url: str = field(default_factory=lambda: os.getenv("MASTER_URL", "").strip().rstrip("/"))
    data_dir: Path = field(default_factory=lambda: BASE_DIR / "data")
    checkpoints_dir: Path = field(default_factory=lambda: BASE_DIR / "data" / "checkpoints")
    output_dir: Path = field(default_factory=lambda: BASE_DIR / "data" / "output")

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoints_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.ig_session_file.parent.mkdir(parents=True, exist_ok=True)
