# Vyapaar AI

Vyapaar AI is a business dashboard and assistant for small and medium-sized
businesses. The FastAPI application serves the dashboard and existing business

> **Built for grounded business insights:** Specialist agents handle focused questions, while ledger tools remain read-only and identify their data sources.
APIs. Gnani classifies supported queries and routes them to specialist agents.
For read-only data operations, the application starts a local MCP server over
STDIO and discovers its tools and schemas at runtime.

> **Data and privacy:** This repository expects an existing local SQLite
> database (`sme_data.db`) and may use local Excel workbooks. Business data
> files, credentials, and machine-specific MCP configuration must not be
> published. They are not included as setup fixtures.

## Architecture and request flow

```mermaid
flowchart TD
    U[Business owner] --> D[Dashboard chat]
    D -->|POST /api/gnani/orchestrate| F[FastAPI]
    F --> G[Gnani orchestration]
    G --> I[Intent classification]
    I --> R{Select agent}
    R -->|Select one or more| A[Pricing · Supplier · Growth · Collections · Ledger agents]
    A -->|Resolve available capability| M[MCP client]
    M -->|Discover and invoke over STDIO| MS[MCP server]
    MS -->|Domain-specific read-only tools| B[(Existing business data)]
    MS -->|Ledger source sqlite| DB[(SQLite ledger_entries)]
    MS -->|Separate ledger source, when requested| XLSX[Local ledger workbook]
    B --> OUT[Evidence and source-labelled result]
    DB --> OUT
    XLSX --> OUT
    OUT --> G
    G -->|Structured result, agent/tool/source metadata| D
    D --> U
```

SQLite is the authoritative ledger. Excel is not an authoritative fallback;
MCP may read it as a separately attributed source for comparison. The MCP
Ledger tools do not write, reconcile, or delete records. `prepare_ledger_entry`
returns a non-persisted draft. The Node.js ledger endpoints are disabled with
HTTP 503 rather than using Excel as a substitute.

## Agents and integrations

| Agent | Current data path |
|---|---|
| Ledger | Application-managed MCP STDIO client; read-only ledger tools |
| Pricing | MCP `analyze_product_pricing` |
| Supplier | MCP `find_suppliers` |
| Growth | MCP `get_growth_metrics` |
| Collections | MCP `list_overdue_accounts` |

MCP supports dynamic tool discovery, schema validation, timeouts, safe read-only
policy checks, and managed connection shutdown through FastAPI lifespan. The
dashboard uses the existing chat UI and displays agent, tool, source, and error
information from the Gnani orchestration endpoint. Unsupported general chat
can continue through the existing `/api/chat` route.

Consequential actions such as external calls, payment execution, ledger writes,
and workbook exports are not authorized by this MCP integration. A verified
owner identity and auditable approval mechanism is not currently available.

## Requirements

- Python 3.11+
- Node.js 18+ (for the existing Express services)
- Existing project data files supplied through a trusted local setup
- Provider credentials only for features that require them

## Local setup

Clone the repository and create an application environment:

```powershell
git clone https://github.com/D-Harsha-vardhan/Vyapaar_AI.git
cd Vyapaar_AI
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Populate only the credentials required for your enabled features. Never commit
`.env` or paste secret values into issues, logs, or source files.

The API requires:

- `SARVAM_API_KEY` for application startup.
- An existing, valid `sme_data.db`; startup fails rather than creating a
  missing/undersized database.

Other environment settings, including `GNANI_API_KEY`, Bolna credentials,
webhook secrets, and agent IDs, are needed only for their respective existing
integrations. Configure actual production data paths locally with
`VYAPAAR_DB_PATH` and `VYAPAAR_LEDGER_XLSX` when needed. Do not use production
files in tests.

### MCP server environment

Create a separate environment for the MCP server:

```powershell
py -3.13 -m venv .\mcp_server\.venv
& .\mcp_server\.venv\Scripts\python.exe -m pip install -r .\mcp_server\requirements.txt
```

The application selects this environment automatically on Windows when it
exists. Configure paths using environment variables rather than committing
absolute paths in `.mcp.json`.

To connect VS Code independently, add a machine-local MCP configuration that
points to the local `mcp_server\server.py` and its environment. VS Code's MCP
connection and FastAPI's application-managed MCP connection are separate
processes.

## Run locally

Start FastAPI from the repository root:

```powershell
.\.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8080
```

The dashboard is served by FastAPI. Keep local development bound to localhost.
The existing Node.js service may be started separately for its supported
collections functionality:

```powershell
npm install
npm start
```

Node.js ledger read/write routes intentionally return HTTP 503; use FastAPI for
the SQLite-authoritative ledger endpoints.

## MCP tools

The MCP server exposes read-only business tools for health, inventory, pricing,
suppliers, growth, overdue accounts, and ledger operations:

- `health_check`
- `get_inventory`
- `get_low_stock_items`
- `analyze_product_pricing`
- `find_suppliers`
- `get_growth_metrics`
- `list_overdue_accounts`

- `list_ledger_entries`
- `get_customer_ledger`
- `get_ledger_transactions`
- `get_ledger_balance`
- `search_ledger_entries`
- `prepare_ledger_entry` (draft only)
- `get_ledger_summary`
- `get_ledger_anomalies`

Source-specific ledger queries require an explicit source (`sqlite` or `excel`)
and return source attribution. Summary and anomaly results report sources
separately. The system does not automatically reconcile historical
discrepancies or infer verified opening balances.

## Tests

Run the MCP and Gnani tests from the project root using the MCP environment:

```powershell
& .\mcp_server\.venv\Scripts\python.exe -m unittest discover -s .\mcp_server\tests -p "test_*.py" -v
```

Tests use temporary databases and workbooks. Do not point test environment
variables at production files.

## Data handling and security

- Keep `.env`, provider credentials, local MCP configuration, databases, and
  business workbooks out of public commits.
- SQLite queries through MCP use read-only connections.
- Excel data is never substituted for missing authoritative SQLite data.
- Ledger mutation requests through the Gnani read-only route are blocked.
- Do not enable consequential operations without verified owner identity and
  explicit approval.
