from __future__ import annotations

import argparse
import io
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from src.adapters import InstagramAdapter, KufarAdapter, OnlinerAdapter, TwoGisAdapter, YandexMapsAdapter
from src.config import BASE_DIR, SEARCH_QUERIES, Settings
from src.database import CRM_STATUSES, LeadsDatabase
from src.exporter import export_crm_xlsx_bytes

settings = Settings()
settings.ensure_dirs()

if sys.stdout is None or sys.stderr is None:
    _log_file = open(settings.data_dir / "web_app.log", "a", encoding="utf-8")
    if sys.stdout is None:
        sys.stdout = _log_file
    if sys.stderr is None:
        sys.stderr = _log_file

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("web_app")

db = LeadsDatabase(settings.data_dir / "leads.db")
if not settings.master_url:
    migrated = db.migrate_from_jsonl(settings.checkpoints_dir / "records.jsonl", only_without_website=True)
    if migrated:
        logger.info("Импортировано %d записей из чекпоинта в SQLite (%s)", migrated, db.db_path)

_UDP_DISCOVERY_PORT = 8766
_DISCOVERY_MAGIC = b"LEADPARSER_DISCOVER"
_GITHUB_ARCHIVE_URL = "https://github.com/Maratykh/tilers-parser-minsk/archive/refs/heads/main.zip"

_scrape_lock = threading.Lock()
_scrape_cancel_event = threading.Event()
_scrape_state: dict[str, Any] = {
    "running": False,
    "progress": 0,
    "current_source": "",
    "message": "Готов к запуску",
    "collected": 0,
    "inserted": 0,
    "merged": 0,
    "excluded_with_site": 0,
    "errors": {},
    "finished_at": "",
}

_sync_lock = threading.Lock()
_sync_state: dict[str, Any] = {
    "master_online": False,
    "last_sync_at": "",
    "last_sync_error": "",
}
_stop_bg_event = threading.Event()
_server_port = 8765


def _get_lan_ip() -> str:
    candidates: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                candidates.append(ip)
    except Exception:
        pass
    for prefix in ("192.168.", "172."):
        for ip in candidates:
            if ip.startswith(prefix):
                return ip
    if candidates:
        return candidates[0]
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def _persist_master_url_to_env(new_url: str) -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    try:
        lines = env_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        out = [ln for ln in lines if not ln.strip().startswith("MASTER_URL=")]
        out.append(f"MASTER_URL={new_url}")
        env_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    except Exception as exc:
        logger.warning("Не удалось обновить MASTER_URL в .env: %s", exc)


def _discover_master_url(timeout: float = 1.5) -> str:
    """Broadcast UDP discovery packet on local Wi-Fi to locate the Master PC even if its IP changed."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(timeout)
            sock.sendto(_DISCOVERY_MAGIC, ("255.255.255.255", _UDP_DISCOVERY_PORT))
            data, _addr = sock.recvfrom(1024)
            info = json.loads(data.decode("utf-8"))
            found_url = (info.get("url") or "").strip().rstrip("/")
            if found_url.startswith("http"):
                return found_url
    except Exception:
        pass
    return ""


def _udp_responder_loop() -> None:
    """Listen on UDP 8766 on Master PC and reply with our current LAN URL."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", _UDP_DISCOVERY_PORT))
            sock.settimeout(1.0)
            while not _stop_bg_event.is_set():
                try:
                    data, addr = sock.recvfrom(512)
                    if data.strip() == _DISCOVERY_MAGIC:
                        reply = json.dumps(
                            {
                                "url": f"http://{_get_lan_ip()}:{_server_port}",
                                "host": socket.gethostname(),
                            }
                        ).encode("utf-8")
                        sock.sendto(reply, addr)
                except socket.timeout:
                    continue
                except Exception:
                    continue
    except Exception as exc:
        logger.warning("UDP автопоиск на порту %d не запущен: %s", _UDP_DISCOVERY_PORT, exc)


def sync_with_master() -> dict[str, Any]:
    """Perform offline-safe two-way sync with Master PC, with UDP IP auto-rediscovery."""
    if not settings.master_url:
        return {"ok": False, "reason": "not_worker"}

    with _sync_lock:
        payload = db.export_sync_payload()
        try:
            resp = requests.post(f"{settings.master_url}/api/sync", json=payload, timeout=8)
            resp.raise_for_status()
        except Exception as first_exc:
            # Try UDP auto-discovery in case router assigned Master PC a new IP
            new_url = _discover_master_url(timeout=1.5)
            if new_url and new_url != settings.master_url:
                try:
                    resp = requests.post(f"{new_url}/api/sync", json=payload, timeout=8)
                    resp.raise_for_status()
                    logger.info("Автопоиск нашёл новый IP главного ПК: %s -> %s", settings.master_url, new_url)
                    settings.master_url = new_url
                    _persist_master_url_to_env(new_url)
                except Exception as second_exc:
                    _sync_state["master_online"] = False
                    _sync_state["last_sync_error"] = str(second_exc)
                    return {"ok": False, "error": str(second_exc)}
            else:
                _sync_state["master_online"] = False
                _sync_state["last_sync_error"] = str(first_exc)
                return {"ok": False, "error": str(first_exc)}

        remote = resp.json()
        res = db.apply_sync_payload(
            remote.get("leads") or [],
            remote.get("settings"),
            remote.get("blacklist"),
            remote.get("niches"),
        )
        _sync_state["master_online"] = True
        _sync_state["last_sync_at"] = time.strftime("%H:%M:%S")
        _sync_state["last_sync_error"] = ""
        return {"ok": True, "inserted": res["inserted"], "updated": res["updated"]}


def _trigger_async_sync() -> None:
    if settings.master_url:
        threading.Thread(target=sync_with_master, daemon=True).start()


def _background_sync_loop() -> None:
    while not _stop_bg_event.is_set():
        if settings.master_url:
            sync_with_master()
        _stop_bg_event.wait(15.0)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _stop_bg_event.clear()
    if settings.master_url:
        threading.Thread(target=_background_sync_loop, daemon=True).start()
    else:
        threading.Thread(target=_udp_responder_loop, daemon=True).start()
    yield
    _stop_bg_event.set()


app = FastAPI(title="LeadParser CRM — Минск", version="2.3.0", lifespan=lifespan)


class ScrapeRequest(BaseModel):
    sources: list[str] = Field(default_factory=lambda: ["kufar", "yandex", "onliner"])
    keywords: str = ", ".join(SEARCH_QUERIES)
    niche: str = "Плиточники"
    limit: int = Field(default=15, ge=1, le=200)
    only_without_website: bool = True
    skip_solo: bool = False
    resume: bool = True
    headless: bool = True


class NicheCreateRequest(BaseModel):
    name: str
    keywords: str = ""


class LeadUpdateRequest(BaseModel):
    crm_status: str | None = None
    assignee: str | None = None
    notes: str | None = None
    is_new: bool | None = None


class SettingsUpdateRequest(BaseModel):
    message_template: str | None = None
    tg_bot_token: str | None = None
    tg_chat_id: str | None = None


class BlacklistAddRequest(BaseModel):
    lead_id: int | None = None
    phone: str = ""
    instagram: str = ""
    source_url: str = ""
    name: str = ""
    reason: str = "Посредник / отказ"


class SyncPayloadRequest(BaseModel):
    leads: list[dict[str, Any]] = Field(default_factory=list)
    niches: list[dict[str, str]] = Field(default_factory=list)
    blacklist: list[dict[str, Any]] = Field(default_factory=list)
    settings: dict[str, str] | None = None


def _send_telegram_notification(new_leads: list[dict[str, Any]]) -> None:
    if not new_leads:
        return
    cfg = db.get_settings()
    token = (cfg.get("tg_bot_token") or "").strip()
    chat_id = (cfg.get("tg_chat_id") or "").strip()
    if not token or not chat_id:
        return

    lines = [f"🔔 Найдено новых контактов (без сайта): {len(new_leads)}"]
    for lead in new_leads[:10]:
        phone = lead.get("phone_primary") or "без телефона"
        srcs = ", ".join(lead.get("sources") or [])
        prio = "🔥 " if lead.get("priority") == "Горячий" else ""
        lines.append(f"• {prio}{lead.get('name')} ({srcs}) — {phone}\n  {lead.get('source_url')}")
    if len(new_leads) > 10:
        lines.append(f"... и ещё {len(new_leads) - 10} в веб-панели.")

    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": "\n".join(lines), "disable_web_page_preview": True},
            timeout=10,
        )
    except Exception as exc:
        logger.warning("Не удалось отправить уведомление в Telegram: %s", exc)


def _run_scrape_job(req: ScrapeRequest) -> None:
    queries = [q.strip() for q in req.keywords.replace("\n", ",").split(",") if q.strip()]
    if not queries:
        queries = list(SEARCH_QUERIES)

    run_settings = Settings()
    run_settings.headless = req.headless
    run_settings.ensure_dirs()

    adapter_map = {
        "kufar": KufarAdapter(run_settings),
        "yandex": YandexMapsAdapter(run_settings),
        "onliner": OnlinerAdapter(run_settings),
        "2gis": TwoGisAdapter(run_settings),
        "instagram": InstagramAdapter(run_settings),
    }

    selected = [s.lower().strip() for s in req.sources if s.lower().strip() in adapter_map]
    total_sources = max(len(selected), 1)
    niche_name = (req.niche or "Плиточники").strip() or "Плиточники"
    db.save_niche(niche_name, req.keywords)
    seen_urls = db.get_known_urls(niche=niche_name) if req.resume else set()

    total_collected = 0
    total_inserted = 0
    total_merged = 0
    total_excluded = 0
    all_new_leads: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    cleared_old = False
    expected_total = max(req.limit * total_sources, 1)

    try:
        for src_key in selected:
            if _scrape_cancel_event.is_set():
                break
            with _scrape_lock:
                _scrape_state["current_source"] = src_key
                _scrape_state["progress"] = max(5, min(95, int((total_collected / expected_total) * 90) + 5))
                _scrape_state["message"] = f"[{niche_name}] Сбор с площадки: {src_key}..."

            def _handle_record(rec) -> None:
                nonlocal total_collected, total_inserted, total_merged, total_excluded, cleared_old
                total_collected += 1
                if rec.source_url:
                    seen_urls.add(rec.source_url)

                passes_site_filter = (not req.only_without_website) or (not (rec.website or "").strip())
                mark_old = (not cleared_old) and passes_site_filter
                res = db.upsert_records(
                    [rec],
                    only_without_website=req.only_without_website,
                    mark_previous_old=mark_old,
                    niche=niche_name,
                    skip_solo=req.skip_solo,
                )
                if mark_old:
                    cleared_old = True

                total_inserted += res["inserted"]
                total_merged += res["merged"]
                total_excluded += res["excluded_with_site"]
                all_new_leads.extend(res["new_leads"])

                with _scrape_lock:
                    _scrape_state["collected"] = total_collected
                    _scrape_state["inserted"] = total_inserted
                    _scrape_state["merged"] = total_merged
                    _scrape_state["excluded_with_site"] = total_excluded
                    _scrape_state["progress"] = max(5, min(95, int((total_collected / expected_total) * 90) + 5))
                    _scrape_state["message"] = (
                        f"[{niche_name}] Сбор ({src_key}): обработано {total_collected}, добавлено новых: {total_inserted}..."
                    )

                if settings.master_url and total_inserted > 0 and (total_inserted % 5 == 0):
                    _trigger_async_sync()

            adapter = adapter_map[src_key]
            try:
                extra_kwargs: dict[str, Any] = {}
                if src_key == "yandex":
                    extra_kwargs["skip_with_website"] = req.only_without_website
                adapter.collect(
                    queries=queries,
                    limit=req.limit,
                    seen_urls=seen_urls,
                    on_record=_handle_record,
                    should_stop=_scrape_cancel_event.is_set,
                    **extra_kwargs,
                )
            except Exception as exc:
                logger.error("Ошибка источника %s: %s", src_key, exc)
                errors[src_key] = str(exc)

            with _scrape_lock:
                _scrape_state["errors"] = dict(errors)

        if settings.master_url:
            sync_with_master()
        else:
            _send_telegram_notification(all_new_leads)
    finally:
        was_cancelled = _scrape_cancel_event.is_set()
        with _scrape_lock:
            _scrape_state["running"] = False
            _scrape_state["progress"] = 100
            _scrape_state["current_source"] = ""
            _scrape_state["finished_at"] = time.strftime("%H:%M:%S")
            prefix = "Сбор остановлен пользователем!" if was_cancelled else "Готово!"
            _scrape_state["message"] = (
                f"{prefix} Собрано: {total_collected}, новых в базе: {total_inserted}, "
                f"обновлено: {total_merged}, отсеяно с сайтом: {total_excluded}"
            )


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html_file = BASE_DIR / "src" / "web" / "index.html"
    return HTMLResponse(content=html_file.read_text(encoding="utf-8"))


@app.get("/api/niches")
def api_list_niches() -> dict[str, Any]:
    return {"niches": db.list_niches()}


@app.post("/api/niches")
def api_create_niche(payload: NicheCreateRequest) -> dict[str, Any]:
    try:
        niche = db.save_niche(payload.name, payload.keywords)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _trigger_async_sync()
    return {"niche": niche, "niches": db.list_niches()}


@app.post("/api/niches/clear")
def api_clear_niche(niche: str = Query("")) -> dict[str, Any]:
    cleared = db.clear_niche_leads(niche=niche)
    _trigger_async_sync()
    return {"cleared": cleared, "stats": db.get_stats(niche=niche)}


@app.delete("/api/niches/{name}")
def api_delete_niche(name: str) -> dict[str, Any]:
    ok = db.delete_niche(name)
    if not ok:
        raise HTTPException(status_code=404, detail="Вкладка не найдена")
    _trigger_async_sync()
    return {"deleted": True, "niches": db.list_niches()}


@app.get("/api/leads")
def api_list_leads(
    only_new: bool = Query(False),
    only_with_phone: bool = Query(False),
    only_hot: bool = Query(False),
    only_business: bool = Query(False),
    only_without_website: bool = Query(True),
    entity_type: str = Query(""),
    crm_status: str = Query(""),
    assignee: str = Query(""),
    source: str = Query(""),
    niche: str = Query(""),
    sort_by: str = Query("priority"),
    search: str = Query(""),
) -> dict[str, Any]:
    leads = db.list_leads(
        only_new=only_new,
        only_with_phone=only_with_phone,
        only_hot=only_hot,
        only_business=only_business,
        entity_type=entity_type,
        crm_status=crm_status,
        assignee=assignee,
        source=source,
        niche=niche,
        search=search,
        sort_by=sort_by,
        only_without_website=only_without_website,
    )
    return {
        "leads": leads,
        "stats": db.get_stats(niche=niche, only_without_website=only_without_website),
        "niches": db.list_niches(only_without_website=only_without_website),
        "statuses": list(CRM_STATUSES),
    }


@app.get("/api/blacklist")
def api_list_blacklist() -> dict[str, Any]:
    return {"items": db.list_blacklist()}


@app.post("/api/blacklist")
def api_add_blacklist(payload: BlacklistAddRequest) -> dict[str, Any]:
    entry = db.add_to_blacklist(
        lead_id=payload.lead_id,
        phone=payload.phone,
        instagram=payload.instagram,
        source_url=payload.source_url,
        name=payload.name,
        reason=payload.reason or "Чёрный список",
    )
    _trigger_async_sync()
    return {"entry": entry, "stats": db.get_stats()}


@app.delete("/api/blacklist/{bl_id}")
def api_remove_blacklist(bl_id: int) -> dict[str, Any]:
    ok = db.remove_from_blacklist(bl_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Запись в чёрном списке не найдена")
    return {"deleted": True, "stats": db.get_stats()}


@app.post("/api/sync")
def api_sync_master(payload: SyncPayloadRequest) -> dict[str, Any]:
    """Master endpoint: merges worker's offline changes/leads/blacklist/niches and returns updated state."""
    res = db.apply_sync_payload(payload.leads, payload.settings, payload.blacklist, payload.niches)
    if res["new_leads"] and not settings.master_url:
        _send_telegram_notification(res["new_leads"])
    return db.export_sync_payload()


@app.post("/api/sync/now")
def api_sync_now() -> dict[str, Any]:
    if not settings.master_url:
        return {"ok": True, "mode": "master"}
    result = sync_with_master()
    result.update(api_network_info())
    return result


@app.patch("/api/leads/{lead_id}")
def api_update_lead(lead_id: int, payload: LeadUpdateRequest) -> dict[str, Any]:
    try:
        updated = db.update_lead(
            lead_id=lead_id,
            crm_status=payload.crm_status,
            assignee=payload.assignee,
            notes=payload.notes,
            is_new=int(payload.is_new) if payload.is_new is not None else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Контакт не найден")
    _trigger_async_sync()
    return {"lead": updated, "stats": db.get_stats()}


@app.delete("/api/leads/{lead_id}")
def api_delete_lead(lead_id: int) -> dict[str, Any]:
    ok = db.delete_lead(lead_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Контакт не найден")
    _trigger_async_sync()
    return {"deleted": True, "stats": db.get_stats()}


@app.post("/api/leads/clear-new")
def api_clear_new(niche: str = Query("")) -> dict[str, Any]:
    db.clear_new_flags(niche=niche)
    _trigger_async_sync()
    return {"ok": True, "stats": db.get_stats(niche=niche)}


@app.get("/api/settings")
def api_get_settings() -> dict[str, str]:
    return db.get_settings()


@app.put("/api/settings")
def api_save_settings(payload: SettingsUpdateRequest) -> dict[str, str]:
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    res = db.save_settings(updates)
    _trigger_async_sync()
    return res


@app.post("/api/scrape/start")
def api_start_scrape(req: ScrapeRequest) -> dict[str, Any]:
    if not req.sources:
        raise HTTPException(status_code=400, detail="Выберите хотя бы один источник")
    with _scrape_lock:
        if _scrape_state["running"]:
            raise HTTPException(status_code=409, detail="Сбор уже выполняется")
        _scrape_cancel_event.clear()
        _scrape_state.update(
            {
                "running": True,
                "progress": 5,
                "current_source": req.sources[0],
                "message": "Запуск парсера...",
                "collected": 0,
                "inserted": 0,
                "merged": 0,
                "excluded_with_site": 0,
                "errors": {},
                "finished_at": "",
            }
        )
    thread = threading.Thread(target=_run_scrape_job, args=(req,), daemon=True)
    thread.start()
    return {"started": True}


@app.post("/api/scrape/cancel")
def api_cancel_scrape() -> dict[str, Any]:
    _scrape_cancel_event.set()
    with _scrape_lock:
        if _scrape_state["running"]:
            _scrape_state["message"] = "Остановка сбора (сохраняем уже найденное)..."
    return {"cancelling": True}


@app.get("/api/scrape/status")
def api_scrape_status() -> dict[str, Any]:
    with _scrape_lock:
        return dict(_scrape_state)


@app.get("/api/export/xlsx")
def api_export_xlsx(
    only_new: bool = Query(False),
    only_with_phone: bool = Query(False),
    only_hot: bool = Query(False),
    only_business: bool = Query(False),
    only_without_website: bool = Query(True),
    entity_type: str = Query(""),
    crm_status: str = Query(""),
    assignee: str = Query(""),
    source: str = Query(""),
    niche: str = Query(""),
    sort_by: str = Query("priority"),
    search: str = Query(""),
) -> Response:
    leads = db.list_leads(
        only_new=only_new,
        only_with_phone=only_with_phone,
        only_hot=only_hot,
        only_business=only_business,
        entity_type=entity_type,
        crm_status=crm_status,
        assignee=assignee,
        source=source,
        niche=niche,
        search=search,
        sort_by=sort_by,
        only_without_website=only_without_website,
    )
    xlsx_bytes = export_crm_xlsx_bytes(leads)
    filename = f"leads_minsk_{time.strftime('%Y%m%d_%H%M')}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/network-info")
def api_network_info() -> dict[str, Any]:
    lan_ip = _get_lan_ip()
    return {
        "lan_ip": lan_ip,
        "port": str(_server_port),
        "share_url": f"http://{lan_ip}:{_server_port}",
        "mode": "worker" if settings.master_url else "master",
        "master_url": settings.master_url,
        "master_online": _sync_state["master_online"],
        "last_sync_at": _sync_state["last_sync_at"],
    }


@app.post("/api/system/self-update")
def api_self_update() -> dict[str, Any]:
    """Update code from Master PC (if worker) or GitHub without touching .env or data/leads.db."""
    zip_bytes: bytes | None = None
    source_used = ""

    if settings.master_url:
        try:
            r = requests.get(f"{settings.master_url}/api/worker/bundle.zip", timeout=15)
            if r.status_code == 200:
                zip_bytes = r.content
                source_used = f"Master PC ({settings.master_url})"
        except Exception:
            discovered = _discover_master_url(timeout=1.5)
            if discovered:
                try:
                    r = requests.get(f"{discovered}/api/worker/bundle.zip", timeout=15)
                    if r.status_code == 200:
                        zip_bytes = r.content
                        source_used = f"Master PC ({discovered})"
                        settings.master_url = discovered
                        _persist_master_url_to_env(discovered)
                except Exception:
                    pass

    if zip_bytes is None:
        try:
            r = requests.get(_GITHUB_ARCHIVE_URL, timeout=25)
            r.raise_for_status()
            zip_bytes = r.content
            source_used = "GitHub (main)"
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Не удалось скачать обновление: {exc}") from exc

    allowed_roots = {"main.py", "web_app.py", "start.bat", "requirements.txt", ".env.example", "README.md"}
    old_req = (BASE_DIR / "requirements.txt").read_text(encoding="utf-8", errors="ignore") if (BASE_DIR / "requirements.txt").exists() else ""
    updated_files = 0

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/")
            # Strip GitHub archive top-level folder prefix if present
            if "/" in rel and rel.split("/")[0].endswith("-main"):
                rel = rel.split("/", 1)[1]
            if rel in allowed_roots or rel.startswith("src/"):
                target = BASE_DIR / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(zf.read(info.filename))
                updated_files += 1

    new_req = (BASE_DIR / "requirements.txt").read_text(encoding="utf-8", errors="ignore") if (BASE_DIR / "requirements.txt").exists() else ""
    if new_req != old_req:
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(BASE_DIR / "requirements.txt")], check=False)
        except Exception as exc:
            logger.warning("pip install предупреждение: %s", exc)

    def _delayed_restart() -> None:
        time.sleep(0.8)
        bat_path = BASE_DIR / "start.bat"
        if bat_path.exists():
            subprocess.Popen(
                ["cmd", "/c", "timeout", "/t", "2", ">nul", "&", "start", "", str(bat_path)],
                cwd=str(BASE_DIR),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        os._exit(0)

    threading.Thread(target=_delayed_restart, daemon=True).start()
    return {"ok": True, "updated_files": updated_files, "source": source_used, "restarting": True}


@app.get("/api/worker/bundle.zip")
def api_worker_bundle() -> Response:
    buf = io.BytesIO()
    include_files = ["main.py", "web_app.py", "start.bat", "requirements.txt", ".env.example", "README.md"]
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname in include_files:
            fpath = BASE_DIR / fname
            if fpath.exists():
                zf.write(fpath, arcname=fname)
        src_dir = BASE_DIR / "src"
        for fpath in src_dir.rglob("*"):
            if fpath.is_file() and "__pycache__" not in fpath.parts and fpath.suffix != ".pyc":
                zf.write(fpath, arcname=str(fpath.relative_to(BASE_DIR)))
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="leadparser_bundle.zip"'},
    )


@app.get("/api/worker/installer.bat")
def api_worker_installer(request: Request) -> Response:
    host_hdr = request.headers.get("host", "").strip()
    if host_hdr and not host_hdr.startswith(("127.0.0.1", "localhost")):
        master_url = f"http://{host_hdr}"
    else:
        master_url = f"http://{_get_lan_ip()}:{_server_port}"

    bat = f"""@echo off
title LeadParser CRM Installer
set "MASTER_URL={master_url}"
set "INSTALL_DIR=%USERPROFILE%\\LeadParser"

echo ==================================================
echo  LeadParser CRM - Installing on this PC
echo  Master DB: %MASTER_URL%
echo ==================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [1/5] Python not found. Installing Python 3.12 via winget...
    winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
    echo Please close this window and run setup_leadparser.bat again after Python finishes installing.
    pause
    exit /b 1
)

echo [1/5] Downloading project files from %MASTER_URL% ...
if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "Invoke-WebRequest -Uri '%MASTER_URL%/api/worker/bundle.zip' -OutFile '%TEMP%\\lp_bundle.zip' -UseBasicParsing; Expand-Archive -Path '%TEMP%\\lp_bundle.zip' -DestinationPath '%INSTALL_DIR%' -Force; Remove-Item '%TEMP%\\lp_bundle.zip' -Force"
if errorlevel 1 (
    echo ERROR: Could not connect to %MASTER_URL%. Make sure the Master PC is turned on and on the same Wi-Fi.
    pause
    exit /b 1
)

cd /d "%INSTALL_DIR%"

if not exist ".venv\\Scripts\\python.exe" (
    echo [2/5] Creating virtual environment...
    python -m venv .venv
)

echo [3/5] Installing Python dependencies...
call .venv\\Scripts\\activate.bat
pip install -r requirements.txt

echo [4/5] Installing Chromium browser for Yandex Maps / Onliner...
playwright install chromium

echo [5/5] Configuring MASTER_URL=%MASTER_URL% and Desktop shortcut...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$envPath='%INSTALL_DIR%\\.env'; if (!(Test-Path $envPath)) {{ Copy-Item '%INSTALL_DIR%\\.env.example' $envPath }}; $lines = Get-Content $envPath | Where-Object {{ $_ -notmatch '^MASTER_URL=' -and $_ -notmatch '^HEADLESS=' }}; $lines += 'HEADLESS=true'; $lines += 'MASTER_URL=%MASTER_URL%'; Set-Content -Path $envPath -Value $lines -Encoding ASCII"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$ws = New-Object -ComObject WScript.Shell; $lnk = $ws.CreateShortcut([Environment]::GetFolderPath('Desktop') + '\\LeadParser CRM.lnk'); $lnk.TargetPath = '%INSTALL_DIR%\\start.bat'; $lnk.WorkingDirectory = '%INSTALL_DIR%'; $lnk.IconLocation = 'shell32.dll,22'; $lnk.Save()"

echo.
echo Done! Launching LeadParser CRM...
start "" "%INSTALL_DIR%\\start.bat"
"""
    return Response(
        content=bat.replace("\n", "\r\n").encode("ascii"),
        media_type="application/octet-stream",
        headers={"Content-Disposition": 'attachment; filename="setup_leadparser.bat"'},
    )


def _is_port_open(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def main() -> None:
    global _server_port
    parser = argparse.ArgumentParser(description="LeadParser CRM Local Web Server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    _server_port = args.port

    local_url = f"http://127.0.0.1:{args.port}"
    if _is_port_open("127.0.0.1", args.port):
        if not args.no_browser:
            webbrowser.open(local_url)
        return

    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(local_url)).start()

    uvicorn.run(app, host=args.host, port=args.port, log_level="info", use_colors=False)


if __name__ == "__main__":
    main()
