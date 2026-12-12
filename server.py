"""Discord REST API as an MCP server.

Tools come from Discord's OpenAPI spec, cut to an allowlist of operations an
agent actually needs and cleaned of the JSON Schema keywords the Gemini
connector rejects. A GitHub login guards the app, and nothing but discord.com
is ever called.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx2
from fastmcp import FastMCP
from fastmcp.server.auth.providers.github import GitHubProvider
from fastmcp.server.providers.openapi.components import OpenAPITool
from starlette.responses import Response

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

SPEC = Path(__file__).with_name("discord-openapi.json")
API = "https://discord.com/api/v10"
REJECTED = frozenset({"$schema", "additionalProperties", "$defs", "const"})
# Allowlist, not denylist: only operations an agent needs to follow a
# conversation and take part in it. Admin, invites, webhooks, permissions
# and moderation of other people stay out. Override per deployment with
# DISCORD_TOOLS, comma separated operationIds, so each client bot can
# carry its own surface without a code fork.
ALLOWED = frozenset(
    {
        # Discovery and identity. list_guild_channels and guild_search come
        # from the guilds family; without them there is no path from a
        # guild to its channels.
        "list_my_guilds",
        "list_guild_channels",
        "get_channel",
        "get_my_user",
        "get_user",
        # Reading.
        "list_messages",
        "get_message",
        "list_pins",
        "guild_search",
        "list_message_reactions_by_emoji",
        # Writing, in practice only over what the bot itself did. The real
        # brake is the bot role: no Manage Messages, no Mention Everyone.
        "create_message",
        "update_message",
        "delete_message",
        "add_my_message_reaction",
        "delete_my_message_reaction",
        "create_thread",
        "create_thread_from_message",
        "join_thread",
    }
)
INT32 = 2**31 - 1
METADATA = "/.well-known/oauth-protected-resource/mcp"
WEEK = 7 * 24 * 60 * 60

type JSON = dict[str, JSON] | list[JSON] | str | int | float | bool | None


def clean(schema: JSON) -> JSON:
    """Return the schema without the keywords the Gemini connector refuses.

    A ``const`` becomes a one-value ``enum``; the other keys are dropped, and float
    bounds are clamped to 32-bit ints.
    """
    if isinstance(schema, list):
        return [clean(item) for item in schema]
    if not isinstance(schema, dict):
        return schema

    cleaned = {
        key: clean(value) for key, value in schema.items() if key not in REJECTED
    }
    if "const" in schema:
        cleaned["enum"] = [schema["const"]]
    for bound in ("maximum", "minimum"):
        value = cleaned.get(bound)
        if isinstance(value, float):
            cleaned[bound] = int(min(max(value, -INT32), INT32))
    return cleaned


def gemini_safe(_route: object, tool: object) -> None:
    """Clean a generated tool: scrub its input, drop its output schema."""
    if isinstance(tool, OpenAPITool):
        tool.parameters = cast("dict[str, Any]", clean(tool.parameters))
        tool.output_schema = None


class NotTheOwnerError(Exception):
    """Raised when a finished login belongs to someone other than the owner."""


class OwnerOnly(GitHubProvider):
    """Let one GitHub account in; anyone else finishes the login and gets nothing."""

    async def _extract_upstream_claims(
        self,
        idp_tokens: dict[str, Any],
    ) -> dict[str, Any]:
        """Ask GitHub whose token it is, and refuse anyone but the owner."""
        async with httpx2.AsyncClient(timeout=10) as http:
            who = await http.get(
                "https://api.github.com/user",
                headers={"Authorization": f"Bearer {idp_tokens['access_token']}"},
            )
        login = who.json()["login"]
        if login.casefold() != os.environ["GITHUB_LOGIN"].casefold():
            raise NotTheOwnerError(login)
        return {"login": login}


def login() -> OwnerOnly | None:
    """Return the GitHub login, or nothing when its credentials are absent."""
    if not os.environ.get("GITHUB_CLIENT_ID"):
        return None
    return OwnerOnly(
        client_id=os.environ["GITHUB_CLIENT_ID"],
        client_secret=os.environ["GITHUB_CLIENT_SECRET"],
        base_url=os.environ["PUBLIC_URL"],
        jwt_signing_key=os.environ["JWT_SIGNING_KEY"],
        fastmcp_access_token_expiry_seconds=WEEK,
    )


def build(client: httpx2.AsyncClient) -> FastMCP:
    """Build the MCP server from the allowlist and a Discord client."""
    spec = json.loads(SPEC.read_text())
    override = os.environ.get("DISCORD_TOOLS", "")
    keep = frozenset(t.strip() for t in override.split(",") if t.strip()) or ALLOWED
    spec["paths"] = {
        route: {
            method: operation
            for method, operation in operations.items()
            if not isinstance(operation, dict) or operation.get("operationId") in keep
        }
        for route, operations in spec["paths"].items()
    }
    return FastMCP.from_openapi(
        openapi_spec=spec,
        client=client,
        name="discord",
        mcp_component_fn=gemini_safe,
        auth=login(),
    )


mcp = build(
    httpx2.AsyncClient(
        base_url=API,
        headers={
            "Authorization": f"Bot {os.environ['DISCORD_BOT_TOKEN']}",
            "User-Agent": "discord-mcp (1.0)",
        },
        timeout=20,
    )
)


class RequireAuth:
    """Answer 401 on /mcp for every method when the request has no credentials."""

    def __init__(self, inner: ASGIApp) -> None:
        """Keep the app to fall through to."""
        self.inner = inner

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Return the challenge, or hand the request over."""
        if scope["type"] == "http" and scope["path"].startswith("/mcp"):
            names = {name.lower() for name, _ in scope["headers"]}
            if b"authorization" not in names:
                public = os.environ.get("PUBLIC_URL", "https://login.invalid")
                challenge = f'Bearer resource_metadata="{public}{METADATA}"'
                response = Response("", 401, {"WWW-Authenticate": challenge})
                await response(scope, receive, send)
                return
        await self.inner(scope, receive, send)


app = RequireAuth(mcp.http_app(stateless_http=True))  # Vercel loads `app`

if __name__ == "__main__":
    mcp.run()  # transport comes from FASTMCP_TRANSPORT; the Gateway injects http
