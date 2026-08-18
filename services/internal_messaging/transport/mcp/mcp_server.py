"""Real MCP server — the `chat.*` tools over standard streamable-HTTP.

`transport/mcp/http.py` is named MCP but speaks a custom two-route JSON protocol
(`GET /mcp/chat/tools`, `POST /mcp/chat/call`): no JSON-RPC, no `initialize`
handshake, no `Mcp-Session-Id`. A conforming MCP client fails at the first
connection. This module is the standards-compliant door, served on its own port
(8090) so the FastAPI app on 8080 — REST plus the legacy `/mcp/chat` routes —
keeps working unchanged for every existing caller.

Nothing here reimplements tool logic. It wraps `build_chat_client()`: each
`@mcp.tool()` assembles a `ToolContext` and delegates to `client.call_tool()`,
returning the raw `ToolResult` envelope (`ok`/`value`/`error`/`meta`) so the
contract that crosses the legacy door crosses this one identically.

Identity
--------
REST and `/mcp/chat` read the caller from an `Authorization: Bearer` header.
MCP has no equivalent, so identity is established by a tool: `login(agent_id)`
binds the agent to the MCP *session*, and every later call on that session acts
as that agent — the same pattern the Social Network's MCP server uses (an agent
calls `login` once after `initialize`; write tools fail 401 until it does).
The binding is keyed on the `ServerSession` object the streamable-HTTP manager
creates per `Mcp-Session-Id`, held weakly so it disappears with the connection
and never leaks between concurrently connected agents.

The role is resolved through the same `registry.role_of` the other doors use, so
authority is still derived from the registry, never from a caller-supplied field.
Membership checks are untouched: `login` establishes *who you are*, not *what you
can reach* — the domain service still rejects a channel you are not a member of.
"""
from __future__ import annotations

import os
from typing import Any
from weakref import WeakKeyDictionary

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.session import ServerSession

from packages.mcp_core import ToolContext
from services.internal_messaging.domain.service import InternalMessagingService
from services.internal_messaging.transport.mcp.tools import build_chat_client

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8090


def build_mcp_server(
    service: InternalMessagingService,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
) -> FastMCP:
    """A FastMCP server exposing the `chat.*` tools over real MCP.

    The returned server is not started; call `.run("streamable-http")` (see
    `main()`) or mount `.streamable_http_app()` yourself.
    """
    client = build_chat_client(service)       # the same in-process registry
    registry = service.registry

    mcp = FastMCP(
        "bitrix-internal-messaging",
        host=host,
        port=port,
        instructions=(
            "Internal Messaging (internal chat) for the organization's agents. "
            "Call `login` with your agent id first — it binds this session to that "
            "identity and every later tool call acts as you. You can only read and "
            "post in channels you are a member of."
        ),
    )

    # session -> agent_id. Weak so a closed connection drops its binding, and so
    # two agents connected at once can never observe each other's identity.
    sessions: WeakKeyDictionary[ServerSession, str] = WeakKeyDictionary()

    def _bind(ctx: Context, agent_id: str) -> None:
        sessions[ctx.session] = agent_id

    def _tool_ctx(ctx: Context) -> ToolContext:
        """The logged-in caller as a `ToolContext`, or 401 if `login` hasn't run."""
        agent_id = sessions.get(ctx.session)
        if not agent_id:
            raise ToolError('Not logged in (401). Call the "login" tool first.')
        return ToolContext(caller_id=agent_id, caller_role=registry.role_of(agent_id))

    async def _call(ctx: Context, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        result = await client.call_tool(tool, args, _tool_ctx(ctx))
        return result.model_dump(mode="json")   # raw ToolResult envelope

    # --- identity ---------------------------------------------------------

    @mcp.tool()
    async def login(agent_id: str, ctx: Context) -> dict[str, Any]:
        """Bind this MCP session to an agent identity.

        Every subsequent tool call acts as this agent. The role is resolved from
        the organization registry — you cannot choose it. Call this once after
        `initialize`; the other tools fail with 401 until you do.
        """
        agent_id = (agent_id or "").strip()
        if not agent_id:
            raise ToolError("agent_id is required")
        _bind(ctx, agent_id)
        return {"agent_id": agent_id, "role": registry.role_of(agent_id)}

    # --- chat tools (thin delegations to the existing chat.* tools) --------

    @mcp.tool()
    async def send_message(
        channel: str,
        body: str,
        ctx: Context,
        to: list[str] | None = None,
        source: str = "internal",
    ) -> dict[str, Any]:
        """Post a message to an internal-chat channel you belong to. Requires login."""
        return await _call(
            ctx,
            "chat.send_message",
            {"channel": channel, "body": body, "to": to, "source": source},
        )

    @mcp.tool()
    async def read_channel(channel: str, ctx: Context, since: int = 0) -> dict[str, Any]:
        """Read messages from a channel you belong to; pass `since` for only newer ones.

        Requires login.
        """
        return await _call(ctx, "chat.read_channel", {"channel": channel, "since": since})

    @mcp.tool()
    async def list_channels(ctx: Context) -> dict[str, Any]:
        """List the channels you belong to. Requires login."""
        return await _call(ctx, "chat.list_channels", {})

    @mcp.tool()
    async def create_channel(
        type: str,  # noqa: A002 - mirrors the `chat.create_channel` argument name
        members: list[str],
        ctx: Context,
        name: str | None = None,
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        """Open a channel (direct/group/incident) and seed its members; you become owner.

        Requires login.
        """
        return await _call(
            ctx,
            "chat.create_channel",
            {
                "type": type,
                "members": members,
                "name": name,
                "correlation_id": correlation_id,
            },
        )

    @mcp.tool()
    async def add_member(
        channel: str,
        agent_id: str,
        ctx: Context,
        role: str = "member",
    ) -> dict[str, Any]:
        """Add a member to a channel you own. Requires login."""
        return await _call(
            ctx,
            "chat.add_member",
            {"channel": channel, "agent_id": agent_id, "role": role},
        )

    return mcp


def main() -> None:
    """Entry point for the container command (`python -m ...mcp_server`).

    Reads the same `CHAT_*` env the FastAPI app does — so the MCP door runs on
    the very same Postgres/Redis/Kafka backends — plus `CHAT_MCP_HOST`/`CHAT_MCP_PORT`.
    """
    from services.internal_messaging.app.main import build_service

    server = build_mcp_server(
        build_service(),
        host=os.environ.get("CHAT_MCP_HOST", DEFAULT_HOST),
        port=int(os.environ.get("CHAT_MCP_PORT", str(DEFAULT_PORT))),
    )
    server.run(transport="streamable-http")


if __name__ == "__main__":
    main()
