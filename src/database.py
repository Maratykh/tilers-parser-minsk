from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.deduplicator import norm_company_key
from src.models import ContactRecord
from src.normalizer import compute_lead_priority, is_solo_handyman, normalize_phone

CRM_STATUSES: tuple[str, ...] = (
    "Новый",
    "Написал",
    "Думает",
    "Перезвонить",
    "Отказ",
    "Клиент",
)

DEFAULT_MESSAGE_TEMPLATE = (
    "Здравствуйте, {name}! Увидел вас в поиске по Минску. "
    "У вас нет отдельного квиз-сайта — мы делаем под ключ связку квиз-сайт + реклама в Яндекс.Директ, "
    "чтобы у вашей бригады/цеха был стабильный поток заявок на замеры каждую неделю без простоя. "
    "Если актуально, скину примеры и расчёт по заявкам."
)


def _now_str() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


class LeadsDatabase:
    """SQLite storage, mini-CRM persistence, priority scoring, blacklist, and two-way sync."""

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
            conn.execute("PRAGMA journal_mode=WAL")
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
                    updated_at TEXT NOT NULL DEFAULT '',
                    crm_updated_at TEXT NOT NULL DEFAULT '',
                    is_deleted INTEGER NOT NULL DEFAULT 0,
                    priority TEXT NOT NULL DEFAULT 'Обычный',
                    priority_reason TEXT NOT NULL DEFAULT '',
                    niche TEXT NOT NULL DEFAULT 'Плиточники'
                )
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(leads)").fetchall()}
            if "assignee" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN assignee TEXT NOT NULL DEFAULT ''")
            if "crm_updated_at" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN crm_updated_at TEXT NOT NULL DEFAULT ''")
            if "is_deleted" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN is_deleted INTEGER NOT NULL DEFAULT 0")
            if "priority" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN priority TEXT NOT NULL DEFAULT 'Обычный'")
            if "priority_reason" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN priority_reason TEXT NOT NULL DEFAULT ''")
            if "niche" not in cols:
                conn.execute("ALTER TABLE leads ADD COLUMN niche TEXT NOT NULL DEFAULT 'Плиточники'")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS niches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT UNIQUE NOT NULL,
                    keywords TEXT NOT NULL DEFAULT ''
                )
                """
            )
            default_niches = [
                ("Плиточники", "плиточник, укладка плитки, облицовка плиткой, ремонт санузла под ключ"),
                ("Стяжка и штукатурка", "полусухая стяжка пола, механизированная штукатурка, машинная штукатурка"),
                ("Кухни и шкафы (цех)", "кухни на заказ производство, шкафы купе собственное производство, корпусная мебель цех"),
                ("Заборы и ворота", "заборы под ключ, откатные ворота, навесы для авто, укладка тротуарной плитки"),
                ("Скважины и септики", "бурение скважин, монтаж септиков, местная канализация, водоснабжение дома"),
                ("Балконы и террасы", "остекление террас и беседок, утепление и отделка лоджии под ключ, балкон под ключ"),
                ("Бани и беседки", "бани под ключ, баня бочка, каркасные бани, беседки под ключ"),
                ("Антикор и детейлинг", "антикоррозийная обработка авто, оклейка авто пленкой, детейлинг"),
                ("Секонды", "селективный секонд, винтажный магазин, винтаж, секонд хенд"),
            ]
            for n_name, n_kw in default_niches:
                conn.execute(
                    "INSERT OR IGNORE INTO niches (name, keywords) VALUES (?, ?)",
                    (n_name, n_kw),
                )
            conn.execute(
                "UPDATE niches SET keywords = ? WHERE name = 'Секонды' AND keywords = 'секонд хенд, секонд-хенд, сток одежды, комиссионный магазин'",
                ("селективный секонд, винтажный магазин, винтаж, секонд хенд",),
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blacklist (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    phone TEXT NOT NULL DEFAULT '',
                    instagram TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '',
                    name TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT ''
                )
                """
            )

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

            # Backfill priority for existing rows if needed
            rows = conn.execute("SELECT * FROM leads WHERE priority_reason = ''").fetchall()
            for r in rows:
                d = self._row_to_dict(r)
                prio, reason = compute_lead_priority(
                    name=d["name"],
                    entity_type=d["entity_type"],
                    phone_primary=d["phone_primary"],
                    description=d["description"],
                    rating_or_followers=d["rating_or_followers"],
                    sources=d["sources"],
                )
                conn.execute(
                    "UPDATE leads SET priority = ?, priority_reason = ? WHERE id = ?",
                    (prio, reason, d["id"]),
                )
            conn.commit()
        self.deduplicate_existing()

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
        keys = row.keys()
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
            "assignee": row["assignee"] if "assignee" in keys else "",
            "notes": row["notes"],
            "is_new": bool(row["is_new"]),
            "updated_at": row["updated_at"],
            "crm_updated_at": row["crm_updated_at"] if "crm_updated_at" in keys else "",
            "is_deleted": bool(row["is_deleted"]) if "is_deleted" in keys else False,
            "priority": row["priority"] if "priority" in keys else "Обычный",
            "priority_reason": row["priority_reason"] if "priority_reason" in keys else "",
            "niche": row["niche"] if "niche" in keys else "Плиточники",
        }

    def list_niches(self, only_without_website: bool = True) -> list[dict[str, Any]]:
        site_clause = " AND trim(website) = ''" if only_without_website else ""
        with self._connect() as conn:
            counts = {
                r["niche"]: r["cnt"]
                for r in conn.execute(
                    f"SELECT niche, COUNT(*) AS cnt FROM leads WHERE is_deleted = 0{site_clause} GROUP BY niche"
                ).fetchall()
            }
            rows = conn.execute("SELECT id, name, keywords FROM niches ORDER BY id ASC").fetchall()
            result = [{"id": r["id"], "name": r["name"], "keywords": r["keywords"], "count": counts.get(r["name"], 0)} for r in rows]
            known_names = {r["name"] for r in result}
            for n_name, cnt in counts.items():
                if n_name and n_name not in known_names:
                    result.append({"id": 0, "name": n_name, "keywords": "", "count": cnt})
            return result

    def save_niche(self, name: str, keywords: str = "") -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Название вкладки не может быть пустым")
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO niches (name, keywords) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET keywords = CASE WHEN excluded.keywords != '' THEN excluded.keywords ELSE niches.keywords END",
                (clean_name, keywords.strip()),
            )
            conn.commit()
            row = conn.execute("SELECT id, name, keywords FROM niches WHERE name = ?", (clean_name,)).fetchone()
            return {"id": row["id"], "name": row["name"], "keywords": row["keywords"]}

    def clear_niche_leads(self, niche: str = "") -> int:
        """Soft-delete all leads in the given niche (or all leads if niche=='')."""
        now_ts = _now_str()
        with self._connect() as conn:
            if niche:
                cur = conn.execute(
                    "UPDATE leads SET is_deleted = 1, updated_at = ?, crm_updated_at = ? WHERE is_deleted = 0 AND niche = ?",
                    (now_ts, now_ts, niche),
                )
            else:
                cur = conn.execute(
                    "UPDATE leads SET is_deleted = 1, updated_at = ?, crm_updated_at = ? WHERE is_deleted = 0",
                    (now_ts, now_ts),
                )
            conn.commit()
            return cur.rowcount

    def delete_niche(self, name: str) -> bool:
        clean_name = name.strip()
        self.clear_niche_leads(clean_name)
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM niches WHERE name = ?", (clean_name,))
            conn.commit()
            return cur.rowcount > 0

    def _load_blacklist_sets(self, conn: sqlite3.Connection) -> tuple[set[str], set[str], set[str]]:
        phones: set[str] = set()
        igs: set[str] = set()
        urls: set[str] = set()
        for r in conn.execute("SELECT phone, instagram, source_url FROM blacklist").fetchall():
            if r["phone"]:
                phones.add(r["phone"])
            if r["instagram"]:
                igs.add(r["instagram"].lower())
            if r["source_url"]:
                urls.add(r["source_url"].split("?")[0].rstrip("/"))
        return phones, igs, urls

    @staticmethod
    def _is_in_blacklist(
        phones: list[str],
        instagram: str,
        urls: list[str],
        bl_phones: set[str],
        bl_igs: set[str],
        bl_urls: set[str],
    ) -> bool:
        if any(p in bl_phones for p in phones if p):
            return True
        if instagram and instagram.lower() in bl_igs:
            return True
        for u in urls:
            if u and u.split("?")[0].rstrip("/") in bl_urls:
                return True
        return False

    def add_to_blacklist(
        self,
        lead_id: int | None = None,
        phone: str = "",
        instagram: str = "",
        source_url: str = "",
        name: str = "",
        reason: str = "Чёрный список",
    ) -> dict[str, Any]:
        now_ts = _now_str()
        phones_to_add: list[str] = []

        with self._connect() as conn:
            if lead_id is not None:
                row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
                if row:
                    lead = self._row_to_dict(row)
                    name = name or lead["name"]
                    instagram = instagram or lead["instagram"]
                    source_url = source_url or lead["source_url"]
                    phones_to_add.extend([p for p in [lead["phone_primary"], *lead["phones_extra"]] if p])
                    conn.execute(
                        "UPDATE leads SET is_deleted = 1, updated_at = ?, crm_updated_at = ? WHERE id = ?",
                        (now_ts, now_ts, lead_id),
                    )

            if phone:
                norm_p = normalize_phone(phone) or phone.strip()
                if norm_p and norm_p not in phones_to_add:
                    phones_to_add.append(norm_p)

            clean_url = source_url.split("?")[0].rstrip("/") if source_url else ""
            primary_p = phones_to_add[0] if phones_to_add else ""

            existing = conn.execute(
                "SELECT * FROM blacklist WHERE (phone != '' AND phone = ?) OR (instagram != '' AND lower(instagram) = lower(?)) OR (source_url != '' AND source_url = ?)",
                (primary_p, instagram, clean_url),
            ).fetchone()
            if existing:
                conn.commit()
                return dict(existing)

            cur = conn.execute(
                "INSERT INTO blacklist (phone, instagram, source_url, name, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (primary_p, instagram.strip(), clean_url, name.strip(), reason.strip(), now_ts),
            )
            # Also insert extra phones if lead had multiple numbers
            for extra_p in phones_to_add[1:]:
                conn.execute(
                    "INSERT INTO blacklist (phone, instagram, source_url, name, reason, created_at) VALUES (?, '', '', ?, ?, ?)",
                    (extra_p, name.strip(), reason.strip(), now_ts),
                )
            conn.commit()
            created = conn.execute("SELECT * FROM blacklist WHERE id = ?", (cur.lastrowid,)).fetchone()
            return dict(created)

    def list_blacklist(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM blacklist ORDER BY id DESC").fetchall()
            return [dict(r) for r in rows]

    def remove_from_blacklist(self, bl_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM blacklist WHERE id = ?", (bl_id,))
            conn.commit()
            return cur.rowcount > 0

    def get_known_urls(self, niche: str = "") -> set[str]:
        urls: set[str] = set()
        with self._connect() as conn:
            if niche:
                rows = conn.execute("SELECT source_url, all_source_urls FROM leads WHERE niche = ?", (niche,)).fetchall()
            else:
                rows = conn.execute("SELECT source_url, all_source_urls FROM leads").fetchall()
            for r in rows:
                if r["source_url"]:
                    urls.add(r["source_url"])
                for u in json.loads(r["all_source_urls"] or "[]"):
                    if u:
                        urls.add(u)
            for r in conn.execute("SELECT source_url FROM blacklist WHERE source_url != ''").fetchall():
                urls.add(r["source_url"])
        return urls

    def clear_new_flags(self, niche: str = "") -> None:
        now_ts = _now_str()
        with self._connect() as conn:
            if niche:
                conn.execute("UPDATE leads SET is_new = 0, crm_updated_at = ? WHERE is_new = 1 AND niche = ?", (now_ts, niche))
            else:
                conn.execute("UPDATE leads SET is_new = 0, crm_updated_at = ? WHERE is_new = 1", (now_ts,))
            conn.commit()

    @staticmethod
    def _build_indexes(existing: list[dict[str, Any]]) -> tuple[dict[int, dict[str, Any]], dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
        by_id: dict[int, dict[str, Any]] = {}
        phone_idx: dict[str, int] = {}
        ig_idx: dict[str, int] = {}
        url_idx: dict[str, int] = {}
        name_idx: dict[str, int] = {}

        for item in existing:
            if item.get("is_deleted"):
                continue
            by_id[item["id"]] = item
            for p in [item["phone_primary"], *item["phones_extra"]]:
                if p:
                    phone_idx[p] = item["id"]
            if item["instagram"]:
                ig_idx[item["instagram"].lower()] = item["id"]
            for u in [item["source_url"], *item["all_source_urls"]]:
                if u:
                    url_idx[u.split("?")[0].rstrip("/")] = item["id"]
            nk = norm_company_key(item["name"], item.get("entity_type", ""))
            if nk and nk not in name_idx:
                name_idx[nk] = item["id"]

        return by_id, phone_idx, ig_idx, url_idx, name_idx

    @staticmethod
    def _find_match(
        phones: list[str],
        instagram: str,
        urls: list[str],
        name: str,
        entity_type: str,
        phone_idx: dict[str, int],
        ig_idx: dict[str, int],
        url_idx: dict[str, int],
        name_idx: dict[str, int],
    ) -> int | None:
        for p in phones:
            if p and p in phone_idx:
                return phone_idx[p]
        if instagram and instagram.lower() in ig_idx:
            return ig_idx[instagram.lower()]
        for u in urls:
            if u:
                norm_u = u.split("?")[0].rstrip("/")
                if norm_u in url_idx:
                    return url_idx[norm_u]
        nk = norm_company_key(name, entity_type)
        if nk and nk in name_idx:
            return name_idx[nk]
        return None

    def deduplicate_existing(self) -> int:
        """Merge any existing duplicate rows inside each niche (e.g., same company or Kufar account)."""
        merged_total = 0
        now_ts = _now_str()
        with self._connect() as conn:
            rows = [self._row_to_dict(r) for r in conn.execute("SELECT * FROM leads WHERE is_deleted = 0 ORDER BY id ASC").fetchall()]
            by_niche: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                by_niche.setdefault(r.get("niche") or "Плиточники", []).append(r)

            for niche_rows in by_niche.values():
                seen_items: list[dict[str, Any]] = []
                by_id, phone_idx, ig_idx, url_idx, name_idx = self._build_indexes(seen_items)

                for cur in niche_rows:
                    c_phones = [p for p in [cur["phone_primary"], *cur["phones_extra"]] if p]
                    c_urls = [u for u in [cur["source_url"], *cur["all_source_urls"]] if u]
                    match_id = self._find_match(
                        c_phones, cur["instagram"], c_urls, cur["name"], cur["entity_type"],
                        phone_idx, ig_idx, url_idx, name_idx,
                    )
                    if match_id is not None and match_id in by_id:
                        base = by_id[match_id]
                        for s in cur["sources"]:
                            if s and s not in base["sources"]:
                                base["sources"].append(s)
                        for u in c_urls:
                            if u not in base["all_source_urls"]:
                                base["all_source_urls"].append(u)
                        all_phones: list[str] = []
                        for p in [base["phone_primary"], *base["phones_extra"], *c_phones]:
                            if p and p not in all_phones:
                                all_phones.append(p)
                        base["phone_primary"] = all_phones[0] if all_phones else ""
                        base["phones_extra"] = all_phones[1:] if len(all_phones) > 1 else []
                        for f_name in ("instagram", "telegram", "viber_whatsapp", "website", "region", "price", "rating_or_followers", "assignee", "notes"):
                            if not base[f_name] and cur[f_name]:
                                base[f_name] = cur[f_name]
                        if cur["crm_status"] != "Новый" and base["crm_status"] == "Новый":
                            base["crm_status"] = cur["crm_status"]
                        conn.execute(
                            """
                            UPDATE leads SET sources = ?, phone_primary = ?, phones_extra = ?,
                                instagram = ?, telegram = ?, viber_whatsapp = ?, website = ?, region = ?,
                                price = ?, rating_or_followers = ?, all_source_urls = ?,
                                crm_status = ?, assignee = ?, notes = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (
                                json.dumps(base["sources"], ensure_ascii=False),
                                base["phone_primary"],
                                json.dumps(base["phones_extra"], ensure_ascii=False),
                                base["instagram"],
                                base["telegram"],
                                base["viber_whatsapp"],
                                base["website"],
                                base["region"],
                                base["price"],
                                base["rating_or_followers"],
                                json.dumps(base["all_source_urls"], ensure_ascii=False),
                                base["crm_status"],
                                base["assignee"],
                                base["notes"],
                                now_ts,
                                match_id,
                            ),
                        )
                        conn.execute(
                            "UPDATE leads SET is_deleted = 1, updated_at = ?, crm_updated_at = ? WHERE id = ?",
                            (now_ts, now_ts, cur["id"]),
                        )
                        merged_total += 1
                    else:
                        cid = cur["id"]
                        by_id[cid] = cur
                        for p in c_phones:
                            phone_idx[p] = cid
                        if cur["instagram"]:
                            ig_idx[cur["instagram"].lower()] = cid
                        for u in c_urls:
                            url_idx[u.split("?")[0].rstrip("/")] = cid
                        nk = norm_company_key(cur["name"], cur["entity_type"])
                        if nk and nk not in name_idx:
                            name_idx[nk] = cid
            conn.commit()
        return merged_total

    def upsert_records(
        self,
        records: list[ContactRecord],
        only_without_website: bool = True,
        mark_previous_old: bool = False,
        niche: str = "Плиточники",
        skip_solo: bool = False,
    ) -> dict[str, Any]:
        """Insert or merge newly scraped ContactRecords into SQLite within a niche, ignoring blacklisted items."""
        inserted = 0
        merged = 0
        excluded_with_site = 0
        excluded_blacklisted = 0
        excluded_solo = 0
        new_leads: list[dict[str, Any]] = []
        clean_niche = (niche or "Плиточники").strip() or "Плиточники"

        with self._connect() as conn:
            conn.execute("INSERT OR IGNORE INTO niches (name, keywords) VALUES (?, '')", (clean_niche,))
            if mark_previous_old and records:
                conn.execute("UPDATE leads SET is_new = 0 WHERE is_new = 1 AND niche = ?", (clean_niche,))

            bl_phones, bl_igs, bl_urls = self._load_blacklist_sets(conn)
            existing = [
                self._row_to_dict(r)
                for r in conn.execute("SELECT * FROM leads WHERE niche = ? AND is_deleted = 0", (clean_niche,)).fetchall()
            ]
            by_id, phone_idx, ig_idx, url_idx, name_idx = self._build_indexes(existing)

            for rec in records:
                if only_without_website and (rec.website or "").strip():
                    excluded_with_site += 1
                    continue

                if skip_solo and is_solo_handyman(rec.name, rec.entity_type, rec.description, rec.rating_or_followers):
                    excluded_solo += 1
                    continue

                rec_phones = [p for p in [rec.phone_primary, *rec.phones_extra] if p]
                rec_urls = [u for u in [rec.source_url, *rec.all_source_urls] if u]
                if self._is_in_blacklist(rec_phones, rec.instagram, rec_urls, bl_phones, bl_igs, bl_urls):
                    excluded_blacklisted += 1
                    continue

                match_id = self._find_match(
                    rec_phones, rec.instagram, rec_urls, rec.name, rec.entity_type,
                    phone_idx, ig_idx, url_idx, name_idx,
                )
                now_ts = _now_str()

                if match_id is not None and match_id in by_id:
                    base = by_id[match_id]
                    if base.get("is_deleted"):
                        continue

                    for s in rec.sources:
                        if s and s not in base["sources"]:
                            base["sources"].append(s)
                    for u in rec_urls:
                        if u not in base["all_source_urls"]:
                            base["all_source_urls"].append(u)
                    if not base["source_url"] and rec.source_url:
                        base["source_url"] = rec.source_url

                    all_phones: list[str] = []
                    for p in [base["phone_primary"], *base["phones_extra"], *rec_phones]:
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

                    prio, prio_reason = compute_lead_priority(
                        name=base["name"],
                        entity_type=base["entity_type"],
                        phone_primary=base["phone_primary"],
                        description=base["description"],
                        rating_or_followers=base["rating_or_followers"],
                        sources=base["sources"],
                    )
                    base["priority"] = prio
                    base["priority_reason"] = prio_reason

                    conn.execute(
                        """
                        UPDATE leads SET
                            name = ?, entity_type = ?, sources = ?, phone_primary = ?, phones_extra = ?,
                            instagram = ?, telegram = ?, viber_whatsapp = ?, website = ?, region = ?,
                            description = ?, price = ?, rating_or_followers = ?, source_url = ?,
                            all_source_urls = ?, updated_at = ?, priority = ?, priority_reason = ?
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
                            prio,
                            prio_reason,
                            match_id,
                        ),
                    )
                    for p in all_phones:
                        phone_idx[p] = match_id
                    if base["instagram"]:
                        ig_idx[base["instagram"].lower()] = match_id
                    for u in base["all_source_urls"]:
                        url_idx[u.split("?")[0].rstrip("/")] = match_id
                    nk = norm_company_key(base["name"], base["entity_type"])
                    if nk and nk not in name_idx:
                        name_idx[nk] = match_id
                    merged += 1
                else:
                    prio, prio_reason = compute_lead_priority(
                        name=rec.name,
                        entity_type=rec.entity_type,
                        phone_primary=rec.phone_primary,
                        description=rec.description,
                        rating_or_followers=rec.rating_or_followers,
                        sources=rec.sources,
                    )
                    cur = conn.execute(
                        """
                        INSERT INTO leads (
                            name, entity_type, sources, phone_primary, phones_extra,
                            instagram, telegram, viber_whatsapp, website, region,
                            description, price, rating_or_followers, source_url, all_source_urls,
                            collected_at, crm_status, assignee, notes, is_new, updated_at, crm_updated_at,
                            is_deleted, priority, priority_reason, niche
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Новый', '', '', 1, ?, '', 0, ?, ?, ?)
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
                            prio,
                            prio_reason,
                            clean_niche,
                        ),
                    )
                    new_id = cur.lastrowid
                    new_row = conn.execute("SELECT * FROM leads WHERE id = ?", (new_id,)).fetchone()
                    new_dict = self._row_to_dict(new_row)
                    by_id[new_id] = new_dict
                    for p in [new_dict["phone_primary"], *new_dict["phones_extra"]]:
                        if p:
                            phone_idx[p] = new_id
                    if new_dict["instagram"]:
                        ig_idx[new_dict["instagram"].lower()] = new_id
                    for u in [new_dict["source_url"], *new_dict["all_source_urls"]]:
                        if u:
                            url_idx[u.split("?")[0].rstrip("/")] = new_id
                    nk = norm_company_key(new_dict["name"], new_dict["entity_type"])
                    if nk and nk not in name_idx:
                        name_idx[nk] = new_id
                    new_leads.append(new_dict)
                    inserted += 1

            conn.commit()

        return {
            "inserted": inserted,
            "merged": merged,
            "excluded_with_site": excluded_with_site,
            "excluded_blacklisted": excluded_blacklisted,
            "excluded_solo": excluded_solo,
            "new_leads": new_leads,
        }

    def export_sync_payload(self) -> dict[str, Any]:
        """Return leads, niches, blacklist, and settings for two-way sync."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM leads ORDER BY id ASC").fetchall()
            niche_rows = conn.execute("SELECT name, keywords FROM niches ORDER BY id ASC").fetchall()
            return {
                "leads": [self._row_to_dict(r) for r in rows],
                "niches": [{"name": r["name"], "keywords": r["keywords"]} for r in niche_rows],
                "blacklist": self.list_blacklist(),
                "settings": self.get_settings(),
            }

    def apply_sync_payload(
        self,
        incoming_leads: list[dict[str, Any]],
        incoming_settings: dict[str, str] | None = None,
        incoming_blacklist: list[dict[str, Any]] | None = None,
        incoming_niches: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Merge remote leads, niches, CRM edits, and blacklist using dedup + Last-Write-Wins."""
        inserted = 0
        updated = 0
        new_leads: list[dict[str, Any]] = []

        if incoming_niches:
            for n in incoming_niches:
                if n.get("name"):
                    self.save_niche(n["name"], n.get("keywords", ""))

        if incoming_blacklist:
            for bl in incoming_blacklist:
                self.add_to_blacklist(
                    phone=bl.get("phone", ""),
                    instagram=bl.get("instagram", ""),
                    source_url=bl.get("source_url", ""),
                    name=bl.get("name", ""),
                    reason=bl.get("reason", "Чёрный список"),
                )

        with self._connect() as conn:
            bl_phones, bl_igs, bl_urls = self._load_blacklist_sets(conn)
            existing = [self._row_to_dict(r) for r in conn.execute("SELECT * FROM leads WHERE is_deleted = 0").fetchall()]
            by_id, phone_idx, ig_idx, url_idx, name_idx = self._build_indexes(existing)

            for inc in incoming_leads:
                inc_phones = [p for p in [inc.get("phone_primary", ""), *(inc.get("phones_extra") or [])] if p]
                inc_urls = [u for u in [inc.get("source_url", ""), *(inc.get("all_source_urls") or [])] if u]
                inc_ig = inc.get("instagram", "") or ""

                if self._is_in_blacklist(inc_phones, inc_ig, inc_urls, bl_phones, bl_igs, bl_urls):
                    continue

                match_id = self._find_match(
                    inc_phones, inc_ig, inc_urls, inc.get("name", ""), inc.get("entity_type", ""),
                    phone_idx, ig_idx, url_idx, name_idx,
                )
                now_ts = _now_str()

                if match_id is not None and match_id in by_id:
                    base = by_id[match_id]
                    changed = False

                    for s in inc.get("sources") or []:
                        if s and s not in base["sources"]:
                            base["sources"].append(s)
                            changed = True
                    for u in inc_urls:
                        if u not in base["all_source_urls"]:
                            base["all_source_urls"].append(u)
                            changed = True
                    if not base["source_url"] and inc.get("source_url"):
                        base["source_url"] = inc["source_url"]
                        changed = True

                    all_phones: list[str] = []
                    for p in [base["phone_primary"], *base["phones_extra"], *inc_phones]:
                        if p and p not in all_phones:
                            all_phones.append(p)
                    if all_phones != [p for p in [base["phone_primary"], *base["phones_extra"]] if p]:
                        base["phone_primary"] = all_phones[0] if all_phones else ""
                        base["phones_extra"] = all_phones[1:] if len(all_phones) > 1 else []
                        changed = True

                    for f_name in ("name", "instagram", "telegram", "viber_whatsapp", "website", "region", "price", "rating_or_followers"):
                        if not base[f_name] and inc.get(f_name):
                            base[f_name] = inc[f_name]
                            changed = True

                    if base["entity_type"] == "неизвестно" and inc.get("entity_type") not in (None, "", "неизвестно"):
                        base["entity_type"] = inc["entity_type"]
                        changed = True

                    inc_desc = inc.get("description") or ""
                    if inc_desc and inc_desc not in base["description"]:
                        if not base["description"]:
                            base["description"] = inc_desc
                            changed = True
                        elif len(base["description"]) < 600:
                            base["description"] = f"{base['description']} | {inc_desc}"
                            changed = True

                    inc_crm_ts = inc.get("crm_updated_at") or ""
                    base_crm_ts = base.get("crm_updated_at") or ""
                    if inc_crm_ts > base_crm_ts:
                        base["crm_status"] = inc.get("crm_status") or base["crm_status"]
                        base["assignee"] = inc.get("assignee", "")
                        base["notes"] = inc.get("notes", "")
                        base["is_new"] = bool(inc.get("is_new", False))
                        base["is_deleted"] = bool(inc.get("is_deleted", False))
                        base["crm_updated_at"] = inc_crm_ts
                        changed = True

                    if changed:
                        prio, prio_reason = compute_lead_priority(
                            name=base["name"],
                            entity_type=base["entity_type"],
                            phone_primary=base["phone_primary"],
                            description=base["description"],
                            rating_or_followers=base["rating_or_followers"],
                            sources=base["sources"],
                        )
                        conn.execute(
                            """
                            UPDATE leads SET
                                name = ?, entity_type = ?, sources = ?, phone_primary = ?, phones_extra = ?,
                                instagram = ?, telegram = ?, viber_whatsapp = ?, website = ?, region = ?,
                                description = ?, price = ?, rating_or_followers = ?, source_url = ?,
                                all_source_urls = ?, crm_status = ?, assignee = ?, notes = ?,
                                is_new = ?, updated_at = ?, crm_updated_at = ?, is_deleted = ?,
                                priority = ?, priority_reason = ?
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
                                base["crm_status"],
                                base["assignee"],
                                base["notes"],
                                1 if base["is_new"] else 0,
                                now_ts,
                                base["crm_updated_at"],
                                1 if base["is_deleted"] else 0,
                                prio,
                                prio_reason,
                                match_id,
                            ),
                        )
                        updated += 1
                else:
                    prio, prio_reason = compute_lead_priority(
                        name=inc.get("name", ""),
                        entity_type=inc.get("entity_type", "неизвестно"),
                        phone_primary=inc.get("phone_primary", ""),
                        description=inc.get("description", ""),
                        rating_or_followers=inc.get("rating_or_followers", ""),
                        sources=inc.get("sources") or [],
                    )
                    inc_niche = (inc.get("niche") or "Плиточники").strip() or "Плиточники"
                    conn.execute("INSERT OR IGNORE INTO niches (name, keywords) VALUES (?, '')", (inc_niche,))
                    cur = conn.execute(
                        """
                        INSERT INTO leads (
                            name, entity_type, sources, phone_primary, phones_extra,
                            instagram, telegram, viber_whatsapp, website, region,
                            description, price, rating_or_followers, source_url, all_source_urls,
                            collected_at, crm_status, assignee, notes, is_new, updated_at, crm_updated_at,
                            is_deleted, priority, priority_reason, niche
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            inc.get("name", ""),
                            inc.get("entity_type", "неизвестно"),
                            json.dumps(inc.get("sources") or [], ensure_ascii=False),
                            inc.get("phone_primary", ""),
                            json.dumps(inc.get("phones_extra") or [], ensure_ascii=False),
                            inc_ig,
                            inc.get("telegram", ""),
                            inc.get("viber_whatsapp", ""),
                            inc.get("website", ""),
                            inc.get("region", ""),
                            inc.get("description", ""),
                            inc.get("price", ""),
                            inc.get("rating_or_followers", ""),
                            inc.get("source_url", ""),
                            json.dumps(inc_urls, ensure_ascii=False),
                            inc.get("collected_at") or now_ts,
                            inc.get("crm_status", "Новый"),
                            inc.get("assignee", ""),
                            inc.get("notes", ""),
                            1 if inc.get("is_new", True) else 0,
                            now_ts,
                            inc.get("crm_updated_at", ""),
                            1 if inc.get("is_deleted", False) else 0,
                            prio,
                            prio_reason,
                            inc_niche,
                        ),
                    )
                    new_id = cur.lastrowid
                    new_row = conn.execute("SELECT * FROM leads WHERE id = ?", (new_id,)).fetchone()
                    new_dict = self._row_to_dict(new_row)
                    by_id[new_id] = new_dict
                    for p in inc_phones:
                        phone_idx[p] = new_id
                    if inc_ig:
                        ig_idx[inc_ig.lower()] = new_id
                    for u in inc_urls:
                        url_idx[u.split("?")[0].rstrip("/")] = new_id
                    nk = norm_company_key(new_dict["name"], new_dict["entity_type"])
                    if nk and nk not in name_idx:
                        name_idx[nk] = new_id
                    if not new_dict["is_deleted"]:
                        new_leads.append(new_dict)
                    inserted += 1

            conn.commit()

        if incoming_settings:
            self.save_settings(incoming_settings)

        return {"inserted": inserted, "updated": updated, "new_leads": new_leads}

    def list_leads(
        self,
        only_new: bool = False,
        only_with_phone: bool = False,
        only_hot: bool = False,
        only_business: bool = False,
        entity_type: str = "",
        crm_status: str = "",
        assignee: str = "",
        source: str = "",
        niche: str = "",
        search: str = "",
        sort_by: str = "priority",
        only_without_website: bool = True,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["is_deleted = 0"]
        params: list[Any] = []

        if only_without_website:
            clauses.append("trim(website) = ''")
        if niche:
            clauses.append("niche = ?")
            params.append(niche)
        if only_new:
            clauses.append("is_new = 1")
        if only_with_phone:
            clauses.append("trim(phone_primary) != ''")
        if only_hot:
            clauses.append("priority = 'Горячий'")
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

        order_map = {
            "priority": "CASE WHEN priority = 'Горячий' THEN 0 ELSE 1 END ASC, is_new DESC, id DESC",
            "newest": "is_new DESC, collected_at DESC, id DESC",
            "phone": "CASE WHEN trim(phone_primary) != '' THEN 0 ELSE 1 END ASC, is_new DESC, id DESC",
            "name": "lower(name) ASC, id DESC",
            "status": "crm_status ASC, id DESC",
        }
        order_sql = order_map.get(sort_by, order_map["priority"])

        where_sql = f"WHERE {' AND '.join(clauses)}"
        sql = f"SELECT * FROM leads {where_sql} ORDER BY {order_sql}"

        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            items = [self._row_to_dict(r) for r in rows]

        if only_business:
            items = [
                it for it in items
                if not is_solo_handyman(it["name"], it["entity_type"], it["description"], it["rating_or_followers"])
            ]

        if source.strip():
            src_q = source.strip().lower()
            items = [it for it in items if src_q in [s.lower() for s in (it.get("sources") or [])]]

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

    def update_lead(
        self,
        lead_id: int,
        crm_status: str | None = None,
        assignee: str | None = None,
        notes: str | None = None,
        is_new: int | None = None,
    ) -> dict[str, Any] | None:
        now_ts = _now_str()
        sets: list[str] = ["updated_at = ?", "crm_updated_at = ?"]
        params: list[Any] = [now_ts, now_ts]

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
        now_ts = _now_str()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE leads SET is_deleted = 1, updated_at = ?, crm_updated_at = ? WHERE id = ?",
                (now_ts, now_ts, lead_id),
            )
            conn.commit()
            return cur.rowcount > 0

    def get_stats(self, niche: str = "", only_without_website: bool = True) -> dict[str, Any]:
        niche_clause = " AND niche = ?" if niche else ""
        site_clause = " AND trim(website) = ''" if only_without_website else ""
        niche_params: tuple[Any, ...] = (niche,) if niche else ()
        with self._connect() as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM leads WHERE is_deleted = 0{site_clause}{niche_clause}",
                niche_params,
            ).fetchone()[0]
            new_cnt = conn.execute(
                f"SELECT COUNT(*) FROM leads WHERE is_deleted = 0{site_clause} AND is_new = 1{niche_clause}",
                niche_params,
            ).fetchone()[0]
            hot_cnt = conn.execute(
                f"SELECT COUNT(*) FROM leads WHERE is_deleted = 0{site_clause} AND priority = 'Горячий'{niche_clause}",
                niche_params,
            ).fetchone()[0]
            phone_cnt = conn.execute(
                f"SELECT COUNT(*) FROM leads WHERE is_deleted = 0{site_clause} AND trim(phone_primary) != ''{niche_clause}",
                niche_params,
            ).fetchone()[0]
            rows = conn.execute(
                f"SELECT crm_status, COUNT(*) AS cnt FROM leads WHERE is_deleted = 0{site_clause}{niche_clause} GROUP BY crm_status",
                niche_params,
            ).fetchall()
            by_status = {r["crm_status"]: r["cnt"] for r in rows}
            bl_cnt = conn.execute("SELECT COUNT(*) FROM blacklist").fetchone()[0]
            return {
                "total": total,
                "new": new_cnt,
                "hot": hot_cnt,
                "with_phone": phone_cnt,
                "blacklist": bl_cnt,
                "by_status": by_status,
            }

    def migrate_from_jsonl(self, jsonl_path: Path, only_without_website: bool = True) -> int:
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
