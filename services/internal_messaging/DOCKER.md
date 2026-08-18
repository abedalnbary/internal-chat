# Running the Internal Chat in Docker

Everything below runs from the **repo root** (the build context is the root, so the
shared `packages/` come along).

## Start

```bash
docker compose up -d --build internal-messaging internal-messaging-mcp
```

That pulls in `postgres`, `redis`, `kafka` (+ `zookeeper`) automatically — both chat
services wait for them to be healthy before they start. First build takes a minute;
after that it is cached.

Two doors, same world (same Postgres, same Redis, same Kafka topic):

| Port | Container | Speaks |
|---|---|---|
| `8080` | `bia-internal-messaging` | REST (`/api/…`) + the legacy `/mcp/chat/*` routes |
| `8090` | `bia-internal-messaging-mcp` | real MCP — JSON-RPC over streamable-HTTP at `/mcp` |

Check they came up:

```bash
docker compose ps
docker compose logs -f internal-messaging-mcp
```

## Smoke-test the REST door (8080)

```bash
curl localhost:8080/health
# {"status":"ok"}

curl -X POST localhost:8080/mcp/chat/call \
  -H "Authorization: Bearer CEO-1" -H "content-type: application/json" \
  -d '{"tool":"chat.list_channels","args":{}}'
```

Identity is the Bearer token (the agent id). The role comes from the registry.

## Smoke-test the MCP door (8090)

Needs `pip install mcp==1.29.0` on the host. Identity is **not** a header here —
call `login` once after `initialize`, and the session acts as that agent from then on.

```python
import asyncio
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async def main():
    async with streamablehttp_client("http://localhost:8090/mcp") as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()
            print(await session.list_tools())
            await session.call_tool("login", {"agent_id": "CEO-1"})
            print(await session.call_tool("list_channels", {}))

asyncio.run(main())
```

Tools: `login`, `send_message`, `read_channel`, `list_channels`, `create_channel`,
`add_member`. Every one but `login` returns a 401 tool error until you log in.

## Stop / reset

```bash
docker compose down            # stop, keep the data
docker compose down -v         # stop and wipe Postgres + the chat volume
```

## If a port is already taken

`5432` (Postgres) is the usual collision — another Postgres or another compose project
on the host. Publish it somewhere else without editing the committed compose file:

```bash
cat > /tmp/pg-port.yml <<'YAML'
services:
  postgres:
    ports: !override
      - "55432:5432"
YAML

docker compose -f docker-compose.yml -f /tmp/pg-port.yml up -d
```

The chat services reach `postgres:5432` on the compose network either way — only the
host-side port moves. Same trick works for `9092`, `6379`, `8080`, `8090`.

## No-Docker alternative

SQLite, no cache, no bus — nothing to run:

```bash
python -m uvicorn services.internal_messaging.app.main:app --port 8085   # REST + /mcp/chat
python -m services.internal_messaging.transport.mcp.mcp_server           # real MCP on 8090
```

Full env matrix and per-team integration recipes: [`INTEGRATION.md`](INTEGRATION.md).
