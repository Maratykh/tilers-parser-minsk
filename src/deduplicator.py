from __future__ import annotations

import json
import re
from pathlib import Path

from src.models import ContactRecord


_GENERIC_NAMES = {
    "алексей", "андрей", "иван", "сергей", "дмитрий", "александр", "максим", "артем", "артём",
    "николай", "павел", "роман", "евгений", "виктор", "владимир", "олег", "игорь", "денис",
    "антон", "владислав", "кирилл", "михаил", "юрий", "василий", "виталий", "вадим", "петр", "пётр",
    "мастер", "плиточник", "ремонт", "бригада", "услуги", "укладкаплитки", "сантехник", "электрик",
}


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]", "", (name or "").lower())


def norm_company_key(name: str, entity_type: str = "") -> str:
    """Return normalized deduplication key for distinct brand/company/full names, or '' if generic."""
    raw = (name or "").lower().strip()
    # Strip common legal prefixes so 'ООО "ААЛЬФУС"' and 'ААЛЬФУС' match
    raw = re.sub(r"\b(?:ооо|чуп|одо|зао|оао|уп|ип|чсуп|чтуп|чпуп|сп)\b", " ", raw)
    cleaned = re.sub(r"[^a-zа-яё0-9]", "", raw)
    if not cleaned:
        return ""
    if cleaned in _GENERIC_NAMES:
        return ""
    if entity_type == "компания" and len(cleaned) >= 4:
        return cleaned
    if len(cleaned) >= 5:
        return cleaned
    return ""


def _merge_two(base: ContactRecord, incoming: ContactRecord) -> ContactRecord:
    """Merge incoming record into base without losing non-empty data."""
    for src in incoming.sources:
        if src and src not in base.sources:
            base.sources.append(src)

    for url in [incoming.source_url, *incoming.all_source_urls]:
        if url and url not in base.all_source_urls:
            base.all_source_urls.append(url)
    if not base.source_url and incoming.source_url:
        base.source_url = incoming.source_url

    all_phones: list[str] = []
    for p in [base.phone_primary, *base.phones_extra, incoming.phone_primary, *incoming.phones_extra]:
        if p and p not in all_phones:
            all_phones.append(p)
    base.phone_primary = all_phones[0] if all_phones else ""
    base.phones_extra = all_phones[1:] if len(all_phones) > 1 else []

    for field_name in ("name", "instagram", "telegram", "viber_whatsapp", "website", "region", "price", "rating_or_followers"):
        if not getattr(base, field_name) and getattr(incoming, field_name):
            setattr(base, field_name, getattr(incoming, field_name))

    if base.entity_type == "неизвестно" and incoming.entity_type != "неизвестно":
        base.entity_type = incoming.entity_type

    if incoming.description and incoming.description not in base.description:
        if not base.description:
            base.description = incoming.description
        elif len(base.description) < 600:
            base.description = f"{base.description} | {incoming.description}"

    return base


def deduplicate_records(records: list[ContactRecord]) -> tuple[list[ContactRecord], int]:
    """Deduplicate records by phone, Instagram handle, or normalized name+URL.

    Returns (unique_records, merged_count).
    """
    unique: list[ContactRecord] = []
    phone_idx: dict[str, int] = {}
    ig_idx: dict[str, int] = {}
    name_url_idx: dict[tuple[str, str], int] = {}
    company_idx: dict[str, int] = {}
    merged_count = 0

    for rec in records:
        match_i: int | None = None

        phones = [p for p in [rec.phone_primary, *rec.phones_extra] if p]
        for p in phones:
            if p in phone_idx:
                match_i = phone_idx[p]
                break

        if match_i is None and rec.instagram:
            ig_key = rec.instagram.lower()
            if ig_key in ig_idx:
                match_i = ig_idx[ig_key]

        if match_i is None:
            ck = norm_company_key(rec.name, rec.entity_type)
            if ck and ck in company_idx:
                match_i = company_idx[ck]

        if match_i is None and rec.name and rec.source_url:
            nu_key = (_norm_name(rec.name), rec.source_url.split("?")[0].rstrip("/"))
            if nu_key in name_url_idx:
                match_i = name_url_idx[nu_key]

        if match_i is not None:
            unique[match_i] = _merge_two(unique[match_i], rec)
            idx = match_i
            merged_count += 1
        else:
            idx = len(unique)
            unique.append(rec)

        merged_rec = unique[idx]
        for p in [merged_rec.phone_primary, *merged_rec.phones_extra]:
            if p:
                phone_idx[p] = idx
        if merged_rec.instagram:
            ig_idx[merged_rec.instagram.lower()] = idx
        ck = norm_company_key(merged_rec.name, merged_rec.entity_type)
        if ck and ck not in company_idx:
            company_idx[ck] = idx
        if merged_rec.name and merged_rec.source_url:
            name_url_idx[(_norm_name(merged_rec.name), merged_rec.source_url.split("?")[0].rstrip("/"))] = idx

    return unique, merged_count


def load_checkpoint(checkpoint_path: Path) -> list[ContactRecord]:
    """Load previously saved ContactRecords from a JSONL checkpoint file."""
    if not checkpoint_path.exists():
        return []
    records: list[ContactRecord] = []
    with checkpoint_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            records.append(ContactRecord.model_validate_json(line))
    return records


def append_checkpoint(checkpoint_path: Path, records: list[ContactRecord]) -> None:
    """Append records to a JSONL checkpoint file."""
    if not records:
        return
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint_path.open("a", encoding="utf-8") as f:
        for rec in records:
            f.write(rec.model_dump_json() + "\n")


def save_checkpoint_full(checkpoint_path: Path, records: list[ContactRecord]) -> None:
    """Overwrite checkpoint file with the full deduplicated list."""
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    with checkpoint_path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(rec.model_dump_json() + "\n")


def get_processed_urls(records: list[ContactRecord]) -> set[str]:
    """Return set of all source URLs already collected for --resume mode."""
    urls: set[str] = set()
    for r in records:
        if r.source_url:
            urls.add(r.source_url)
        urls.update(r.all_source_urls)
    return urls
