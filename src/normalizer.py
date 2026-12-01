from __future__ import annotations

import re
from urllib.parse import urlparse

from src.config import MINSK_REGION_KEYWORDS, NON_MINSK_CITIES
from src.models import ContactRecord

# Matches Belarusian phone numbers in various formats:
# +375 (29) 123-45-67, 375291234567, 8 (029) 123 45 67, 80291234567, (29) 123-45-67
_BY_PHONE_RE = re.compile(
    r"(?:(?:\+?375|8\s*0?)\s*[\(\-\s]*)?"
    r"(?P<code>17|25|29|33|44)"
    r"[\)\-\s]*(\d{3})[\-\s]*(\d{2})[\-\s]*(\d{2})\b"
)

_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)]+", re.IGNORECASE)
_TG_LINK_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{3,})", re.IGNORECASE)
_IG_LINK_RE = re.compile(r"(?:https?://)?(?:www\.)?instagram\.com/([A-Za-z0-9_.]{2,})", re.IGNORECASE)
_WA_LINK_RE = re.compile(r"(?:https?://)?(?:wa\.me|api\.whatsapp\.com/send\?phone=)/?(\+?\d{9,15})", re.IGNORECASE)
_TG_MENTION_RE = re.compile(r"(?:telegram|tg|телеграм|тг)\s*[:\-]?\s*@([A-Za-z0-9_]{3,})", re.IGNORECASE)
_IG_MENTION_RE = re.compile(r"(?:instagram|inst|инста|инстаграм)\s*[:\-]?\s*@([A-Za-z0-9_.]{2,})", re.IGNORECASE)


def normalize_phone(raw: str) -> str:
    """Normalize a single Belarusian phone string to +375XXXXXXXXX, or return '' if invalid."""
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("375"):
        return f"+{digits}"
    if len(digits) == 11 and digits.startswith("80"):
        return f"+375{digits[2:]}"
    if len(digits) == 9 and digits[:2] in {"17", "25", "29", "33", "44"}:
        return f"+375{digits}"
    return ""


def extract_phones(text: str) -> list[str]:
    """Extract and deduplicate Belarusian phone numbers from arbitrary text."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _BY_PHONE_RE.finditer(text):
        code, p1, p2, p3 = match.group("code"), match.group(2), match.group(3), match.group(4)
        normalized = f"+375{code}{p1}{p2}{p3}"
        if normalized not in seen:
            seen.add(normalized)
            found.append(normalized)
    return found


def normalize_instagram(raw: str) -> str:
    """Normalize Instagram handle or URL to '@username'."""
    if not raw:
        return ""
    raw = raw.strip()
    m = _IG_LINK_RE.search(raw)
    if m:
        handle = m.group(1).strip("/").lower()
        if handle not in {"p", "reel", "stories", "explore"}:
            return f"@{handle}"
        return ""
    handle = raw.lstrip("@").split("?")[0].strip("/").lower()
    if re.fullmatch(r"[a-z0-9_.]{2,30}", handle):
        return f"@{handle}"
    return ""


def normalize_telegram(raw: str) -> str:
    """Normalize Telegram handle or URL to 'https://t.me/username'."""
    if not raw:
        return ""
    raw = raw.strip()
    m = _TG_LINK_RE.search(raw)
    if m:
        return f"https://t.me/{m.group(1)}"
    handle = raw.lstrip("@").split("?")[0].strip("/")
    if re.fullmatch(r"[A-Za-z0-9_]{3,}", handle):
        return f"https://t.me/{handle}"
    return ""


_NON_WEBSITE_DOMAINS = (
    "t.me",
    "telegram.me",
    "instagram.com",
    "wa.me",
    "whatsapp.com",
    "viber.com",
    "viber.click",
    "yandex.",
    "kufar.by",
    "vk.com",
    "ok.ru",
    "tiktok.com",
    "youtube.com",
    "youtu.be",
    "facebook.com",
    "fb.com",
    "2gis.",
    "onliner.by",
)


def is_social_or_directory_url(url: str) -> bool:
    """Return True if URL belongs to a social network, messenger, map, or classifieds."""
    if not url:
        return True
    domain = urlparse(url.strip()).netloc.lower()
    if not domain:
        return True
    return any(s in domain for s in _NON_WEBSITE_DOMAINS)


def extract_messengers_and_links(text: str) -> dict[str, str]:
    """Extract Telegram, Instagram, Viber/WhatsApp, and external website from text."""
    result = {"telegram": "", "instagram": "", "viber_whatsapp": "", "website": ""}
    if not text:
        return result

    tg_m = _TG_LINK_RE.search(text) or _TG_MENTION_RE.search(text)
    if tg_m:
        result["telegram"] = normalize_telegram(tg_m.group(1))

    ig_m = _IG_LINK_RE.search(text) or _IG_MENTION_RE.search(text)
    if ig_m:
        result["instagram"] = normalize_instagram(ig_m.group(1))

    viber_wa_parts: list[str] = []
    wa_m = _WA_LINK_RE.search(text)
    if wa_m:
        wa_phone = normalize_phone(wa_m.group(1)) or wa_m.group(1)
        viber_wa_parts.append(f"WhatsApp: {wa_phone}")
    elif "whatsapp" in text.lower() or "ватсап" in text.lower():
        viber_wa_parts.append("WhatsApp (указан в тексте)")

    if "viber" in text.lower() or "вайбер" in text.lower():
        viber_wa_parts.append("Viber (указан в тексте)")

    result["viber_whatsapp"] = "; ".join(viber_wa_parts)

    for url_m in _URL_RE.finditer(text):
        url = url_m.group(0).rstrip(".,;)")
        if not is_social_or_directory_url(url):
            result["website"] = url
            break

    return result


def is_minsk_or_region(region_text: str, description_text: str = "") -> bool:
    """Return True if location matches Minsk / Minsk Region and not another region."""
    reg_low = (region_text or "").lower()
    desc_low = (description_text or "").lower()
    combined = f"{reg_low} {desc_low}"

    has_minsk = any(kw in combined for kw in MINSK_REGION_KEYWORDS)
    has_other_in_region = any(city in reg_low for city in NON_MINSK_CITIES)

    if has_other_in_region and not any(kw in reg_low for kw in MINSK_REGION_KEYWORDS):
        return False
    if has_minsk:
        return True
    # If region field is empty, allow only if no non-Minsk city is mentioned in description
    if not reg_low.strip():
        return not any(city in desc_low for city in NON_MINSK_CITIES)
    return False


def enrich_and_normalize_record(record: ContactRecord) -> ContactRecord:
    """Normalize phones, extract messengers from description, and clean fields."""
    raw_phones: list[str] = []
    if record.phone_primary:
        p = normalize_phone(record.phone_primary)
        if p:
            raw_phones.append(p)
        else:
            raw_phones.extend(extract_phones(record.phone_primary))

    for extra in record.phones_extra:
        p = normalize_phone(extra)
        if p:
            raw_phones.append(p)
        else:
            raw_phones.extend(extract_phones(extra))

    raw_phones.extend(extract_phones(record.description))

    unique_phones: list[str] = []
    seen_phones: set[str] = set()
    for p in raw_phones:
        if p and p not in seen_phones:
            seen_phones.add(p)
            unique_phones.append(p)

    record.phone_primary = unique_phones[0] if unique_phones else ""
    record.phones_extra = unique_phones[1:] if len(unique_phones) > 1 else []

    extracted = extract_messengers_and_links(record.description)
    if not record.telegram and extracted["telegram"]:
        record.telegram = extracted["telegram"]
    elif record.telegram:
        record.telegram = normalize_telegram(record.telegram) or record.telegram

    if not record.instagram and extracted["instagram"]:
        record.instagram = extracted["instagram"]
    elif record.instagram:
        record.instagram = normalize_instagram(record.instagram) or record.instagram

    if not record.viber_whatsapp and extracted["viber_whatsapp"]:
        record.viber_whatsapp = extracted["viber_whatsapp"]

    if not record.website and extracted["website"]:
        record.website = extracted["website"]

    record.name = " ".join(record.name.split()).strip()
    record.region = " ".join(record.region.split()).strip()
    record.description = " ".join(record.description.split()).strip()

    if record.source_url and record.source_url not in record.all_source_urls:
        record.all_source_urls.insert(0, record.source_url)

    return record


def filter_without_website(records: list[ContactRecord]) -> tuple[list[ContactRecord], int]:
    """Keep only records that do not have an own website. Returns (kept, excluded_count)."""
    kept = [r for r in records if not (r.website or "").strip()]
    return kept, len(records) - len(kept)


_CREW_OR_TURNKEY_KW = (
    "бригада",
    "под ключ",
    "команда",
    "студия",
    "ооо",
    "чуп",
    "одо",
    "зао",
    "оао",
    "чпуп",
    "чтуп",
    "чсуп",
    "гарантия",
    "договор",
    "цех",
    "собственное производство",
    "производство",
    "станция",
    "пневмонагнетатель",
    "буровая",
    "экскаватор",
    "рассрочка",
    "безнал",
    "с ндс",
    "унп:",
    "шоурум",
    "салон",
    "мастерская",
)

_SOLO_MARKERS = (
    "работаю один",
    "делаю сам",
    "без посредников сам",
    "частный мастер",
    "подработка",
    "шабашк",
)


def is_solo_handyman(
    name: str = "",
    entity_type: str = "",
    description: str = "",
    rating_or_followers: str = "",
) -> bool:
    """Return True if record looks like a solo low-budget handyman rather than a crew/company/shop."""
    combined = f"{name} {description}".lower()
    if any(m in combined for m in _SOLO_MARKERS) and not any(kw in combined for kw in _CREW_OR_TURNKEY_KW):
        return True
    if entity_type != "частник":
        return False
    # Solo private person with no company/equipment/workshop/contract markers and < 10 orders
    if any(kw in combined for kw in _CREW_OR_TURNKEY_KW):
        return False
    if "[продвигается на куфаре]" in combined:
        return False
    rev_match = re.search(r"(?:выполнил\s+(\d+)\s+заказ|(\d+)\s*(?:отзыв|оцен))", (rating_or_followers or "").lower())
    if rev_match and int(rev_match.group(1) or rev_match.group(2) or 0) >= 10:
        return False
    return True


def compute_lead_priority(
    name: str = "",
    entity_type: str = "",
    phone_primary: str = "",
    description: str = "",
    rating_or_followers: str = "",
    sources: list[str] | None = None,
) -> tuple[str, str]:
    """Score lead priority ('Горячий' vs 'Обычный') and return (priority, reason)."""
    score = 0
    reasons: list[str] = []
    combined = f"{name} {description}".lower()
    srcs = [s.lower() for s in (sources or [])]

    if (phone_primary or "").strip():
        score += 2
        reasons.append("Есть телефон")

    if any(kw in combined for kw in _CREW_OR_TURNKEY_KW) or entity_type == "компания":
        score += 2
        reasons.append("Цех / бригада / юрлицо")

    is_promoted = "[продвигается на куфаре]" in combined
    if is_promoted:
        score += 2
        reasons.append("Платное продвижение")

    rev_match = re.search(r"(?:выполнил\s+(\d+)\s+заказ|(\d+)\s*(?:отзыв|оцен))", (rating_or_followers or "").lower())
    orders_or_reviews = 0
    if rev_match:
        orders_or_reviews = int(rev_match.group(1) or rev_match.group(2) or 0)
        if orders_or_reviews >= 10:
            score += 2
            reasons.append(f"{orders_or_reviews} заказов/отзывов")
        elif orders_or_reviews >= 3:
            score += 1
            reasons.append(f"{orders_or_reviews} отзывов")

    if "onliner" in srcs:
        score += 1
        reasons.append("Onliner")

    if is_solo_handyman(name, entity_type, description, rating_or_followers):
        score -= 2
        reasons.append("Частник-одиночка")

    is_hot = (score >= 4 or is_promoted or orders_or_reviews >= 15) and not is_solo_handyman(
        name, entity_type, description, rating_or_followers
    )
    return ("Горячий" if is_hot else "Обычный", " • ".join(reasons))
