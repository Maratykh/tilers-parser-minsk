from __future__ import annotations

import argparse
import io
import logging
import socket
import sys
import threading
import time
import webbrowser
import zipfile
from pathlib import Path
from typing import Any

import requests
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from src.adapters import InstagramAdapter, KufarAdapter, YandexMapsAdapter
from src.config import BASE_DIR, SEARCH_QUERIES, Settings
from src.database import CRM_STATUSES, LeadsDatabase
from src.exporter import export_crm_xlsx_bytes
from src.models import ContactRecord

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
if not settings.master_url:
    migrated = db.migrate_from_jsonl(settings.checkpoints_dir / "records.jsonl", only_without_website=True)
    if migrated:
        logger.info("Импортировано %d записей из чекпоинта в SQLite (%s)", migrated, db.db_path)

app = FastAPI(title="LeadParser CRM — Минск", version="2.1.0")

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


class BulkUpsertRequest(BaseModel):
    records: list[ContactRecord]
    only_without_website: bool = True
    mark_previous_old: bool = False


def _master_request(method: str, path: str, **kwargs: Any) -> requests.Response:
    url = f"{settings.master_url}{path}"
    try:
        resp = requests.request(method, url, timeout=20, **kwargs)
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Главный ПК ({settings.master_url}) недоступен: {exc}",
        ) from exc
    if resp.status_code >= 400:
        detail = resp.text
        try:
            detail = resp.json().get("detail", detail)
        except Exception:
            pass
        raise HTTPException(status_code=resp.status_code, detail=detail)
    return resp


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

    seen_urls: set[str] = set()
    if req.resume:
        if settings.master_url:
            try:
                r = _master_request("GET", "/api/leads/known-urls")
                seen_urls = set(r.json().get("urls", []))
            except Exception as exc:
                logger.warning("Не удалось получить known-urls с главного ПК: %s", exc)
        else:
            seen_urls = db.get_known_urls()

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

                if settings.master_url:
                    resp = _master_request(
                        "POST",
                        "/api/leads/bulk-upsert",
                        json={
                            "records": [item.model_dump() for item in items],
                            "only_without_website": req.only_without_website,
                            "mark_previous_old": (idx == 0),
                        },
                    )
                    res = resp.json()
                else:
                    res = db.upsert_records(
                        items,
                        only_without_website=req.only_without_website,
                        mark_previous_old=(idx == 0),
                    )
                    all_new_leads.extend(res["new_leads"])

                total_inserted += res["inserted"]
                total_merged += res["merged"]
                total_excluded += res["excluded_with_site"]
            except Exception as exc:
                logger.error("Ошибка источника %s: %s", src_key, exc)
                errors[src_key] = str(exc)

            with _scrape_lock:
                _scrape_state["collected"] = total_collected
                _scrape_state["inserted"] = total_inserted
                _scrape_state["merged"] = total_merged
                _scrape_state["excluded_with_site"] = total_excluded
                _scrape_state["errors"] = dict(errors)

        if not settings.master_url:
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
    if settings.master_url:
        return _master_request(
            "GET",
            "/api/leads",
            params={
                "only_new": only_new,
                "only_with_phone": only_with_phone,
                "entity_type": entity_type,
                "crm_status": crm_status,
                "assignee": assignee,
                "search": search,
            },
        ).json()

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


@app.get("/api/leads/known-urls")
def api_known_urls() -> dict[str, list[str]]:
    if settings.master_url:
        return _master_request("GET", "/api/leads/known-urls").json()
    return {"urls": sorted(db.get_known_urls())}


@app.post("/api/leads/bulk-upsert")
def api_bulk_upsert(payload: BulkUpsertRequest) -> dict[str, Any]:
    if settings.master_url:
        return _master_request("POST", "/api/leads/bulk-upsert", json=payload.model_dump()).json()
    res = db.upsert_records(
        payload.records,
        only_without_website=payload.only_without_website,
        mark_previous_old=payload.mark_previous_old,
    )
    _send_telegram_notification(res["new_leads"])
    return {
        "inserted": res["inserted"],
        "merged": res["merged"],
        "excluded_with_site": res["excluded_with_site"],
    }


@app.patch("/api/leads/{lead_id}")
def api_update_lead(lead_id: int, payload: LeadUpdateRequest) -> dict[str, Any]:
    if settings.master_url:
        return _master_request("PATCH", f"/api/leads/{lead_id}", json=payload.model_dump()).json()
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
    if settings.master_url:
        return _master_request("DELETE", f"/api/leads/{lead_id}").json()
    ok = db.delete_lead(lead_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Контакт не найден")
    return {"deleted": True, "stats": db.get_stats()}


@app.post("/api/leads/clear-new")
def api_clear_new() -> dict[str, Any]:
    if settings.master_url:
        return _master_request("POST", "/api/leads/clear-new").json()
    db.clear_new_flags()
    return {"ok": True, "stats": db.get_stats()}


@app.get("/api/settings")
def api_get_settings() -> dict[str, str]:
    if settings.master_url:
        return _master_request("GET", "/api/settings").json()
    return db.get_settings()


@app.put("/api/settings")
def api_save_settings(payload: SettingsUpdateRequest) -> dict[str, str]:
    if settings.master_url:
        return _master_request("PUT", "/api/settings", json=payload.model_dump()).json()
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
    assignee: str = Query(""),
    search: str = Query(""),
) -> Response:
    if settings.master_url:
        resp = _master_request(
            "GET",
            "/api/export/xlsx",
            params={
                "only_new": only_new,
                "only_with_phone": only_with_phone,
                "entity_type": entity_type,
                "crm_status": crm_status,
                "assignee": assignee,
                "search": search,
            },
        )
        return Response(
            content=resp.content,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": resp.headers.get("Content-Disposition", 'attachment; filename="leads.xlsx"')},
        )

    leads = db.list_leads(
        only_new=only_new,
        only_with_phone=only_with_phone,
        entity_type=entity_type,
        crm_status=crm_status,
        assignee=assignee,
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
        "mode": "worker" if settings.master_url else "master",
        "master_url": settings.master_url,
    }


@app.get("/api/worker/bundle.zip")
def api_worker_bundle() -> Response:
    """Package project code as a clean zip so neighbor's PC installs without git."""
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
    """Return a 1-click Windows .bat installer configured with this Master PC URL."""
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

echo [4/5] Installing Chromium browser for Yandex Maps...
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
