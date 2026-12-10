"""On-demand, ingress-only Chromium/VNC session capture for 5ka.ru."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

from pyaterochka_mcp.capture import update_config_from_request
from pyaterochka_mcp.config import config_dir, load_config, save_config
from pyaterochka_mcp.browser_bridge import CDPSession, find_page_target, set_shared_session

from ha_options import save_session_options

LOGGER = logging.getLogger("pyaterochka_mcp_ha.browser")
PROFILE_DIR = config_dir() / "browser-profile"
DISPLAY = ":99"


class BrowserRuntime:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.config_lock = asyncio.Lock()
        self.processes: list[subprocess.Popen[bytes]] = []
        self.cdp: CDPSession | None = None
        self.cookie_task: asyncio.Task[None] | None = None
        self.capture_tasks: set[asyncio.Task[None]] = set()
        self.requests: dict[str, dict[str, Any]] = {}
        self.extra_headers: dict[str, dict[str, str]] = {}

    @property
    def running(self) -> bool:
        return bool(self.processes) and all(process.poll() is None for process in self.processes)

    def _spawn(self, args: list[str], *, env: dict[str, str] | None = None) -> None:
        process = subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        self.processes.append(process)

    async def start(self) -> dict[str, Any]:
        async with self.lock:
            if self.running:
                return await self.status()
            await self._stop_processes()
            PROFILE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(PROFILE_DIR, 0o700)
            browser_env = os.environ.copy()
            browser_env["DISPLAY"] = DISPLAY
            self._spawn(
                ["Xvfb", DISPLAY, "-screen", "0", "1280x900x24", "-nolisten", "tcp", "-ac"],
                env=browser_env,
            )
            await asyncio.sleep(0.5)
            self._require_alive("Xvfb")
            self._spawn(["openbox", "--display", DISPLAY], env=browser_env)
            self._spawn(
                ["x11vnc", "-display", DISPLAY, "-localhost", "-rfbport", "5900", "-forever", "-shared", "-nopw", "-quiet"],
                env=browser_env,
            )
            self._spawn(["websockify", "127.0.0.1:6080", "127.0.0.1:5900"], env=browser_env)
            self._spawn(
                [
                    "chromium",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--remote-debugging-address=127.0.0.1",
                    "--remote-debugging-port=9222",
                    "--remote-allow-origins=*",
                    f"--user-data-dir={PROFILE_DIR}",
                    "--window-size=1280,900",
                    "--start-maximized",
                    "https://5ka.ru/",
                ],
                env=browser_env,
            )
            try:
                self.cdp = await self._connect_with_retry()
                set_shared_session(self.cdp)
                await self.cdp.command("Network.enable")
                await self.cdp.command("Page.enable")
                self.cookie_task = asyncio.create_task(self._sync_cookies_loop())
                config = load_config()
                config.transport = "chrome"
                save_config(config)
                return await self.status()
            except Exception:
                await self._stop_processes()
                raise

    def _require_alive(self, process_name: str) -> None:
        if not self.processes or self.processes[-1].poll() is not None:
            raise RuntimeError(f"Не удалось запустить {process_name}.")

    async def _connect_with_retry(self) -> CDPSession:
        last_error: Exception | None = None
        for _ in range(40):
            if self.processes[-1].poll() is not None:
                break
            try:
                target = await find_page_target()
                return await CDPSession(target["webSocketDebuggerUrl"], self._on_event).connect()
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                await asyncio.sleep(0.25)
        raise RuntimeError("Chromium запустился, но не открыл интерфейс управления.") from last_error

    def _on_event(self, method: str, params: dict[str, Any]) -> None:
        if method == "Network.requestWillBeSent":
            request_id = params.get("requestId")
            request = params.get("request")
            if not isinstance(request_id, str) or not isinstance(request, dict):
                return
            record: dict[str, Any] = {
                "url": str(request.get("url") or ""),
                "method": str(request.get("method") or "GET"),
                "headers": {
                    str(name): str(value)
                    for name, value in (request.get("headers") or {}).items()
                },
                "json_body": None,
            }
            post_data = request.get("postData")
            if isinstance(post_data, str):
                try:
                    record["json_body"] = json.loads(post_data)
                except json.JSONDecodeError:
                    pass
            self.requests[request_id] = record
            self._schedule_capture(record)
        elif method == "Network.requestWillBeSentExtraInfo":
            request_id = params.get("requestId")
            headers = params.get("headers")
            if not isinstance(request_id, str) or not isinstance(headers, dict):
                return
            extra = {str(name): str(value) for name, value in headers.items()}
            self.extra_headers[request_id] = extra
            record = self.requests.get(request_id)
            if record is not None:
                self._schedule_capture({**record, "headers": {**record["headers"], **extra}})

    def _schedule_capture(self, record: dict[str, Any]) -> None:
        task = asyncio.create_task(self._capture(record))
        self.capture_tasks.add(task)
        task.add_done_callback(self.capture_tasks.discard)

    async def _capture(self, record: dict[str, Any]) -> None:
        async with self.config_lock:
            config = load_config()
            changed = update_config_from_request(
                config,
                url=record["url"],
                method=record["method"],
                headers=record["headers"],
                json_body=record["json_body"],
            )
            if changed:
                config.transport = "chrome"
                save_config(config)

    async def _sync_cookies_loop(self) -> None:
        while self.running and self.cdp is not None:
            await asyncio.sleep(20)
            try:
                response = await self.cdp.command("Network.getAllCookies", timeout=5)
                cookies = response.get("cookies", [])
                captured = {
                    str(item["name"]): str(item.get("value") or "")
                    for item in cookies
                    if isinstance(item, dict)
                    and item.get("name")
                    and str(item.get("domain") or "").lstrip(".").lower().endswith("5ka.ru")
                }
                if captured:
                    async with self.config_lock:
                        config = load_config()
                        if config.cookies != captured:
                            config.cookies = captured
                            config.transport = "chrome"
                            save_config(config)
            except Exception:  # noqa: BLE001
                continue

    async def status(self) -> dict[str, Any]:
        config = load_config()
        return {
            "running": self.running,
            "transport": config.transport,
            "session_captured": config.has_browser_session(),
            "store_configured": bool(config.store_id),
            "delivery_configured": config.location.is_set(),
            "cookie_count": len(config.cookies),
            "header_names": sorted(config.headers),
        }

    async def _stop_processes(self) -> None:
        if self.cookie_task is not None:
            self.cookie_task.cancel()
            try:
                await self.cookie_task
            except asyncio.CancelledError:
                pass
            self.cookie_task = None
        if self.cdp is not None:
            set_shared_session(None)
            await self.cdp.close()
            self.cdp = None
        if self.capture_tasks:
            await asyncio.gather(*tuple(self.capture_tasks), return_exceptions=True)
        for process in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
                try:
                    await asyncio.to_thread(process.wait, 3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    await asyncio.to_thread(process.wait)
        self.processes.clear()

    async def stop(self, *, switch_to_http: bool = True) -> dict[str, Any]:
        async with self.lock:
            await self._stop_processes()
            config = load_config()
            if switch_to_http:
                config.transport = "http"
                save_config(config)
                try:
                    await asyncio.to_thread(save_session_options, config)
                except (OSError, subprocess.SubprocessError):
                    LOGGER.warning("Не удалось обновить настройки сессии Home Assistant.")
            return await self.status()


BROWSER = BrowserRuntime()
