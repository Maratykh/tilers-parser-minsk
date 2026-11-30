from __future__ import annotations

import argparse
import logging
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from src.adapters import InstagramAdapter, KufarAdapter, YandexMapsAdapter
from src.config import BASE_DIR, SEARCH_QUERIES, Settings
from src.database import CRM_STATUSES, LeadsDatabase
from src.exporter import export_crm_xlsx_bytes

settings = Settings()
settings.ensure_dirs()

# Safe logging for pythonw.exe (no console window -> sys.stdout may be None)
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
# Migrate legacy JSONL checkpoint once if DB is empty
migrated = db.migrate_from_jsonl(settings.checkpoints_dir / "records.jsonl", only_without_website=True)
if migrated:
    logger.info("Импортировано %d записей из чекпоинта в SQLite (%s)", migrated, db.db_path)

app = FastAPI(title="LeadParser CRM — Минск", version="2.0.0")

_scrape_lock = threading.Lock()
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


class ScrapeRequest(BaseModel):
    sources: list[str] = Field(default_factory=lambda: ["kufar", "yandex"])
    keywords: str = ", ".join(SEARCH_QUERIES)
    limit: int = Field(default=15, ge=1, le=200)
    only_without_website: bool = True
    resume: bool = True
    headless: bool = True


class LeadUpdateRequest(BaseModel):
    crm_status: str | None = None
    assignee: str | None = None
    notes: str | None = None
    is_new: bool | None = None


class SettingsUpdateRequest(BaseModel):
    message_template: str | None = None
    tg_bot_token: str | None = None
    tg_chat_id: str | None = None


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
        lines.append(f"• {lead.get('name')} ({srcs}) — {phone}\n  {lead.get('source_url')}")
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
        "instagram": InstagramAdapter(run_settings),
    }

    selected = [s.lower().strip() for s in req.sources if s.lower().strip() in adapter_map]
    total_sources = max(len(selected), 1)
    seen_urls = db.get_known_urls() if req.resume else set()

    total_collected = 0
    total_inserted = 0
    total_merged = 0
    total_excluded = 0
    all_new_leads: list[dict[str, Any]] = []
    errors: dict[str, str] = {}

    try:
        for idx, src_key in enumerate(selected):
            with _scrape_lock:
                _scrape_state["current_source"] = src_key
                _scrape_state["progress"] = int((idx / total_sources) * 90) + 5
                _scrape_state["message"] = f"Сбор с площадки: {src_key}..."

            adapter = adapter_map[src_key]
            try:
                items = adapter.collect(queries=queries, limit=req.limit, seen_urls=seen_urls)
                total_collected += len(items)
                seen_urls.update(r.source_url for r in items if r.source_url)

                res = db.upsert_records(
                    items,
                    only_without_website=req.only_without_website,
                    mark_previous_old=(idx == 0),
                )
                total_inserted += res["inserted"]
                total_merged += res["merged"]
                total_excluded += res["excluded_with_site"]
                all_new_leads.extend(res["new_leads"])
            except Exception as exc:
                logger.error("Ошибка источника %s: %s", src_key, exc)
                errors[src_key] = str(exc)

            with _scrape_lock:
                _scrape_state["collected"] = total_collected
                _scrape_state["inserted"] = total_inserted
                _scrape_state["merged"] = total_merged
                _scrape_state["excluded_with_site"] = total_excluded
                _scrape_state["errors"] = dict(errors)

        _send_telegram_notification(all_new_leads)
    finally:
        with _scrape_lock:
            _scrape_state["running"] = False
            _scrape_state["progress"] = 100
            _scrape_state["current_source"] = ""
            _scrape_state["finished_at"] = time.strftime("%H:%M:%S")
            _scrape_state["message"] = (
                f"Готово! Собрано: {total_collected}, новых в базе: {total_inserted}, "
                f"обновлено: {total_merged}, отсеяно с сайтом: {total_excluded}"
            )


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html_file = BASE_DIR / "src" / "web" / "index.html"
    return HTMLResponse(content=html_file.read_text(encoding="utf-8"))


@app.get("/api/leads")
def api_list_leads(
    only_new: bool = Query(False),
    only_with_phone: bool = Query(False),
    entity_type: str = Query(""),
    crm_status: str = Query(""),
    assignee: str = Query(""),
    search: str = Query(""),
) -> dict[str, Any]:
    leads = db.list_leads(
        only_new=only_new,
        only_with_phone=only_with_phone,
        entity_type=entity_type,
        crm_status=crm_status,
        assignee=assignee,
        search=search,
        only_without_website=True,
    )
    return {"leads": leads, "stats": db.get_stats(), "statuses": list(CRM_STATUSES)}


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
    return {"lead": updated, "stats": db.get_stats()}


@app.delete("/api/leads/{lead_id}")
def api_delete_lead(lead_id: int) -> dict[str, Any]:
    ok = db.delete_lead(lead_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Контакт не найден")
    return {"deleted": True, "stats": db.get_stats()}


@app.post("/api/leads/clear-new")
def api_clear_new() -> dict[str, Any]:
    db.clear_new_flags()
    return {"ok": True, "stats": db.get_stats()}


@app.get("/api/settings")
def api_get_settings() -> dict[str, str]:
    return db.get_settings()


@app.put("/api/settings")
def api_save_settings(payload: SettingsUpdateRequest) -> dict[str, str]:
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    return db.save_settings(updates)


@app.post("/api/scrape/start")
def api_start_scrape(req: ScrapeRequest) -> dict[str, Any]:
    if not req.sources:
        raise HTTPException(status_code=400, detail="Выберите хотя бы один источник")
    with _scrape_lock:
        if _scrape_state["running"]:
            raise HTTPException(status_code=409, detail="Сбор уже выполняется")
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


@app.get("/api/scrape/status")
def api_scrape_status() -> dict[str, Any]:
    with _scrape_lock:
        return dict(_scrape_state)


@app.get("/api/export/xlsx")
def api_export_xlsx(
    only_new: bool = Query(False),
    only_with_phone: bool = Query(False),
    entity_type: str = Query(""),
    crm_status: str = Query(""),
    search: str = Query(""),
) -> Response:
    leads = db.list_leads(
        only_new=only_new,
        only_with_phone=only_with_phone,
        entity_type=entity_type,
        crm_status=crm_status,
        search=search,
        only_without_website=True,
    )
    xlsx_bytes = export_crm_xlsx_bytes(leads)
    filename = f"leads_minsk_{time.strftime('%Y%m%d_%H%M')}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _get_lan_ip() -> str:
    # Prefer 192.168.x.x / 172.16-31.x.x local LAN addresses over VPN (e.g. 10.x.x.x)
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


_server_port = 8765


@app.get("/api/network-info")
def api_network_info() -> dict[str, str]:
    lan_ip = _get_lan_ip()
    return {
        "lan_ip": lan_ip,
        "port": str(_server_port),
        "share_url": f"http://{lan_ip}:{_server_port}",
    }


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
