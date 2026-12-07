# Getting Started with Powerbrain

This guide walks you through setting up Powerbrain, ingesting your first data, and running your first search.

## Prerequisites

- Docker and Docker Compose
- ~4 GB RAM for all services
- A terminal

## 1. Setup

Run the automated quickstart:

```bash
git clone https://github.com/nuetzliches/powerbrain.git
cd powerbrain
./scripts/quickstart.sh
```

This will:
- Create `.env` and secrets if missing
- Check that `EMBEDDING_PROVIDER_URL` is set in `.env` (required: an endpoint serving `POST /v1/embeddings/multivector`, profile `sauerkraut-128-v1`; there is no local fallback)
- Start all core services (MCP server, Qdrant, PostgreSQL, OPA, Ollama for the local LLM)
- Let the ingestion service create the Qdrant collections on startup
- Verify everything is healthy

## 2. Authentication

Every MCP request requires an API key with the `pb_` prefix.

**For local development**, a default key is pre-seeded:

```
pb_dev_localonly_do_not_use_in_production
```

This key has `admin` role and is only for local testing.

**To create production keys**, use the CLI tool:

```bash
docker exec pb-mcp-server python manage_keys.py create \
  --agent-id my-agent --role analyst --description "My first agent"
```

The key is shown once and cannot be retrieved later. Available roles: `viewer`, `analyst`, `developer`, `admin`.

## 3. Connect Your Agent

Add Powerbrain to your MCP client configuration:

```json
{
  "mcpServers": {
    "powerbrain": {
      "type": "http",
      "url": "http://localhost:8080/mcp",
      "headers": {
        "Authorization": "Bearer pb_dev_localonly_do_not_use_in_production"
      }
    }
  }
}
```

This works with Claude Desktop, Claude Code, OpenCode, or any MCP-compatible client. Replace the dev key with your production key when deploying.

> **Note on the chat channel.** This configuration protects every
> *tool call* the agent makes against Powerbrain, but the free-form
> chat content (the user's prompt and the LLM's response) still goes
> directly between the client and its LLM provider. For setups where
> Powerbrain must also pseudonymise the chat content itself (e.g.
> Claude Desktop or Claude Code in a Pro/Max subscription), see
> [Edition boundary](editions.md#edition-boundary-what-runs-through-powerbrain--and-what-doesnt)
> and [compliance-claude-desktop.md](compliance-claude-desktop.md).

## 4. Ingest Data

Use the `ingest_data` tool to add content to the knowledge base:

```
Tool: ingest_data
Arguments:
  source: "Our refund policy allows returns within 30 days of purchase. Items must be in original packaging. Digital products are non-refundable."
  project: "customer-support"
  classification: "internal"
  metadata: {"category": "policy", "author": "ops-team"}
```

The ingestion pipeline will:
1. Run PII detection (Microsoft Presidio)
2. Pseudonymize any detected PII
3. Compute quality score (Art. 10 data quality gate)
4. Generate embeddings (ColBERT token vectors + MUVERA via the multivector endpoint, BM25 computed locally)
5. Create context layer abstracts (L0/L1)
6. Store in Qdrant + PostgreSQL

## 5. Search

Use `search_knowledge` to find relevant context:

```
Tool: search_knowledge
Arguments:
  query: "What is the return policy?"
  top_k: 5
```

The search pipeline:
1. Encodes your query (ColBERT + MUVERA via the multivector endpoint, BM25 locally)
2. Qdrant prefetches BM25 + MUVERA candidates and ranks them by exact ColBERT MaxSim, returning 25 results (5x oversampling)
3. OPA filters by your agent role and data classification
4. Optional metadata boosts (`rerank_options`) are applied
5. Returns the top 5 results

### With Summarization

```
Tool: search_knowledge
Arguments:
  query: "What is the return policy?"
  summarize: true
  summary_detail: "brief"
```

OPA policies control whether summarization is allowed, required, or denied based on data classification.

### Context Layers

For progressive loading, use the `layer` parameter:

```
Tool: search_knowledge
Arguments:
  query: "return policy"
  layer: "L0"
```

- **L0** — Abstract (~100 tokens): quick overview
- **L1** — Overview (~1-2k tokens): key details
- **L2** — Full chunks (default): complete content

Drill down into a specific document:

```
Tool: get_document
Arguments:
  doc_id: "<doc_id from search results>"
  layer: "L2"
```

## 6. Understand Policies

Powerbrain checks OPA policies on every request. The default configuration:

| Classification | Viewer | Analyst | Developer | Admin |
|---|---|---|---|---|
| public | read | read | read, write | full |
| internal | - | read | read, write | full |
| confidential | - | - | - | full |
| restricted | - | - | - | full + purpose |

Check what a specific role can access:

```
Tool: check_policy
Arguments:
  action: "read"
  resource: "knowledge"
  classification: "internal"
```

Policies are defined in `opa-policies/pb/data.json` and can be modified at runtime via the `manage_policies` tool (admin only).

## 7. Knowledge Graph

Query relationships between entities:

```
Tool: graph_query
Arguments:
  action: "find_node"
  label: "Document"
  properties: {"project": "customer-support"}
```

Find connections:

```
Tool: graph_query
Arguments:
  action: "get_neighbors"
  label: "Document"
  node_id: "<node_id>"
```

## 8. Sync a GitHub Repository

Instead of ingesting documents manually, you can sync an entire GitHub repository:

1. Copy the config template:
   ```bash
   cp ingestion/repos.yaml.example ingestion/repos.yaml
   ```

2. Add your repository:
   ```yaml
   repos:
     - name: "my-docs"
       url: "https://github.com/your-org/your-repo"
       branch: "main"
       collection: "pb_general"
       project: "my-docs"
       classification: "internal"
       auth: "pat"
       include: ["docs/**", "*.md"]
   ```

3. Ensure your GitHub PAT is configured:
   ```bash
   echo "ghp_your_token_here" > secrets/github_pat.txt
   ```

4. Trigger the sync:
   ```bash
   curl -X POST http://localhost:8081/sync/my-docs
   ```

The adapter syncs incrementally — only changed files are re-processed. The pb-worker automatically polls for updates every 5 minutes.

## Next Steps

- **[Sales-Demo Playbook](playbook-sales-demo.md)** — 15-minute walkthrough for decision-makers (role-aware search, PII vault, org-chart). Launch with `./scripts/quickstart.sh --demo` → visit `http://localhost:8095`.
- **[MCP Tool Reference](mcp-tools.md)** — All 23 tools with parameters
- **[Architecture](architecture.md)** — How the components interact
- **[Deployment Guide](deployment.md)** — Production setup, TLS, Docker Secrets
- **[AI Provider Proxy](../README.md#optional-ai-provider-proxy)** — Use Powerbrain transparently with any LLM
