"""VYAPAAR AI's independent, read-only MCP server."""

from __future__ import annotations

import sqlite3
from typing import Literal

from fastmcp import FastMCP

from data_access import database_path, ledger_workbook_path, open_readonly_database, select_rows
from ledger_tools import (
    get_customer_ledger as ledger_get_customer_ledger,
    get_ledger_anomalies as ledger_get_ledger_anomalies,
    get_ledger_balance as ledger_get_ledger_balance,
    get_ledger_summary as ledger_get_ledger_summary,
    get_ledger_transactions as ledger_get_ledger_transactions,
    list_ledger_entries as ledger_list_ledger_entries,
    prepare_ledger_entry as ledger_prepare_ledger_entry,
    search_ledger_entries as ledger_search_ledger_entries,
)
from ledger_sources import SOURCE_LABELS, load_ledger_records, source_summary


mcp = FastMCP("VYAPAAR AI MCP")


@mcp.tool(
    tags={"read-only", "health", "availability"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["health"], "side_effect": "none"}},
)
def health_check() -> dict[str, object]:
    """Check MCP availability and whether existing data sources can be read."""
    checks: dict[str, object] = {}
    for source, path, table in (
        ("sqlite", database_path(), "ledger_entries"),
        ("excel", ledger_workbook_path(), "Ledger"),
    ):
        try:
            if source == "sqlite":
                with open_readonly_database(path) as connection:
                    select_rows(connection, f"SELECT 1 FROM {table} LIMIT 1")
            else:
                records = load_ledger_records("excel")
                del records
            checks[source] = {
                "available": True,
                "source": SOURCE_LABELS[source],
            }
        except (FileNotFoundError, ValueError, OSError, sqlite3.Error) as exc:
            checks[source] = {
                "available": False,
                "source": SOURCE_LABELS[source],
                "error": str(exc),
            }
    return {
        "status": "ok" if all(item["available"] for item in checks.values()) else "degraded",
        "source": "sqlite.ledger_entries and excel.data/ledger.xlsx#Ledger (kept separate)",
        "sources": checks,
    }


@mcp.tool(
    tags={"read-only", "inventory", "supplier-support", "gnani"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["inventory"], "side_effect": "none"}},
)
def get_inventory(limit: int = 100, offset: int = 0) -> dict[str, object]:
    """List existing inventory joined to product details from SQLite."""
    _validate_general_pagination(limit, offset)
    with open_readonly_database() as connection:
        rows = select_rows(
            connection,
            """
            SELECT i.ProductID, p.ProductName, i.QuantityInStock, i.ReorderPoint,
                   p.CategoryID, c.CategoryName, p.SupplierID, p.DefaultSellingPrice
            FROM inventory AS i
            LEFT JOIN products AS p ON p.ProductID = i.ProductID
            LEFT JOIN categories AS c ON c.CategoryID = p.CategoryID
            ORDER BY p.ProductName, i.ProductID
            """,
        )
    return {
        "source": "sqlite.inventory+products+categories",
        "total": len(rows),
        "limit": limit,
        "offset": offset,
        "records": [
            {key: row[key] for key in row.keys()}
            for row in rows[offset : offset + limit]
        ],
    }


@mcp.tool(
    tags={"read-only", "inventory", "low-stock", "gnani"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["low_stock"], "side_effect": "none"}},
)
def get_low_stock_items(limit: int = 100, offset: int = 0) -> dict[str, object]:
    """List inventory at or below its configured reorder point."""
    _validate_general_pagination(limit, offset)
    with open_readonly_database() as connection:
        rows = select_rows(
            connection,
            """
            SELECT i.ProductID, p.ProductName, i.QuantityInStock, i.ReorderPoint,
                   p.CategoryID, c.CategoryName, p.SupplierID
            FROM inventory AS i
            LEFT JOIN products AS p ON p.ProductID = i.ProductID
            LEFT JOIN categories AS c ON c.CategoryID = p.CategoryID
            WHERE CAST(i.QuantityInStock AS REAL) <= CAST(i.ReorderPoint AS REAL)
            ORDER BY CAST(i.QuantityInStock AS REAL), p.ProductName
            """,
        )
    return {
        "source": "sqlite.inventory+products+categories",
        "total": len(rows),
        "limit": limit,
        "offset": offset,
        "records": [
            {key: row[key] for key in row.keys()}
            for row in rows[offset : offset + limit]
        ],
    }


@mcp.tool(
    tags={"read-only", "pricing", "product", "margin", "cost"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["pricing"], "side_effect": "none"}},
)
def analyze_product_pricing(product_query: str) -> dict[str, object]:
    """Return observed catalog price, sales, and purchase-cost metrics; no forecasts."""
    if not product_query.strip():
        raise ValueError("product_query must not be empty.")
    query = f"%{_escape_like(product_query.strip())}%"
    with open_readonly_database() as connection:
        products = select_rows(
            connection,
            """
            SELECT ProductID, ProductName, DefaultSellingPrice, StandardMarkup
            FROM products
            WHERE ProductName LIKE ? ESCAPE '\\' COLLATE NOCASE
            ORDER BY ProductName
            LIMIT 26
            """,
            (query,),
        )
        if len(products) > 25:
            raise ValueError("Product query is too broad; refine it.")
        if len(products) > 1:
            return {
                "source": "sqlite.products",
                "status": "ambiguous",
                "candidates": [
                    {"product_id": row["ProductID"], "product_name": row["ProductName"]}
                    for row in products
                ],
            }
        if not products:
            return {
                "source": "sqlite.products",
                "status": "not_found",
                "product_query": product_query,
            }
        product = products[0]
        sales = select_rows(
            connection,
            """
            SELECT COUNT(*) AS sale_rows,
                   COALESCE(SUM(CAST(Quantity AS REAL)), 0) AS units_sold,
                   COALESCE(SUM(CAST(TotalAmount AS REAL)), 0) AS sales_amount
            FROM sales_raw WHERE ProductID = ?
            """,
            (product["ProductID"],),
        )[0]
        costs = select_rows(
            connection,
            """
            SELECT COUNT(*) AS purchase_rows,
                   AVG(CAST(CostPerUnit AS REAL)) AS average_purchase_cost
            FROM purchase_orders WHERE ProductID = ?
            """,
            (product["ProductID"],),
        )[0]
    price = _as_number(product["DefaultSellingPrice"])
    cost = _as_number(costs["average_purchase_cost"])
    margin = ((price - cost) / price * 100) if price is not None and cost is not None and price > 0 else None
    return {
        "source": "sqlite.products+sales_raw+purchase_orders",
        "status": "available",
        "product_id": product["ProductID"],
        "product_name": product["ProductName"],
        "current_selling_price": price,
        "standard_markup_percent": _as_number(product["StandardMarkup"]),
        "observed_average_purchase_cost": cost,
        "observed_gross_margin_percent": round(margin, 2) if margin is not None else None,
        "purchase_cost_available": cost is not None,
        "sale_row_count": sales["sale_rows"],
        "units_sold": _as_number(sales["units_sold"]),
        "recorded_sales_amount": _as_number(sales["sales_amount"]),
        "recommendation": None,
        "note": "Observed data only; no competitor, elasticity, or forecast values are inferred.",
    }


@mcp.tool(
    tags={"read-only", "supplier", "vendor", "procurement"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["supplier"], "side_effect": "none"}},
)
def find_suppliers(
    query: str = "",
    category: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, object]:
    """Find suppliers and recorded purchase totals; does not contact suppliers."""
    _validate_general_pagination(limit, offset)
    query_text = f"%{_escape_like(query.strip())}%" if query.strip() else "%"
    category_text = f"%{_escape_like(category.strip())}%" if category and category.strip() else "%"
    with open_readonly_database() as connection:
        rows = select_rows(
            connection,
            """
            SELECT s.SupplierID, s.SupplierName, s.PrimaryCategory, s.ReliabilityScore,
                   COUNT(po.PO_ID) AS purchase_order_count,
                   COALESCE(SUM(CAST(po.TotalAmountSpent AS REAL)), 0) AS recorded_purchase_total
            FROM suppliers AS s
            LEFT JOIN purchase_orders AS po ON po.SupplierID = s.SupplierID
            WHERE s.SupplierName LIKE ? ESCAPE '\\' COLLATE NOCASE
              AND s.PrimaryCategory LIKE ? ESCAPE '\\' COLLATE NOCASE
            GROUP BY s.SupplierID, s.SupplierName, s.PrimaryCategory, s.ReliabilityScore
            ORDER BY CAST(s.ReliabilityScore AS REAL) DESC, s.SupplierName
            """,
            (query_text, category_text),
        )
    return {
        "source": "sqlite.suppliers+purchase_orders",
        "total": len(rows),
        "limit": limit,
        "offset": offset,
        "records": [
            {key: row[key] for key in row.keys()}
            for row in rows[offset : offset + limit]
        ],
        "external_supplier_calls_enabled": False,
    }


@mcp.tool(
    tags={"read-only", "growth", "metrics", "sales", "revenue", "receivables"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["growth"], "side_effect": "none"}},
)
def get_growth_metrics() -> dict[str, object]:
    """Summarize measured sales, invoices, expenses, and receivables from SQLite."""
    with open_readonly_database() as connection:
        sales = select_rows(
            connection,
            """
            SELECT COUNT(*) AS sale_rows,
                   COALESCE(SUM(CAST(TotalAmount AS REAL)), 0) AS recorded_sales
            FROM sales_raw
            """,
        )[0]
        invoices = select_rows(
            connection,
            """
            SELECT COUNT(*) AS invoice_count,
                   COALESCE(SUM(CAST(TotalInvoiceValue AS REAL)), 0) AS invoiced_amount
            FROM invoices
            """,
        )[0]
        expenses = select_rows(
            connection,
            """
            SELECT COUNT(*) AS expense_count,
                   COALESCE(SUM(CAST(AmountSpent AS REAL)), 0) AS recorded_expenses
            FROM expenses
            """,
        )[0]
        receivables = select_rows(
            connection,
            """
            SELECT COUNT(*) AS invoice_count,
                   COALESCE(SUM(CAST(AmountPending AS REAL)), 0) AS amount_pending
            FROM pending_payments
            """,
        )[0]
    return {
        "source": "sqlite.sales_raw+invoices+expenses+pending_payments",
        "recorded_sales": _as_number(sales["recorded_sales"]),
        "sales_row_count": sales["sale_rows"],
        "invoiced_amount": _as_number(invoices["invoiced_amount"]),
        "invoice_count": invoices["invoice_count"],
        "recorded_expenses": _as_number(expenses["recorded_expenses"]),
        "expense_count": expenses["expense_count"],
        "pending_receivables": _as_number(receivables["amount_pending"]),
        "pending_invoice_count": receivables["invoice_count"],
        "forecasts_or_growth_initiatives_included": False,
    }


@mcp.tool(
    tags={"read-only", "collections", "overdue", "receivables", "pending"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["collections"], "side_effect": "none"}},
)
def list_overdue_accounts(limit: int = 50, offset: int = 0) -> dict[str, object]:
    """List overdue invoices from the existing SQLite pending_payments table."""
    _validate_general_pagination(limit, offset)
    with open_readonly_database() as connection:
        rows = select_rows(
            connection,
            """
            SELECT pp.InvoiceID, pp.CustomerID, c.DisplayName AS customer_name,
                   pp.DueDate, pp.AmountPending, pp.DaysOverdue,
                   pp.call_status, pp.promise_date, pp.last_call_at
            FROM pending_payments AS pp
            LEFT JOIN customers AS c ON c.CustomerID = pp.CustomerID
            WHERE CAST(pp.DaysOverdue AS INTEGER) > 0
            ORDER BY CAST(pp.DaysOverdue AS INTEGER) DESC,
                     CAST(pp.AmountPending AS REAL) DESC
            """,
        )
    return {
        "source": "sqlite.pending_payments+customers",
        "total": len(rows),
        "limit": limit,
        "offset": offset,
        "records": [
            {key: row[key] for key in row.keys()}
            for row in rows[offset : offset + limit]
        ],
        "payment_execution_enabled": False,
    }


@mcp.tool(
    tags={"read-only", "ledger", "summary", "separate-sources"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["ledger_summary"], "side_effect": "none"}},
)
def get_ledger_summary() -> dict[str, object]:
    """Summarize SQLite and Excel ledgers separately; never combines their totals."""
    return ledger_get_ledger_summary()


@mcp.tool(
    tags={"read-only", "ledger", "list", "transactions", "entries"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["ledger_list", "ledger_transactions"], "side_effect": "none"}},
)
def list_ledger_entries(
    source: Literal["sqlite", "excel"],
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    """List ledger rows from exactly one selected source."""
    return ledger_list_ledger_entries(source, start_date, end_date, limit, offset)


@mcp.tool(
    tags={"read-only", "ledger", "customer", "history"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["ledger_customer"], "side_effect": "none"}},
)
def get_customer_ledger(
    customer: str,
    source: Literal["sqlite", "excel"],
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    """Get an exact-match customer ledger from exactly one selected source."""
    return ledger_get_customer_ledger(customer, source, start_date, end_date, limit, offset)


@mcp.tool(
    tags={"read-only", "ledger", "transactions", "history"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["ledger_transactions", "ledger_list"], "side_effect": "none"}},
)
def get_ledger_transactions(
    source: Literal["sqlite", "excel"],
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    """Get date-filtered ledger transactions from exactly one selected source."""
    return ledger_get_ledger_transactions(source, start_date, end_date, limit, offset)


@mcp.tool(
    tags={"read-only", "ledger", "balance", "net-movement"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["ledger_balance"], "side_effect": "none"}},
)
def get_ledger_balance(
    customer: str,
    source: Literal["sqlite", "excel"],
) -> dict[str, object]:
    """Calculate known balance movement and report unverified absolute balances."""
    return ledger_get_ledger_balance(customer, source)


@mcp.tool(
    tags={"read-only", "ledger", "search", "customer", "notes"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["ledger_search"], "side_effect": "none"}},
)
def search_ledger_entries(
    query: str,
    source: Literal["sqlite", "excel"],
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    """Search customer, transaction type, notes, or row ID in one source."""
    return ledger_search_ledger_entries(query, source, start_date, end_date, limit, offset)


@mcp.tool(
    tags={"read-only", "ledger", "draft", "prepare", "validation"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["ledger_draft"], "side_effect": "none"}},
)
def prepare_ledger_entry(
    customer: str,
    transaction_type: Literal["credit_given", "payment_received", "payment_missed"],
    amount: float,
    transaction_date: str,
    notes: str = "",
) -> dict[str, object]:
    """Validate a ledger draft without saving or posting it."""
    return ledger_prepare_ledger_entry(customer, transaction_type, amount, transaction_date, notes)


@mcp.tool(
    tags={"read-only", "ledger", "anomalies", "inconsistencies", "duplicates"},
    annotations={"readOnlyHint": True},
    meta={"vyapaar": {"capabilities": ["ledger_anomalies"], "side_effect": "none"}},
)
def get_ledger_anomalies() -> dict[str, object]:
    """Report source-specific ledger inconsistencies and candidate cross-source matches."""
    return ledger_get_ledger_anomalies()


def _validate_general_pagination(limit: int, offset: int) -> None:
    if isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ValueError("limit must be between 1 and 200.")
    if isinstance(offset, bool) or not 0 <= offset <= 1_000_000:
        raise ValueError("offset must be between 0 and 1000000.")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _as_number(value: object) -> float | None:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


if __name__ == "__main__":
    mcp.run(transport="stdio")
