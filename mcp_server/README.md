# VYAPAAR AI MCP server

This is a separate, initially read-only FastMCP server. It does not replace or
modify the existing FastAPI or Express services. It reads the existing SQLite
database and ledger workbook independently. It does not post, edit, delete,
merge, synchronize, or repair business records.

## Requirements

- Python 3.11 or newer
- The MCP-specific dependencies in `requirements.txt`
- The existing repository files `sme_data.db` and `data/ledger.xlsx`

The `.venv` below is local to this MCP server. Do not install its dependencies
globally.

```powershell
Set-Location "C:\path\to\Vyapaar-AI"
py -3.13 -m venv .\mcp_server\.venv
& .\mcp_server\.venv\Scripts\python.exe -m pip install -r .\mcp_server\requirements.txt
```

If Python 3.13 is not available, use another installed Python 3.11+ interpreter
by replacing `py -3.13` with that interpreter's launcher/path.

## Configure data paths

Paths are resolved relative to the repository root unless absolute. The default
paths match this repository. No API keys or provider credentials are needed.

```powershell
$env:VYAPAAR_DB_PATH = (Resolve-Path .\sme_data.db).Path
$env:VYAPAAR_LEDGER_XLSX = (Resolve-Path .\data\ledger.xlsx).Path
```

The matching variable names are also listed in `.env.example`; the server does
not load that file automatically.

## Run using STDIO

Run this in the MCP client's server configuration. STDIO is a protocol
transport; do not type into the server terminal while it is running.

```powershell
& .\mcp_server\.venv\Scripts\python.exe .\mcp_server\server.py
```

Example VS Code MCP server configuration (adjust the absolute paths for your
machine):

```json
{
  "servers": {
    "vyapaar-ai": {
      "type": "stdio",
      "command": "C:\\path\\to\\Vyapaar-AI\\mcp_server\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\Vyapaar-AI\\mcp_server\\server.py"],
      "env": {
        "VYAPAAR_DB_PATH": "C:\\path\\to\\Vyapaar-AI\\sme_data.db",
        "VYAPAAR_LEDGER_XLSX": "C:\\path\\to\\Vyapaar-AI\\data\\ledger.xlsx"
      }
    }
  }
}
```

## Test

Run the automated suite from the repository root:

```powershell
& .\mcp_server\.venv\Scripts\python.exe -m unittest discover -s .\mcp_server\tests -v
```

The tests use temporary SQLite and Excel fixtures. They do not write to the
project's existing database or workbooks.

## Available tools

General:

- `health_check`
- `get_inventory`
- `get_low_stock_items`
- `analyze_product_pricing`
- `find_suppliers`
- `get_growth_metrics`
- `list_overdue_accounts`
- `get_ledger_summary`

Ledger:

- `list_ledger_entries`
- `get_customer_ledger`
- `get_ledger_transactions`
- `get_ledger_balance`
- `search_ledger_entries`
- `prepare_ledger_entry`
- `get_ledger_anomalies`

All ledger queries require a source (`sqlite` or `excel`). Responses label the
source. Summary and anomaly tools keep source results separate and identify
cross-source signature comparisons as candidates only. Pagination is limited
to 200 records per page; date filters accept `YYYY-MM-DD`.

The documented transaction effects are `credit_given` increases the customer
receivable balance, `payment_received` decreases it, and `payment_missed` has
no effect. These are not standard accounting debit/credit classifications.
No verified opening balance or complete-history guarantee exists, so tools
report net movement and recorded balances separately and do not claim an
authoritative absolute balance.

`prepare_ledger_entry` returns a draft with `persisted: false`. There are no
payment execution, supplier-call, purchase-order, ledger-posting, edit, or
delete tools. Owner identity and an explicit, auditable approval workflow must
be implemented before consequential operations are considered.

## FastAPI Gnani integration

The existing FastAPI application uses `gnani_client.py` to launch this server
over STDIO on first use and keep the MCP client process open across requests.
The client discovers tool names, descriptions, input/output schemas, annotations,
and capability metadata from MCP at runtime. Gnani resolves business
capabilities against the discovered tools and validates proposed arguments
against each discovered input schema before invocation; the legacy
`MCP_TOOL_ALLOWLIST` export is retained for compatibility but is not used to
authorize execution. The client fails closed unless a tool explicitly declares
itself read-only and does not declare side effects or mutation behavior.

Gnani routes requests to the Pricing, Supplier, Growth, Collections, and Ledger
agents. It can combine Pricing with Supplier for product comparisons and Growth
with Collections for business-health questions that also need overdue-payment
follow-up. Results include structured evidence, recommendations, missing-data
notes, and source attribution. SQLite and Excel ledger results remain separate;
an unavailable source is reported rather than silently omitted.

For a purchase plan on one exact product, Gnani compares recorded on-hand
quantity with its configured reorder point and reports only the minimum quantity
to reach that threshold. This is not a demand forecast or final order quantity:
units, lead time, demand, supplier minimums and availability, purchase cost, and
target stock are not available. If the product is unspecified, Gnani asks for
clarification; it never creates an order.

Supplier-call and Collections follow-up requests may produce draft-only
proposals. They are marked `not_executed`; the Gnani MCP route does not invoke
Bolna or any outbound messaging integration. Live consequential actions remain
disabled until verified owner identity, explicit approval, and a safe execution
adapter are implemented. Ledger access through this route is read-only.

Install the application requirements in the application's virtual environment
to include the compatible FastMCP client:

```powershell
python -m pip install -r .\requirements.txt
```

The existing FastAPI lifespan requires `SARVAM_API_KEY` in the application's
environment (or root `.env`). `GNANI_API_KEY` is needed for the existing voice
transcription route. Start the dashboard and API from the repository root:

```powershell
& .\mcp_server\.venv\Scripts\python.exe -m uvicorn api:app --host 127.0.0.1 --port 8000
```

The MCP subprocess defaults to `mcp_server\.venv\Scripts\python.exe` on
Windows. Keep the API bound to localhost for this local development setup.

By default, the client launches `mcp_server\.venv\Scripts\python.exe` on
Windows (or the matching `.venv/bin/python` on Unix-like systems). Set
`VYAPAAR_MCP_PYTHON` in the application's environment to override the
interpreter path. MCP subprocesses receive only runtime path variables, not
the application's provider credentials.

The dashboard submits supported read-only business questions to
`POST /api/gnani/orchestrate`; unsupported general chat requests continue to
use the existing `/api/chat` route. The Gnani voice transcription endpoint is
unchanged. The new MCP route cannot call, post orders, change ledger records,
or make payments.

The existing application does not implement verified owner authentication.
Legacy consequential routes remain outside this MCP integration and must not
be treated as owner-authorized until a verified identity and approval/audit
workflow are added.
