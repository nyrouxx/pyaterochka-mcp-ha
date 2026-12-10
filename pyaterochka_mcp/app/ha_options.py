from __future__ import annotations

import json
import subprocess
from pathlib import Path

from pyaterochka_mcp.config import Config
from pyaterochka_mcp.security import validate_identifier

from delivery_har import coordinates

SESSION_HEADERS = {
    "x_app_version": "x-app-version",
    "x_platform": "x-platform",
    "x_device_id": "x-device-id",
    "x_authorization": "x-authorization",
    "x_session_id": "x-session-id",
    "authorization": "authorization",
}
SESSION_FIELDS = SESSION_HEADERS.keys() | {"store_id", "cookie", "delivery_lat", "delivery_lon"}


def apply_session_options(config: Config, options: dict) -> None:
    store = options.get("store_id")
    store_id = validate_identifier(store, field="store_id") if store else None
    lat, lon = options.get("delivery_lat"), options.get("delivery_lon")
    location = coordinates(lat, lon)
    if (lat is not None or lon is not None) and (location is None or not store_id):
        raise ValueError("Укажи обе координаты доставки и ID магазина.")
    config.store_id = store_id
    config.location.lat = location.lat if location else None
    config.location.lon = location.lon if location else None
    config.location.label = None
    for option, name in SESSION_HEADERS.items():
        value = options.get(option)
        if value:
            config.headers[name] = value
        else:
            config.headers.pop(name, None)
    config.cookies.clear()
    for item in (options.get("cookie") or "").split(";"):
        name, sep, value = item.strip().partition("=")
        if sep and name:
            config.cookies[name] = value


def save_session_options(config: Config) -> None:
    fields = {option: config.headers.get(name) for option, name in SESSION_HEADERS.items()}
    fields.update(
        store_id=config.store_id, delivery_lat=config.location.lat, delivery_lon=config.location.lon,
        cookie="; ".join(f"{name}={value}" for name, value in config.cookies.items()) or None,
    )
    subprocess.run(
        ["/app/options.sh", "save-session"], input=json.dumps(fields), text=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15,
    )


def read_options(path: Path) -> dict | None:
    try:
        options = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    if not isinstance(options, dict):
        raise ValueError("Ожидается объект конфигурации аддона.")
    return options
