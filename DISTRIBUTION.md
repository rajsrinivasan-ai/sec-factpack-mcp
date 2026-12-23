# Actor 1 Distribution Kit — `sec-factpack-mcp`

Everything needed to submit `raj_smb/sec-factpack-mcp` across MCP directories, GitHub awesome-lists, and the n8n Creator Hub in ~15 minutes.

## Live Canonical Links
- **Apify Store Page:** https://apify.com/raj_smb/sec-factpack-mcp
- **Apify Standby MCP Endpoint (Streamable HTTP):** `https://raj-smb--sec-factpack-mcp.apify.actor/mcp`
- **GitHub Repository:** https://github.com/rajsrinivasan-ai/sec-factpack-mcp
- **n8n + Resend Workflow Template:** `templates/n8n-sec-thesis-monitor.json`

---

## 1. Official MCP Registry (`registry.modelcontextprotocol.io`)
`server.json` is already committed at the repo root (`io.github.rajsrinivasan-ai/sec-factpack-mcp`).
Publish from your terminal via `mcp-publisher`:
```bash
# Install mcp-publisher (Homebrew or Go)
brew install mcp-publisher
# Authenticate with GitHub (rajsrinivasan-ai) and publish server.json
mcp-publisher login github
mcp-publisher publish
```
*Why first:* Glama, PulseMCP, and downstream MCP catalogs auto-ingest from the Official MCP Registry.

---

## 2. Glama (`glama.ai/mcp/servers`)
`glama.json` is committed at the repo root listing `rajsrinivasan-ai` as maintainer.
1. Open https://glama.ai/mcp/servers → click **Add Server**.
2. Paste `https://github.com/rajsrinivasan-ai/sec-factpack-mcp`.
3. Click **Claim Server** (verifies automatically via `glama.json`).
4. Paste Short Description:
   > Deterministic SEC EDGAR XBRL financial fact packs (10Y annual + 12Q quarterly), Reverse-DCF implied growth, 10-K/10-Q section extraction, and machine-checkable thesis claim verification with exact SEC provenance and point-in-time `as_of` filtering.

---

## 3. Smithery (`smithery.ai`)
Publish via Smithery CLI or Web UI:
```bash
npx -y @smithery/cli mcp publish "https://raj-smb--sec-factpack-mcp.apify.actor/mcp" -n rajsrinivasan-ai/sec-factpack-mcp
```
Or submit `https://github.com/rajsrinivasan-ai/sec-factpack-mcp` at https://smithery.ai/new.

---

## 4. PulseMCP (`pulsemcp.com/servers`)
Submit at https://www.pulsemcp.com/submit:
- **Name:** `SEC Fact-Pack MCP`
- **GitHub URL:** `https://github.com/rajsrinivasan-ai/sec-factpack-mcp`
- **Remote MCP URL:** `https://raj-smb--sec-factpack-mcp.apify.actor/mcp`
- **Category:** `Finance & Data`
- **Description:** `Deterministic SEC EDGAR XBRL financial fact packs, Reverse-DCF solver, falsifiable thesis claim verifier, and 10-K/10-Q section extractor with full filing provenance and point-in-time as_of filtering.`

---

## 5. `awesome-mcp-servers` GitHub PR Entry
Target repos: `punkpeye/awesome-mcp-servers` and `wong2/awesome-mcp-servers` (under **Finance & Fintech**).
Exact Markdown bullet to submit once Glama indexes the repo:
```markdown
- [rajsrinivasan-ai/sec-factpack-mcp](https://github.com/rajsrinivasan-ai/sec-factpack-mcp) 🐍 ☁️ - Deterministic SEC EDGAR XBRL financial fact packs, Reverse-DCF implied growth, 10-K/10-Q section extraction, and falsifiable thesis claim monitoring with exact filing provenance and point-in-time `as_of` filtering.
```

---

## 6. n8n Creator Hub (`creators.n8n.io`)
1. Sign up / log in at https://creators.n8n.io → **Share new template**.
2. Upload `templates/n8n-sec-thesis-monitor.json` (already sanitized with zero hardcoded keys + canvas Sticky Notes explaining setup).
3. Recommended copy:
   - **Title:** `Automated Weekly SEC Financial Thesis Monitor with Apify MCP & Resend Alerts`
   - **Summary:** `Automatically audit public-company investment theses every Monday against live SEC EDGAR XBRL filings. Define machine-checkable rules (e.g., 5Y ROIC >= 25%, Net Debt/EBITDA <= 1.5x, TTM gross margin >= 65%), evaluate them deterministically via the SEC Fact-Pack Apify Actor (zero LLM math hallucinations), and receive formatted HTML breach alerts via Resend with exact SEC filing provenance.`
   - **Tags:** `Finance`, `AI`, `Apify`, `SEC EDGAR`, `Resend`, `Monitoring`

---

## 7. Short Community Post (n8n Community / Reddit `r/mcp` / `r/n8n`)
> **Title:** I built a zero-LLM-hallucination SEC EDGAR Fact-Pack MCP server (point-in-time XBRL + Reverse-DCF + automated thesis claim monitor)
>
> One of the biggest failure modes when building AI finance agents in Claude, Cursor, or n8n is letting the LLM do financial arithmetic or pull stale ratios from training memory.
>
> I open-sourced and deployed **SEC Fact-Pack MCP** — a deterministic Python + SEC EDGAR XBRL server that returns content-addressed Fact Packs with exact filing provenance (`accession_no`, `form`, `filed`, `tag`) on every number:
> - **5 MCP tools over Streamable HTTP:** `get_company_fact_pack` (10Y annual + 12Q quarterly + Reverse-DCF), `verify_falsifiable_claims`, `get_filing_section` (TOC-skipping 10-K/10-Q Items 1, 1A, 7), `list_recent_filings`, and `compare_companies`
> - **Strict `as_of` point-in-time filtering** so historical evaluations never leak future filings
> - **Free companion n8n + Resend workflow** that checks your watchlist claims weekly and emails an HTML provenance table only when a claim breaches
> - **Fair Pay-Per-Event billing on Apify** (never billed on invalid tickers or upstream errors) or self-host via Docker/Railway
>
> GitHub + n8n template: https://github.com/rajsrinivasan-ai/sec-factpack-mcp
> Apify Store & Standby MCP: https://apify.com/raj_smb/sec-factpack-mcp
> *(Impersonal SEC EDGAR data extraction and deterministic math only — not investment advice.)*
