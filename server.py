"""Discord REST API exposed as an MCP server.

Tools are generated from Discord's OpenAPI spec, cut to whole path families. FastMCP
Gateway serves this behind OAuth; this file only talks to Discord over HTTP.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx2
from fastmcp import FastMCP
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers.openapi.components import OpenAPITool

SPEC_PATH = Path(__file__).with_name("discord-openapi.json")
API_ROOT = "https://discord.com/api/v10"
DEFAULT_FAMILIES = "channels,users"
HTTP_METHODS = frozenset(
    {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
)


def read_spec() -> dict:
    """Return the vendored OpenAPI document."""
    return json.loads(SPEC_PATH.read_text())


def family_of(route: str) -> str:
    """Return the family of a route: /channels/{id}/messages belongs to channels."""
    return route.strip("/").split("/")[0]


def families() -> list[str]:
    """Return the families to expose: DISCORD_FAMILIES, or the default."""
    return os.environ.get("DISCORD_FAMILIES", DEFAULT_FAMILIES).split(",")


def filtered(spec: dict, families: list[str]) -> dict:
    """Return the spec with only the chosen families kept.

    Cutting before parsing also skips the routes FastMCP's validator rejects:
    Discord ships empty enums under /guilds.
    """
    spec["paths"] = {
        route: operations
        for route, operations in spec["paths"].items()
        if family_of(route) in families
    }
    return spec


def bot_token() -> str:
    """Return the bot token from the environment; KeyError says what is missing."""
    return os.environ["DISCORD_BOT_TOKEN"]


GEMINI_REJECTS = frozenset({"$schema", "additionalProperties", "$defs", "const"})
INT32 = 2**31 - 1

type JSON = dict[str, JSON] | list[JSON] | str | int | float | bool | None


def scrub(schema: JSON) -> JSON:
    """Return the schema without the keywords the Gemini connector refuses.

    The connector fails registration on ``$schema``, ``additionalProperties``,
    ``$defs`` and ``const``, so a ``const`` becomes a one-value ``enum`` and the rest
    is dropped. Integer bounds are clamped to 32 bits and made ints.
    """
    if isinstance(schema, list):
        return [scrub(item) for item in schema]
    if not isinstance(schema, dict):
        return schema

    clean = {
        key: scrub(value) for key, value in schema.items() if key not in GEMINI_REJECTS
    }
    if "const" in schema:
        clean["enum"] = [schema["const"]]
    for bound in ("maximum", "minimum"):
        value = clean.get(bound)
        if isinstance(value, float):
            clean[bound] = int(min(max(value, -INT32), INT32))
    return clean


def gemini_safe(_route: object, component: object) -> None:
    """Scrub what the Gemini connector refuses, from both of a tool's schemas."""
    if not isinstance(component, OpenAPITool):
        return
    component.parameters = cast("dict[str, Any]", scrub(component.parameters))
    if component.output_schema:
        component.output_schema = cast("dict[str, Any]", scrub(component.output_schema))


def token_fingerprint(token: str) -> str:
    """Return a short bearer-token fingerprint without retaining the token."""
    return hashlib.sha256(token.encode()).hexdigest()[:8]


def emit_log(line: str) -> None:
    """Write one Gateway log line without letting a logging failure propagate."""
    with suppress(Exception):
        sys.stderr.write(f"{line}\n")
        sys.stderr.flush()


def authorization_header(context: MiddlewareContext[object]) -> str | None:
    """Return the inbound Authorization header, if an HTTP request is available."""
    fastmcp_context = context.fastmcp_context
    if fastmcp_context is None:
        return None
    request_context = fastmcp_context.request_context
    if request_context is None or request_context.request is None:
        return None
    return request_context.request.headers.get("Authorization")


def message_log_line(context: MiddlewareContext[object]) -> str:
    """Describe an inbound message without including credentials or payloads."""
    authorization = authorization_header(context)
    fingerprint = "-"
    if authorization:
        scheme, separator, token = authorization.strip().partition(" ")
        token = token.strip()
        if separator and scheme.lower() == "bearer" and token:
            fingerprint = token_fingerprint(token)
    tool_name = "-"
    if context.method == "tools/call":
        tool_name = str(getattr(context.message, "name", "-"))
    fields = (
        f"timestamp={datetime.now(UTC).isoformat(timespec='milliseconds')}",
        f"method={context.method or '-'}",
        f"tool={tool_name}",
        f"authorization={'present' if authorization is not None else 'absent'}",
        f"token_fingerprint={fingerprint}",
    )
    return f"mcp: {' '.join(fields)}"


class MessageLoggingMiddleware(Middleware):
    """Log every inbound MCP message, then pass it through unchanged."""

    async def on_message(
        self,
        context: MiddlewareContext[object],
        call_next: CallNext[object, object],
    ) -> object:
        """Emit a credential-safe message log without affecting MCP handling."""
        with suppress(Exception):
            emit_log(message_log_line(context))
        return await call_next(context)


def build(client: httpx2.AsyncClient) -> FastMCP:
    """Build the MCP server from the filtered spec and a Discord client."""
    enabled_families = families()
    spec = filtered(read_spec(), enabled_families)
    tool_count = sum(
        method in HTTP_METHODS
        for operations in spec["paths"].values()
        for method in operations
    )
    mcp = FastMCP.from_openapi(
        openapi_spec=cast("dict[str, Any]", scrub(spec)),
        client=client,
        name="discord",
        mcp_component_fn=gemini_safe,
        validate_output=False,
    )
    mcp.add_middleware(MessageLoggingMiddleware())
    emit_log(f"mcp: startup tools={tool_count} families={','.join(enabled_families)}")
    return mcp


mcp = build(
    httpx2.AsyncClient(
        base_url=API_ROOT,
        headers={
            "Authorization": f"Bot {bot_token()}",
            "User-Agent": "discord-mcp (1.0)",
        },
        timeout=20,
    )
)

if __name__ == "__main__":
    mcp.run()  # transport comes from FASTMCP_TRANSPORT; the Gateway injects http
