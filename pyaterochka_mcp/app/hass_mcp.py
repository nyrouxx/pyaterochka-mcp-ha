"""MCP tools offered to Home Assistant through Supervisor discovery."""

import json
import re
from pathlib import Path

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pyaterochka_mcp import server

HA_PATH = "/api/mcp"
HA_USER_META = "io.home-assistant/user_id"


def _user_id(ctx: Context) -> str | None:
    # This route accepts only the private bearer token announced to Core.
    meta = ctx.request_context.meta
    fields = (meta.model_extra or {}) if meta is not None else {}
    user_id = fields.get(HA_USER_META)
    if isinstance(user_id, str) and re.fullmatch(r"[a-f0-9]{32}", user_id):
        return user_id
    return None


def _cart_allowed(options_file: Path, user_id: str | None) -> bool:
    if user_id is None:
        return False
    try:
        options = json.loads(options_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    ids = options.get("ha_cart_users") if isinstance(options, dict) else None
    return isinstance(ids, list) and user_id in ids


def build_ha_mcp(options_file: Path, host: str, port: int) -> FastMCP:
    ha_mcp = FastMCP(
        "pyaterochka",
        instructions="Use the catalogue and prepare the cart. Complete the order in Pyaterochka.",
        streamable_http_path=HA_PATH,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(allowed_hosts=[f"{host}:{port}"]),
    )
    ha_mcp.add_tool(server.search_products, annotations=server.READ_ONLY)

    @ha_mcp.tool(annotations=server.LOCAL_READ_ONLY)
    def pyaterochka_status(ctx: Context) -> dict:
        """Check store setup and the current Home Assistant user's cart access."""
        status = server.pyaterochka_status()
        user_id = _user_id(ctx)
        allowed = _cart_allowed(options_file, user_id)
        return {
            "ok": status["ok"],
            "catalog_ready": status["catalog_ready"],
            "cart_ready": allowed and status["cart_ready"],
            "cart_access": allowed,
            "ha_user_id": user_id,
            "order_submit_enabled": False,
        }

    def allowed(ctx: Context) -> bool:
        return _cart_allowed(options_file, _user_id(ctx))

    def forbidden() -> dict:
        return {
            "ok": False,
            "error_code": "ha_cart_forbidden",
            "error": "This Home Assistant user has no access to the cart.",
        }

    @ha_mcp.tool(annotations=server.READ_ONLY)
    async def view_cart(ctx: Context) -> dict:
        """Read the cart for a Home Assistant user with cart access."""
        if not allowed(ctx):
            return forbidden()
        return await server.view_cart()

    @ha_mcp.tool(annotations=server.ADDITIVE_WRITE)
    async def add_to_cart(
        ctx: Context, product_id: server.Identifier, quantity: server.AddQuantity = 1
    ) -> dict:
        """Add a product to the existing shared cart."""
        if not allowed(ctx):
            return forbidden()
        return await server.add_to_cart(product_id, quantity)

    @ha_mcp.tool(annotations=server.IDEMPOTENT_WRITE)
    async def update_cart_item(
        ctx: Context, product_id: server.Identifier, quantity: server.ExactQuantity
    ) -> dict:
        """Set the quantity of a cart item. Zero removes the item."""
        if not allowed(ctx):
            return forbidden()
        return await server.update_cart_item(product_id, quantity)

    return ha_mcp
