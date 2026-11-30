from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.models import ContactRecord

CRM_STATUSES: tuple[str, ...] = (
    "Новый",
    "Написал",
    "Думает",
    "Перезвонить",
    "Отказ",
    "Клиент",
)

DEFAULT_MESSAGE_TEMPLATE = (
    "Здравствуйте, {name}! Нашёл ваше объявление по услугам в Минске. "
    "У вас сейчас нет отдельного сайта — могу сделать аккуратный сайт-визитку под ключ "
    "с формой заявок, чтобы клиенты находили вас в Google и Яндексе. Если актуально, покажу примеры работ."
)


def _now_str() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


class LeadsDatabase:
    """SQLite storage and mini-CRM persistence for collected leads."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL DEFAULT '',
                    entity_type TEXT NOT NULL DEFAULT 'неизвестно',
                    sources TEXT NOT NULL DEFAULT '[]',
                    phone_primary TEXT NOT NULL DEFAULT '',
                    phones_extra TEXT NOT NULL DEFAULT '[]',
                    instagram TEXT NOT NULL DEFAULT '',
                    telegram TEXT NOT NULL DEFAULT '',
                    viber_whatsapp TEXT NOT NULL DEFAULT '',
                    website TEXT NOT NULL DEFAULT '',
                    region TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '',
                    price TEXT NOT NULL DEFAULT '',
                    rating_or_followers TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    all_source_urls TEXT NOT NULL DEFAULT '[]',
                    collected_at TEXT NOT NULL DEFAULT '',
                    crm_status TEXT NOT NULL DEFAULT 'Новый',
                    assignee TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    is_new INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL DEFAULT ''
                )
                """
            )
            # Safe migration for existing databases
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
            if "assignee" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN assignee TEXT NOT NULL DEFAULT ''")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            defaults = {
                "message_template": DEFAULT_MESSAGE_TEMPLATE,
                "tg_bot_token": "",
                "tg_chat_id": "",
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                    (k, v),
                )
            conn.commit()

    def get_settings(self) -> dict[str, str]:
        with self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
            return {r["key"]: r["value"] for r in rows}

    def save_settings(self, updates: dict[str, str]) -> dict[str, str]:
        allowed = {"message_template", "tg_bot_token", "tg_chat_id"}
        with self._connect() as conn:
            for k, v in updates.items():
                if k in allowed:
                    conn.execute(
                        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (k, str(v)),
                    )
            conn.commit()
        return self.get_settings()

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "entity_type": row["entity_type"],
            "sources": json.loads(row["sources"] or "[]"),
            "phone_primary": row["phone_primary"],
            "phones_extra": json.loads(row["phones_extra"] or "[]"),
            "instagram": row["instagram"],
            "telegram": row["telegram"],
            "viber_whatsapp": row["viber_whatsapp"],
            "website": row["website"],
            "region": row["region"],
            "description": row["description"],
            "price": row["price"],
            "rating_or_followers": row["rating_or_followers"],
            "source_url": row["source_url"],
            "all_source_urls": json.loads(row["all_source_urls"] or "[]"),
            "collected_at": row["collected_at"],
            "crm_status": row["crm_status"],
            "assignee": row["assignee"] if "assignee" in row.keys() else "",
            "notes": row["notes"],
            "is_new": bool(row["is_new"]),
            "updated_at": row["updated_at"],
        }

    def get_known_urls(self) -> set[str]:
        urls: set[str] = set()
        with self._connect() as conn:
            rows = conn.execute("SELECT source_url, all_source_urls FROM leads").fetchall()
            for r in rows:
                if r["source_url"]:
                    urls.add(r["source_url"])
                for u in json.loads(r["all_source_urls"] or "[]"):
                    if u:
                        urls.add(u)
        return urls

    def clear_new_flags(self) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE leads SET is_new = 0 WHERE is_new = 1")
            conn.commit()

    def upsert_records(
        self,
        records: list[ContactRecord],
        only_without_website: bool = True,
        mark_previous_old: bool = False,
    ) -> dict[str, Any]:
        """Insert or merge records into SQLite. Preserves user's crm_status and notes."""
        inserted = 0
        merged = 0
        excluded_with_site = 0
        new_leads: list[dict[str, Any]] = []

        with self._connect() as conn:
            if mark_previous_old and records:
                conn.execute("UPDATE leads SET is_new = 0 WHERE is_new = 1")

            existing_rows = conn.execute("SELECT * FROM leads").fetchall()
            existing = [self._row_to_dict(r) for r in existing_rows]

            phone_idx: dict[str, int] = {}
            ig_idx: dict[str, int] = {}
            url_idx: dict[str, int] = {}

            def _index_lead(lead: dict[str, Any]) -> None:
                lid = lead["id"]
                for p in [lead["phone_primary"], *lead["phones_extra"]]:
                    if p:
                        phone_idx[p] = lid
                if lead["instagram"]:
                    ig_idx[lead["instagram"].lower()] = lid
                for u in [lead["source_url"], *lead["all_source_urls"]]:
                    if u:
                        url_idx[u.split("?")[0].rstrip("/")] = lid

            by_id: dict[int, dict[str, Any]] = {}
            for item in existing:
                by_id[item["id"]] = item
                _index_lead(item)

            for rec in records:
                if only_without_website and (rec.website or "").strip():
                    excluded_with_site += 1
                    continue

                match_id: int | None = None
                rec_phones = [p for p in [rec.phone_primary, *rec.phones_extra] if p]
                for p in rec_phones:
                    if p in phone_idx:
                        match_id = phone_idx[p]
                        break
                if match_id is None and rec.instagram and rec.instagram.lower() in ig_idx:
                    match_id = ig_idx[rec.instagram.lower()]
                if match_id is None:
                    for u in [rec.source_url, *rec.all_source_urls]:
                        if u:
                            norm_u = u.split("?")[0].rstrip("/")
                            if norm_u in url_idx:
                                match_id = url_idx[norm_u]
                                break

                now_ts = _now_str()

                if match_id is not None and match_id in by_id:
                    base = by_id[match_id]
                    for s in rec.sources:
                        if s and s not in base["sources"]:
                            base["sources"].append(s)
                    for u in [rec.source_url, *rec.all_source_urls]:
                        if u and u not in base["all_source_urls"]:
                            base["all_source_urls"].append(u)
                    if not base["source_url"] and rec.source_url:
                        base["source_url"] = rec.source_url

                    all_phones: list[str] = []
                    for p in [base["phone_primary"], *base["phones_extra"], rec.phone_primary, *rec.phones_extra]:
                        if p and p not in all_phones:
                            all_phones.append(p)
                    base["phone_primary"] = all_phones[0] if all_phones else ""
                    base["phones_extra"] = all_phones[1:] if len(all_phones) > 1 else []

                    for f_name in ("name", "instagram", "telegram", "viber_whatsapp", "website", "region", "price", "rating_or_followers"):
                        if not base[f_name] and getattr(rec, f_name):
                            base[f_name] = getattr(rec, f_name)

                    if base["entity_type"] == "неизвестно" and rec.entity_type != "неизвестно":
                        base["entity_type"] = rec.entity_type

                    if rec.description and rec.description not in base["description"]:
                        if not base["description"]:
                            base["description"] = rec.description
                        elif len(base["description"]) < 600:
                            base["description"] = f"{base['description']} | {rec.description}"

                    conn.execute(
                        """
                        UPDATE leads SET
                            name = ?, entity_type = ?, sources = ?, phone_primary = ?, phones_extra = ?,
                            instagram = ?, telegram = ?, viber_whatsapp = ?, website = ?, region = ?,
                            description = ?, price = ?, rating_or_followers = ?, source_url = ?,
                            all_source_urls = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            base["name"],
                            base["entity_type"],
                            json.dumps(base["sources"], ensure_ascii=False),
                            base["phone_primary"],
                            json.dumps(base["phones_extra"], ensure_ascii=False),
                            base["instagram"],
                            base["telegram"],
                            base["viber_whatsapp"],
                            base["website"],
                            base["region"],
                            base["description"],
                            base["price"],
                            base["rating_or_followers"],
                            base["source_url"],
                            json.dumps(base["all_source_urls"], ensure_ascii=False),
                            now_ts,
                            match_id,
                        ),
                    )
                    _index_lead(base)
                    merged += 1
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO leads (
                            name, entity_type, sources, phone_primary, phones_extra,
                            instagram, telegram, viber_whatsapp, website, region,
                            description, price, rating_or_followers, source_url, all_source_urls,
                            collected_at, crm_status, notes, is_new, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Новый', '', 1, ?)
                        """,
                        (
                            rec.name,
                            rec.entity_type,
                            json.dumps(rec.sources, ensure_ascii=False),
                            rec.phone_primary,
                            json.dumps(rec.phones_extra, ensure_ascii=False),
                            rec.instagram,
                            rec.telegram,
                            rec.viber_whatsapp,
                            rec.website,
                            rec.region,
                            rec.description,
                            rec.price,
                            rec.rating_or_followers,
                            rec.source_url,
                            json.dumps(rec.all_source_urls, ensure_ascii=False),
                            rec.collected_at or now_ts,
                            now_ts,
                        ),
                    )
                    new_id = cur.lastrowid
                    new_row = conn.execute("SELECT * FROM leads WHERE id = ?", (new_id,)).fetchone()
                    new_dict = self._row_to_dict(new_row)
                    by_id[new_id] = new_dict
                    _index_lead(new_dict)
                    new_leads.append(new_dict)
                    inserted += 1

            conn.commit()

        return {
            "inserted": inserted,
            "merged": merged,
            "excluded_with_site": excluded_with_site,
            "new_leads": new_leads,
        }

    def list_leads(
        self,
        only_new: bool = False,
        only_with_phone: bool = False,
        entity_type: str = "",
        crm_status: str = "",
        assignee: str = "",
        search: str = "",
        only_without_website: bool = True,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if only_without_website:
            clauses.append("trim(website) = ''")
        if only_new:
            clauses.append("is_new = 1")
        if only_with_phone:
            clauses.append("trim(phone_primary) != ''")
        if entity_type:
            clauses.append("entity_type = ?")
            params.append(entity_type)
        if crm_status:
            clauses.append("crm_status = ?")
            params.append(crm_status)
        if assignee:
            if assignee == "__unassigned__":
                clauses.append("trim(assignee) = ''")
            else:
                clauses.append("assignee = ?")
                params.append(assignee)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM leads {where_sql} ORDER BY is_new DESC, id DESC"

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            items = [self._row_to_dict(r) for r in rows]

        if search.strip():
            q = search.strip().lower()
            items = [
                item
                for item in items
                if q in item["name"].lower()
                or q in item["phone_primary"].lower()
                or q in item["region"].lower()
                or q in item["description"].lower()
                or q in item["notes"].lower()
                or q in item["instagram"].lower()
            ]
        return items

    def list_as_contact_records(self, **filter_kwargs: Any) -> list[ContactRecord]:
        items = self.list_leads(**filter_kwargs)
        result: list[ContactRecord] = []
        for it in items:
            result.append(
                ContactRecord(
                    name=it["name"],
                    entity_type=it["entity_type"] if it["entity_type"] in ("частник", "компания", "неизвестно") else "неизвестно",
                    sources=it["sources"],
                    phone_primary=it["phone_primary"],
                    phones_extra=it["phones_extra"],
                    instagram=it["instagram"],
                    telegram=it["telegram"],
                    viber_whatsapp=it["viber_whatsapp"],
                    website=it["website"],
                    region=it["region"],
                    description=it["description"],
                    price=it["price"],
                    rating_or_followers=it["rating_or_followers"],
                    source_url=it["source_url"],
                    all_source_urls=it["all_source_urls"],
                    collected_at=it["collected_at"],
                    is_new=it["is_new"],
                )
            )
        return result

    def update_lead(
        self,
        lead_id: int,
        crm_status: str | None = None,
        assignee: str | None = None,
        notes: str | None = None,
        is_new: int | None = None,
    ) -> dict[str, Any] | None:
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [_now_str()]

        if crm_status is not None:
            if crm_status not in CRM_STATUSES:
                raise ValueError(f"Недопустимый статус: {crm_status}")
            sets.append("crm_status = ?")
            params.append(crm_status)
            if crm_status != "Новый" and is_new is None:
                sets.append("is_new = 0")
        if assignee is not None:
            sets.append("assignee = ?")
            params.append(assignee.strip())
        if notes is not None:
            sets.append("notes = ?")
            params.append(notes)
        if is_new is not None:
            sets.append("is_new = ?")
            params.append(1 if is_new else 0)

        params.append(lead_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE leads SET {', '.join(sets)} WHERE id = ?", params)
            conn.commit()
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def delete_lead(self, lead_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
            conn.commit()
            return cur.rowcount > 0

    def get_stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM leads WHERE trim(website) = ''").fetchone()[0]
            new_cnt = conn.execute("SELECT COUNT(*) FROM leads WHERE trim(website) = '' AND is_new = 1").fetchone()[0]
            phone_cnt = conn.execute(
                "SELECT COUNT(*) FROM leads WHERE trim(website) = '' AND trim(phone_primary) != ''"
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT crm_status, COUNT(*) AS cnt FROM leads WHERE trim(website) = '' GROUP BY crm_status"
            ).fetchall()
            by_status = {r["crm_status"]: r["cnt"] for r in rows}
            return {
                "total": total,
                "new": new_cnt,
                "with_phone": phone_cnt,
                "by_status": by_status,
            }

    def migrate_from_jsonl(self, jsonl_path: Path, only_without_website: bool = True) -> int:
        """One-time migration from legacy JSONL checkpoint if leads table is empty."""
        if not jsonl_path.exists():
            return 0
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM leads").fetchone()[0]
            if count > 0:
                return 0

        records: list[ContactRecord] = []
        with jsonl_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        records.append(ContactRecord.model_validate_json(line))
                    except Exception:
                        continue
        if not records:
            return 0
        res = self.upsert_records(records, only_without_website=only_without_website, mark_previous_old=False)
        return res["inserted"]
