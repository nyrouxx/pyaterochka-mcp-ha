"""Expose Pyaterochka tools through the native Home Assistant LLM API."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from inspect import Parameter, getdoc, signature
import math
from typing import Annotated, Any, Literal, get_args, get_origin, get_type_hints

import probatio as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

from .const import DOMAIN, NAME
from .shopping import MCP_INSTRUCTIONS, Shopping


def _parameters(operation: Callable) -> vol.Schema:
    hints = get_type_hints(operation, include_extras=True)
    fields: dict = {}
    for name, argument in signature(operation).parameters.items():
        validator = hints[name]
        if get_origin(validator) is Annotated:
            validator = get_args(validator)[1]
        elif get_origin(validator) is Literal:
            validator = vol.In(list(get_args(validator)))
        elif argument.default is None:
            inner, _ = get_args(validator)
            validator = vol.Any(get_args(inner)[1], None)

        if argument.default is Parameter.empty:
            marker = vol.Required(name)
        elif argument.default is None:
            marker = vol.Optional(name)
        else:
            marker = vol.Optional(name, default=argument.default)
        fields[marker] = validator
    return vol.Schema(fields)


class ShoppingTool(llm.Tool):
    """Present a validated shopping operation as a Home Assistant tool."""

    integration = DOMAIN

    def __init__(self, shopping: Shopping, operation: Callable[..., Awaitable[dict[str, Any]]]) -> None:
        self.name = operation.__name__
        self.description = getdoc(operation)
        self.annotations = operation.tool_annotations
        self.parameters = _parameters(operation)
        self.operation = operation
        self.shopping = shopping

    async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> llm.ToolResult:
        try:
            values = self.parameters(tool_input.tool_args)
            if any(isinstance(value, float) and not math.isfinite(value) for value in values.values()):
                raise vol.Invalid("Numeric values must be finite")
        except (vol.Invalid, OverflowError) as err:
            return llm.ToolResult(data={"ok": False, "error": f"Invalid tool arguments: {err}"}, error=True)
        if self.annotations.read_only:
            result = await self.operation(**values)
        else:
            async with self.shopping.write_lock:
                result = await self.operation(**values)
        return llm.ToolResult(data=result, error=result.get("ok") is False)


class PyaterochkaAPI(llm.API):
    """Offer the same shopping tools to HA assistants and MCP clients."""

    def __init__(self, hass: HomeAssistant, shopping: Shopping) -> None:
        super().__init__(hass=hass, id=DOMAIN, name=NAME)
        self.tools = tuple(
            ShoppingTool(shopping, getattr(shopping, name))
            for name, method in vars(Shopping).items()
            if hasattr(method, "tool_annotations")
        )

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        # MCP's read-only mode filters this list, so each request gets its own copy.
        return llm.APIInstance(
            api=self, api_prompt=MCP_INSTRUCTIONS.strip(), llm_context=llm_context,
            tools=list(self.tools),
        )
