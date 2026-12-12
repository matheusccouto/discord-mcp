# discord-mcp

Discord's REST API as an MCP server, generated from
[Discord's OpenAPI spec](https://github.com/discord/discord-api-spec).

## Surface

18 tools, allowlisted by operationId in `server.py`: discovery
(`list_my_guilds`, `list_guild_channels`), reading messages, posting,
editing and deleting the bot's own messages, reactions and threads. Admin,
invites, webhooks, permissions and moderation stay out. Override per
deployment with `DISCORD_TOOLS`, comma separated operationIds, so each
client bot can carry its own surface.

## Run

```bash
cp .env.example .env     # set DISCORD_BOT_TOKEN
uv sync
uv run --env-file .env fastmcp run fastmcp.json --transport http
```

## Authenticate

Without credentials the server is open, which is what a local run and
[FastMCP Gateway](https://docs.horizon.prefect.io/) want: the Gateway brings its own
OAuth. For a host without one, set these four and every `/mcp` request needs a login:

- `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`: an OAuth app whose callback is
  `PUBLIC_URL/auth/callback`
- `GITHUB_LOGIN`: the only GitHub account allowed in; anyone else can finish the login
  and still gets nothing
- `JWT_SIGNING_KEY`: `openssl rand -hex 32`
- `PUBLIC_URL`: the deployment origin, no trailing slash

The server then answers as the authorization server for MCP clients: discovery,
dynamic registration, PKCE, and a 401 challenge on every method of `/mcp`. Tokens
last a week and there is no refresh, so the client signs in again when one expires.
`JWT_SIGNING_KEY` signs them: rotating it logs everyone out.

## Deploy

`server.py` exports `app`, an ASGI app answering at `/mcp`, so any ASGI host serves
it. On Vercel, leave Build Command, Install Command and Output Directory empty.

## Bot permissions

View Channels, Send Messages, Read Message History, Add Reactions and
Create Public Threads. Keep Manage Messages and Mention Everyone off: two
allowlisted tools are wider than their names with those permissions. The bot
reads exactly the channels those permissions allow.
