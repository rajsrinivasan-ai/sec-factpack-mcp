# SEC Fact-Pack MCP Server & Apify Actor (`sec-factpack-mcp`)

[![sec-factpack-mcp MCP server](https://glama.ai/mcp/servers/rajsrinivasan-ai/sec-factpack-mcp/badges/score.svg)](https://glama.ai/mcp/servers/rajsrinivasan-ai/sec-factpack-mcp)

**Deterministic SEC EDGAR financial Fact Packs, Reverse-DCF implied growth, falsifiable thesis monitoring, and 10-K/10-Q section extraction — built for AI agents (MCP) and automated research pipelines (Apify Batch & REST).**

> **Zero LLM math. Zero hallucinated margins. Full SEC XBRL provenance on every number.**

### Try Online on Glama
Browse all 5 tools, inspect the server's quality score, or test it directly in your browser using [MCP Inspector](https://glama.ai/mcp/inspector) via the [Glama MCP server listing](https://glama.ai/mcp/servers/rajsrinivasan-ai/sec-factpack-mcp).

---

## Why Deterministic SEC Fact Packs Beat Raw LLM Finance Outputs

Ask an LLM directly for Apple's 5-year average ROIC, Net Debt / EBITDA, or FCF margin stability and you get stale training data, blended fiscal years, and unverified arithmetic.

`sec-factpack-mcp` replaces guesswork with a **pure Python + SEC EDGAR XBRL** pipeline:

- **100% Verifiable Provenance:** Every figure traces back to its exact US-GAAP / DEI XBRL tag, SEC form (`10-K` / `10-Q`), filing date, period end, accession number, or explicit deterministic formula.
- **Point-in-Time (`as_of`) Filtering:** Pass `as_of="2023-12-31"` to filter out all filings submitted after that date — eliminating look-ahead bias for backtesting and historical thesis audits.
- **Deterministic Quality & Valuation Metrics:** Computes 10-year annual series, quarterly series, TTM metrics, 5Y average/min ROIC, 5Y FCF margin & stability, 10Y max revenue drawdown, Net Debt / EBITDA, interest coverage, 5Y share count dilution/buybacks, EV/EBIT, FCF yield, and **Reverse-DCF implied FCF growth**.
- **Falsifiable Thesis Verification:** Turn investment assumptions into machine-checkable rules (`roic_5y_avg >= 0.20`, `net_debt_to_ebitda <= 2.0`) and receive deterministic `active`, `review_required`, `invalidated`, or `incomplete_data` verdicts.
- **Targeted 10-K / 10-Q Section Extraction:** Pull clean text for Item 1 (Business), Item 1A (Risk Factors), Item 7 (MD&A), etc., with exact SEC EDGAR links and paragraph references.

---

## Available MCP Tools

| Tool | What It Returns | Pay-Per-Event Price |
| --- | --- | --- |
| `get_company_fact_pack` | Full deterministic Fact Pack (10Y annual + quarterly series, 16 quality metrics, optional valuation + Reverse-DCF when `share_price` is supplied, recent filings, provenance). | **$0.05** |
| `verify_falsifiable_claims` | Deterministic pass / breach evaluation of user-defined thesis claims against SEC Fact Pack metrics with margins vs. threshold and provenance. | **$0.02** |
| `get_filing_section` | Clean extracted text of a `10-K` or `10-Q` item (e.g., `1A` Risk Factors, `7` MD&A) with exact accession citation and EDGAR URL. | **$0.03** |
| `list_recent_filings` | Recent SEC filings filtered by form type (`10-K`, `10-Q`, `8-K`, etc.) with filing dates, report dates, accession numbers, and EDGAR URLs. | **$0.005** |
| `compare_companies` | Side-by-side deterministic financial quality comparison across multiple US tickers. | **$0.08** |

**Fair Billing Guarantee:** Pay-Per-Event charges are triggered **only after** a request succeeds and returns valid, non-empty SEC data. Unknown tickers, SEC EDGAR transient errors, validation errors, and empty results are **never charged**.

---

## Quickstart: Connect via MCP (Apify Standby)

Your Apify Standby Streamable HTTP MCP endpoint is:

```text
https://raj-smb--sec-factpack-mcp.apify.actor/mcp
```

Authenticate using your Apify API token via `Authorization: Bearer <APIFY_API_TOKEN>`.

### 1. Claude Desktop

Add to your `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "sec-factpack": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://raj-smb--sec-factpack-mcp.apify.actor/mcp",
        "--header",
        "Authorization: Bearer ${APIFY_API_TOKEN}"
      ],
      "env": {
        "APIFY_API_TOKEN": "apify_api_YOUR_TOKEN_HERE"
      }
    }
  }
}
```

### 2. Cursor

Add to `.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global):

```json
{
  "mcpServers": {
    "sec-factpack": {
      "url": "https://raj-smb--sec-factpack-mcp.apify.actor/mcp",
      "headers": {
        "Authorization": "Bearer apify_api_YOUR_TOKEN_HERE"
      }
    }
  }
}
```

### 3. n8n MCP Client & Weekly Thesis Monitor Workflow

**Option A — Live AI Agent (n8n MCP Client Tool node):**
- **SSE / Streamable HTTP Endpoint:** `https://raj-smb--sec-factpack-mcp.apify.actor/mcp`
- **Authentication:** Header Auth → `Authorization: Bearer apify_api_YOUR_TOKEN_HERE`

**Option B — Automated Weekly Thesis Breach Alerts (Resend Email):**
Import [templates/n8n-sec-thesis-monitor.json](./templates/n8n-sec-thesis-monitor.json) directly into n8n. Set environment variables `APIFY_API_TOKEN`, `RESEND_API_KEY`, `ALERT_FROM_EMAIL`, and `ALERT_TO_EMAIL`, customize your watchlist claims in the **Watchlist Config** node, and activate the weekly schedule.

---

## Quickstart: Apify Batch API

Run the Actor synchronously and fetch the dataset items directly via `curl`:

### Generate a Company Fact Pack with Reverse-DCF

```bash
curl -X POST "https://api.apify.com/v2/acts/raj_smb~sec-factpack-mcp/run-sync-get-dataset-items?token=${APIFY_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "fact_pack",
    "tickers": ["AAPL"],
    "share_price": 225.0,
    "wacc": 0.10,
    "terminal_growth": 0.025
  }'
```

### Verify Falsifiable Thesis Claims

```bash
curl -X POST "https://api.apify.com/v2/acts/raj_smb~sec-factpack-mcp/run-sync-get-dataset-items?token=${APIFY_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "verify_claims",
    "tickers": ["MSFT"],
    "claims": [
      {
        "id": "fc_roic",
        "claim": "5Y average ROIC >= 20%",
        "metric": "roic_5y_avg",
        "operator": ">=",
        "threshold": 0.20,
        "window": "5y_avg",
        "on_breach": "invalidate"
      },
      {
        "id": "fc_leverage",
        "claim": "Net Debt / EBITDA <= 1.5x",
        "metric": "net_debt_to_ebitda",
        "operator": "<=",
        "threshold": 1.5,
        "window": "ttm",
        "on_breach": "review"
      }
    ]
  }'
```

### Compare Multiple Companies

```bash
curl -X POST "https://api.apify.com/v2/acts/raj_smb~sec-factpack-mcp/run-sync-get-dataset-items?token=${APIFY_API_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "compare_companies",
    "tickers": ["AAPL", "MSFT", "GOOGL"]
  }'
```

---

## Self-Hosting on Railway (Standalone MCP + REST API)

This repository includes a production `Dockerfile` and `railway.json` with `/health` healthcheck configured out of the box.

1. Deploy the repository to Railway (automatically detects `Dockerfile` and `railway.json`).
2. Configure environment variables in Railway:
   - `FACTPACK_SERVER_MODE=true` (automatically enabled whenever `PORT` is set outside Apify)
   - `SEC_EDGAR_USER_AGENT="YourAppName/1.0 (contact@yourdomain.com)"` (required by SEC EDGAR fair-access policy)
   - `FACTPACK_API_KEY="your-secret-bearer-token"` (optional; when set, guards `/api/v1/*` JSON REST endpoints with `Authorization: Bearer <key>`)
3. Endpoints exposed on your Railway domain:
   - `GET /health` — Healthcheck (`200 {"status": "ok", ...}`)
   - `GET /` — Server metadata & endpoint discovery
   - `POST /mcp` (Streamable HTTP) — Native MCP endpoint for Claude, Cursor, and n8n
   - `POST /api/v1/fact-pack` — JSON REST endpoint for `get_company_fact_pack`
   - `POST /api/v1/claims/verify` — JSON REST endpoint for `verify_falsifiable_claims`
   - `POST /api/v1/filings` — JSON REST endpoint for `list_recent_filings`
   - `POST /api/v1/filings/section` — JSON REST endpoint for `get_filing_section`
   - `POST /api/v1/compare` — JSON REST endpoint for `compare_companies`

---

## Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Run the test suite
pytest -q

# Start standalone MCP + REST server on http://localhost:3000
FACTPACK_SERVER_MODE=true SEC_EDGAR_USER_AGENT="LocalDev/0.1 (dev@example.com)" python -m src.main
```

---

## Disclaimer

> Impersonal SEC EDGAR data extraction and deterministic financial calculations for informational and research purposes only. Not investment advice, fiduciary advice, or a solicitation to buy or sell any security.
