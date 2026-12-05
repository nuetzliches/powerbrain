# Deployment Guide

## Development Setup (Default)

No TLS, direct access to all services on their native ports.

```bash
cp .env.example .env
# Edit .env: set PG_PASSWORD
# Edit .env: set EMBEDDING_PROVIDER_URL (+ EMBEDDING_API_KEY) — required, see below

docker compose up -d
# Qdrant collections are created by the ingestion service on startup.
```

Embedding and search depend on an endpoint serving `POST {EMBEDDING_PROVIDER_URL}/v1/embeddings/multivector`
(model `nutsai-sauerkraut-colbert-115m`, profile `sauerkraut-128-v1`). There is no local fallback —
Ollama cannot serve this endpoint; it is only used for the LLM (summarization, L0/L1 layers).

### Upgrading a deployment with dense (768d) collections

On startup the ingestion service detects legacy dense collections and re-embeds them from the stored
(already pseudonymized) payload text, keeping point IDs and payloads. It keeps a frozen copy
`<name>_dense1` for rollback and then switches the alias (`pb_general` → `pb_general_mv1`, etc.).
While this runs, ingestion writes get HTTP 503 (`Retry-After: 60`) and `search_knowledge` returns an
error saying the search index is being migrated; progress is shown under `multivector_migration` in the
ingestion `/health`. Measured throughput is ~13 texts/s.

To avoid that window, pre-build while the old release is still running, then deploy — only the delta
is embedded on startup (env: `QDRANT_URL`, `EMBEDDING_PROVIDER_URL`, `EMBEDDING_API_KEY`):

```bash
python scripts/reindex_multivector.py build      # pre-build *_mv1 next to the live collections
python scripts/reindex_multivector.py status     # progress / alias state
python scripts/reindex_multivector.py migrate    # build + delta + alias switch now
python scripts/reindex_multivector.py rollback --yes   # point the aliases back to *_dense1
```

Set `MULTIVECTOR_MIGRATION_ON_STARTUP=false` to disable the automatic migration.

Services are available at:
- MCP Server: `http://localhost:8080/mcp`
- Ingestion API: `http://localhost:8081`
- Grafana: `http://localhost:3001`
- Prometheus: `http://localhost:9090`

## Production with Caddy (Built-in TLS)

Caddy is included as an optional Docker Compose profile. It provides automatic HTTPS with zero configuration when you set a domain name.

### Setup

1. Set your domain in `.env`:
   ```
    DOMAIN=pb.example.com
   ```

2. Start with the `tls` profile:
   ```bash
   docker compose --profile tls up -d
   ```

3. Caddy automatically obtains and renews TLS certificates via Let's Encrypt.

### What Caddy Proxies

| Path | Upstream |
|------|----------|
| `/mcp*` | mcp-server:8080 |
| `/ingest*`, `/scan*`, `/snapshots*` | ingestion:8081 |
| `/grafana*` | grafana:3000 |
| `/health` | Caddy responds directly with `200 OK` |

### Localhost Mode

If `DOMAIN` is not set (or set to `localhost`), Caddy runs with a self-signed certificate. This is useful for testing TLS without a real domain.

## Production with External Proxy

If you already have a reverse proxy (Nginx, Traefik, Caddy, HAProxy), point it at Powerbrain's internal ports. Do **not** enable the `tls` profile in this case.

### Upstream Targets

| Service | Internal Address | Purpose |
|---------|-----------------|---------|
| MCP Server | `http://localhost:8080` | Agent MCP endpoint |
| Ingestion | `http://localhost:8081` | Data ingestion API |
| Grafana | `http://localhost:3001` | Monitoring dashboards |

### Nginx Example

```nginx
upstream powerbrain_mcp {
    server 127.0.0.1:8080;
}

upstream powerbrain_ingestion {
    server 127.0.0.1:8081;
}

server {
    listen 443 ssl;
    server_name pb.example.com;

    ssl_certificate     /etc/ssl/certs/pb.example.com.pem;
    ssl_certificate_key /etc/ssl/private/pb.example.com.key;

    location /mcp {
        proxy_pass http://powerbrain_mcp;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location /ingest {
        proxy_pass http://powerbrain_ingestion;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

### Traefik Example (docker-compose labels)

```yaml
services:
  mcp-server:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.mcp.rule=Host(`pb.example.com`) && PathPrefix(`/mcp`)"
      - "traefik.http.routers.mcp.tls.certresolver=letsencrypt"
      - "traefik.http.services.mcp.loadbalancer.server.port=8080"
```

### External Caddy Example

```caddyfile
pb.example.com {
    handle /mcp* {
        reverse_proxy localhost:8080
    }
    handle /ingest* {
        reverse_proxy localhost:8081
    }
    handle /grafana* {
        reverse_proxy localhost:3001
    }
}
```

## Outbound TLS (Certificate Trust)

The sections above cover *inbound* TLS — the certificates Powerbrain serves. This
one covers *outbound*: which certificates Powerbrain accepts when it calls other
systems (MCP servers, LLM providers, your Git server, Microsoft Graph).

Two HTTP clients are in play, and they differ in **which CAs they trust by
default**:

| Client | Used for | Default trust store |
|---|---|---|
| `httpx` | Services' own calls (ingestion, embeddings, OPA, LLM providers) | certifi's bundled CA list |
| `httpx2` | The MCP SDK's transport (pb-proxy → MCP servers), from `mcp` 2.0 on | The operating system trust store, via `truststore` |

For deployments that only talk to endpoints with publicly-trusted certificates,
this never surfaces. It matters when an endpoint presents a certificate signed by
a **private or internal CA** — a self-hosted Forgejo or GitLab, an internal MCP
server, a corporate TLS-inspecting proxy. Installing that CA only in the
container's OS trust store is not enough: MCP connections would accept it while
every other call still rejects it, which looks like "the proxy works but
ingestion doesn't".

**Set `SSL_CERT_FILE` to your CA bundle.** Both clients honour it, so one setting
covers every outbound call:

```yaml
# docker-compose.override.yml
services:
  mcp-server:
    environment:
      SSL_CERT_FILE: /etc/ssl/private-ca/bundle.pem
    volumes:
      - ./private-ca:/etc/ssl/private-ca:ro
```

The bundle must contain the full chain **plus** the public roots you still need
(`cat /etc/ssl/certs/ca-certificates.crt your-ca.pem > bundle.pem`) — pointing
`SSL_CERT_FILE` at a file holding only your private CA makes every
publicly-trusted endpoint fail verification.

## Docker Secrets Setup

Powerbrain supports Docker Secrets for sensitive configuration values. This is the recommended approach for production deployments.

### Supported Secrets

| Secret File | Replaces Env Var | Used By |
|-------------|-----------------|---------|
| `secrets/pg_password.txt` | `PG_PASSWORD` | postgres, mcp-server, ingestion |
| `secrets/vault_hmac_secret.txt` | `VAULT_HMAC_SECRET` | mcp-server |
| `secrets/forgejo_token.txt` | `FORGEJO_TOKEN` | mcp-server, ingestion |

### How It Works

Services check for a `<ENV_VAR>_FILE` environment variable first. If the file exists, its contents are used. Otherwise, the standard env var is used as fallback.

```
FORGEJO_TOKEN_FILE=/run/secrets/forgejo_token  →  reads from file
FORGEJO_TOKEN=abc123                           →  fallback if file not found
```

This means you can migrate to Docker Secrets gradually — existing `.env` setups continue working.

### Migration from .env

1. Create secret files:
   ```bash
   # Generate a strong password
   openssl rand -base64 32 > secrets/pg_password.txt

   # Generate HMAC secret
   openssl rand -base64 32 > secrets/vault_hmac_secret.txt

   # Add Git server token (Forgejo, GitHub, GitLab, etc.)
   echo "your-git-server-token" > secrets/forgejo_token.txt
   ```

2. Set restrictive permissions:
   ```bash
   chmod 600 secrets/*.txt
   ```

3. Remove sensitive values from `.env` (keep only non-sensitive config like ports, model names, feature flags).

4. Restart services:
   ```bash
   docker compose down && docker compose up -d
   ```

**Important:** `secrets/*.txt` files are gitignored. Never commit secrets to the repository.

## AI Provider Proxy

The proxy is an optional service that intercepts LLM API requests and
injects Powerbrain tools transparently.

### Setup

1. **Configure LLM providers** in `pb-proxy/litellm_config.yaml`:

```yaml
model_list:
  - model_name: "gpt-4o"
    litellm_params:
      model: "openai/gpt-4o"
      api_key: "os.environ/OPENAI_API_KEY"
```

2. **Set API keys** in `.env`:

```bash
OPENAI_API_KEY=sk-...
```

3. **Start with proxy profile:**

```bash
docker compose --profile proxy up -d
```

4. **Verify:**

```bash
curl http://localhost:8090/health
```

### Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `PROXY_PORT` | `8090` | Proxy port |
| `TOOL_REFRESH_INTERVAL` | `60` | Seconds between MCP tool refresh |
| `MAX_ITERATIONS` | `10` | Default max agent-loop iterations |
| `TOOL_CALL_TIMEOUT` | `30` | Timeout per tool call (seconds) |
| `REQUEST_TIMEOUT` | `120` | Total request timeout (seconds) |
| `FAIL_MODE` | `closed` | `open` or `closed` when MCP unreachable |

### Usage

**List available models** (OpenAI-compatible):

```bash
curl http://localhost:8090/v1/models
```

**Send chat requests** — Powerbrain tools are injected automatically:

```bash
curl http://localhost:8090/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-4o",
    "messages": [{"role": "user", "content": "What are our data retention policies?"}]
  }'
```

Streaming is supported via `"stream": true` (SSE format).

The proxy automatically injects Powerbrain tools. If the LLM decides to
use `search_knowledge` or any other Powerbrain tool, the proxy executes
the call against the MCP server and feeds the result back to the LLM.

### Combining profiles

```bash
# Proxy + TLS
docker compose --profile proxy --profile tls up -d

# Proxy + seed data
docker compose --profile proxy --profile seed up -d
```

## OPAL — Real-Time Policy Sync

By default, OPA loads policies from a static volume mount at container start. Changes to `opa-policies/` require an OPA container restart to take effect.

For production environments that need real-time policy updates, Powerbrain includes an optional [OPAL](https://www.opal.ac/) (Open Policy Administration Layer) integration. OPAL watches a git repository for policy changes and pushes them to OPA in real-time via WebSocket.

### Activation

```bash
# Set the policy repo URL in .env
OPAL_POLICY_REPO_URL=http://forgejo.local:3000/pb-org/pb-policies

# Start with the opal profile
docker compose --profile opal up -d
```

This starts two additional containers:
- **opal-server** (port 7002) — watches the git repo, publishes updates
- **opal-client** — receives updates from opal-server, pushes to OPA

### How it works

1. opal-server polls the configured git repo (default: every 30 seconds)
2. When a change is detected (e.g., updated `data.json` or new Rego rules), opal-server notifies all connected clients
3. opal-client fetches the updated policies and pushes them to OPA's Data and Policy APIs
4. OPA consumers (mcp-server, proxy) pick up the changes on their next query

### Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `OPAL_POLICY_REPO_URL` | *(required)* | Git repo URL containing OPA policies |
| `OPAL_POLICY_REPO_BRANCH` | `main` | Branch to watch |
| `OPAL_POLL_INTERVAL` | `30` | Polling interval in seconds |

### Combining with other profiles

```bash
# OPAL + TLS
docker compose --profile opal --profile tls up -d

# OPAL + Proxy + TLS
docker compose --profile opal --profile proxy --profile tls up -d
```

### Without OPAL

If you don't need real-time sync, the default setup (static volume mount) continues to work. Policy updates via the `manage_policies` MCP tool (B-12) write directly to OPA's Data API and take effect immediately, but are not persisted to disk — they reset on OPA container restart.

## Environment Variables Reference

| Variable | Default | Description |
|----------|---------|-------------|
| `PG_PASSWORD` | `changeme_in_production` | PostgreSQL password |
| `FORGEJO_URL` | `http://forgejo.local:3000` | Git server URL (any: Forgejo, GitHub, GitLab, etc.) |
| `FORGEJO_TOKEN` | (empty) | Git server API token |
| `VAULT_HMAC_SECRET` | `change-me-in-production` | Vault token signing key |
| `EMBEDDING_PROVIDER_URL` | (empty, required) | Endpoint serving `POST /v1/embeddings/multivector` (profile `sauerkraut-128-v1`) |
| `EMBEDDING_API_KEY` | (empty) | API key for the embedding endpoint |
| `MULTIVECTOR_CANDIDATES` | `200` | BM25/MUVERA prefetch candidates per query |
| `MULTIVECTOR_QUERY_CACHE_SIZE` | `256` | Cached query encodings (mcp-server) |
| `MULTIVECTOR_MIGRATION_ON_STARTUP` | `true` | Ingestion migrates legacy dense collections on startup |
| `AUTH_REQUIRED` | `true` | Require API key authentication |
| `RATE_LIMIT_ENABLED` | `true` | Enable/disable rate limiting |
| `RATE_LIMIT_ANALYST` | `60` | Requests/minute for analyst role |
| `RATE_LIMIT_DEVELOPER` | `120` | Requests/minute for developer role |
| `RATE_LIMIT_ADMIN` | `300` | Requests/minute for admin role |
| `SUMMARIZATION_MODEL` | `qwen2.5:3b` | Ollama model for summarization |
| `SUMMARIZATION_ENABLED` | `true` | Enable/disable context summarization |
| `OTEL_ENABLED` | `false` | Enable OpenTelemetry tracing |
| `DOMAIN` | `localhost` | Domain for Caddy TLS (only with `--profile tls`) |

## Healthchecks

```bash
curl http://localhost:6333/healthz        # Qdrant
curl http://localhost:8181/health          # OPA
curl http://localhost:11434/api/tags       # Ollama
curl http://localhost:9090/-/healthy       # Prometheus
```

With Caddy (TLS profile):
```bash
curl https://pb.example.com/health        # Caddy health endpoint
```
