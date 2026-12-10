from __future__ import annotations

import base64
import json
import math
import re
from pathlib import Path
from urllib.parse import urlparse

from pyaterochka_mcp.capture import ORDER_CREATE_RE
from pyaterochka_mcp.config import Location
from pyaterochka_mcp.security import allowed_5ka_url, validate_identifier

CART_ADDRESS_ROUTES = {
    "POST": ORDER_CREATE_RE,
    "GET": re.compile(r"/api/orders/v(?:6|10)/orders/[^/]+/?$"),
    "PATCH": re.compile(r"/api/orders/v(?:7|12)/orders/[^/]+/?$"),
}


def coordinates(lat: object, lon: object) -> Location | None:
    if any(not isinstance(value, (str, int, float)) or isinstance(value, bool) for value in (lat, lon)):
        return None
    try:
        latitude, longitude = float(lat), float(lon)
    except (ValueError, OverflowError):
        return None
    if not math.isfinite(latitude) or not math.isfinite(longitude):
        return None
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return None
    return Location(lat=latitude, lon=longitude)


def _json_body(body: object) -> dict:
    if not isinstance(body, dict) or not isinstance(text := body.get("text"), str):
        return {}
    try:
        raw = base64.b64decode(text, validate=True) if body.get("encoding") == "base64" else text
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return data["data"] if isinstance(data.get("data"), dict) else data


def delivery_from_har(path: Path) -> tuple[str, Location] | None:
    payload = json.loads(path.read_bytes())
    entries = (payload.get("log") or {}).get("entries") or []
    for entry in reversed(entries):
        if not isinstance(entry, dict):
            continue
        request, response = entry.get("request"), entry.get("response")
        if not isinstance(request, dict) or not isinstance(response, dict):
            continue
        status = response.get("status")
        url = request.get("url")
        pattern = CART_ADDRESS_ROUTES.get(str(request.get("method", "")).upper())
        if not isinstance(status, int) or not 200 <= status < 300 or pattern is None:
            continue
        if not isinstance(url, str) or not allowed_5ka_url(url) or not pattern.fullmatch(urlparse(url).path):
            continue

        sent = _json_body(request.get("postData"))
        received = _json_body(response.get("content"))
        order_type = received.get("type") or sent.get("type")
        if order_type and order_type != "DELIVERY":
            continue
        for primary, other in ((received, sent), (sent, received)):
            address = primary.get("address")
            if not isinstance(address, dict):
                continue
            location = coordinates(address.get("lat"), address.get("lon"))
            store = primary.get("sap_code") or primary.get("store_id") or other.get("sap_code") or other.get("store_id")
            if location is None or not isinstance(store, (str, int)) or isinstance(store, bool):
                continue
            try:
                return validate_identifier(str(store), field="store_id"), location
            except ValueError:
                continue
    return None
