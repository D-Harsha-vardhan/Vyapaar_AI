from __future__ import annotations

import hashlib
import importlib
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx
from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gnani_client import GnaniMCPClient  # noqa: E402
from gnani_orchestrator import AgentStep, OrchestrationPlan  # noqa: E402


class GnaniEndToEndTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.fixture_root = Path(cls.temp.name)
        cls.database = cls.fixture_root / "fixture.db"
        cls.workbook = cls.fixture_root / "ledger.xlsx"
        cls._create_database(cls.database)
        cls._create_workbook(cls.workbook)
        cls.fixture_hashes = {
            cls.database: cls._hash(cls.database),
            cls.workbook: cls._hash(cls.workbook),
        }

        cls.production_files = (
            ROOT / "sme_data.db",
            ROOT / "data" / "ledger.xlsx",
        )
        cls.production_hashes = {
            path: cls._hash(path) if path.is_file() else None
            for path in cls.production_files
        }

        api_database = cls.fixture_root / "api-import.db"
        production_database = ROOT / "sme_data.db"
        original_connect = sqlite3.connect

        def isolated_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
            if (
                isinstance(database, (str, os.PathLike))
                and Path(database).resolve() == production_database.resolve()
            ):
                database = api_database
            return original_connect(database, *args, **kwargs)

        with patch.object(sqlite3, "connect", side_effect=isolated_connect):
            cls.api = importlib.import_module("api")

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            for path, before in cls.production_hashes.items():
                after = cls._hash(path) if path.is_file() else None
                if after != before:
                    raise AssertionError(f"Integration tests modified production file: {path}")
        finally:
            cls.temp.cleanup()

    @classmethod
    def _create_database(cls, path: Path) -> None:
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                """
                CREATE TABLE categories (
                    CategoryID TEXT PRIMARY KEY,
                    CategoryName TEXT
                );
                CREATE TABLE suppliers (
                    SupplierID TEXT PRIMARY KEY,
                    SupplierName TEXT,
                    PrimaryCategory TEXT,
                    ReliabilityScore REAL
                );
                CREATE TABLE products (
                    ProductID TEXT PRIMARY KEY,
                    ProductName TEXT,
                    CategoryID TEXT,
                    SupplierID TEXT,
                    DefaultSellingPrice REAL,
                    StandardMarkup REAL
                );
                CREATE TABLE inventory (
                    ProductID TEXT,
                    QuantityInStock REAL,
                    ReorderPoint REAL
                );
                CREATE TABLE purchase_orders (
                    PO_ID TEXT,
                    ProductID TEXT,
                    SupplierID TEXT,
                    CostPerUnit REAL,
                    TotalAmountSpent REAL
                );
                CREATE TABLE sales_raw (
                    ProductID TEXT,
                    Quantity REAL,
                    TotalAmount REAL
                );
                CREATE TABLE invoices (
                    InvoiceID TEXT,
                    TotalInvoiceValue REAL
                );
                CREATE TABLE expenses (
                    AmountSpent REAL
                );
                CREATE TABLE customers (
                    CustomerID TEXT PRIMARY KEY,
                    DisplayName TEXT
                );
                CREATE TABLE pending_payments (
                    InvoiceID TEXT,
                    CustomerID TEXT,
                    DueDate TEXT,
                    AmountPending REAL,
                    DaysOverdue INTEGER,
                    call_status TEXT,
                    promise_date TEXT,
                    last_call_at TEXT
                );
                CREATE TABLE ledger_entries (
                    id INTEGER PRIMARY KEY,
                    customer_name TEXT,
                    type TEXT,
                    amount REAL,
                    balance REAL,
                    notes TEXT,
                    created_at TEXT
                );
                INSERT INTO categories VALUES ('C1', 'Grocery');
                INSERT INTO suppliers VALUES ('S1', 'Rice Supply', 'Grocery', 0.9);
                INSERT INTO products
                    VALUES ('P1', 'Rice', 'C1', 'S1', 10.0, 25.0);
                INSERT INTO inventory VALUES ('P1', 2, 5);
                INSERT INTO purchase_orders
                    VALUES ('PO1', 'P1', 'S1', 6.0, 60.0);
                INSERT INTO sales_raw VALUES ('P1', 5, 50.0);
                INSERT INTO invoices VALUES ('I1', 50.0);
                INSERT INTO expenses VALUES (12.0);
                INSERT INTO customers VALUES ('C1', 'ABC Store');
                INSERT INTO customers VALUES ('C2', 'ABC');
                INSERT INTO pending_payments
                    VALUES ('I-OVER', 'C1', '2026-01-10', 45.0, 12, 'pending', NULL, NULL);
                INSERT INTO pending_payments
                    VALUES ('I-CURRENT', 'C2', '2026-12-31', 20.0, 0, 'pending', NULL, NULL);
                INSERT INTO ledger_entries
                    (id, customer_name, type, amount, balance, notes, created_at)
                VALUES
                    (1, 'ABC', 'credit_given', 100.0, 100.0, 'invoice', '2026-01-02'),
                    (2, 'ABC', 'payment_received', 30.0, 90.0, 'payment', '2026-01-03'),
                    (3, 'ABC', 'payment_received', 30.0, 60.0, 'payment duplicate', '2026-01-03'),
                    (4, 'ABC Store', 'credit_given', 55.0, 55.0, 'invoice', '2026-01-04');
                """
            )
            connection.commit()
        finally:
            connection.close()

    @classmethod
    def _create_workbook(cls, path: Path) -> None:
        workbook = Workbook()
        customers = workbook.active
        customers.title = "Customers"
        customers.append(["Name", "Phone", "Balance"])
        customers.append(["ABC", "000", 60.0])
        customers.append(["ABC Store", "111", 55.0])

        ledger = workbook.create_sheet("Ledger")
        ledger.append(["Date", "Customer", "Type", "Amount", "Balance", "Notes"])
        ledger.append(
            [datetime(2026, 1, 2), "ABC", "credit_given", 100.0, 100.0, "invoice"]
        )
        ledger.append(
            [
                datetime(2026, 1, 3),
                "ABC",
                "payment_received",
                30.0,
                90.0,
                "payment",
            ]
        )
        ledger.append(
            [
                datetime(2026, 1, 3),
                "ABC",
                "payment_received",
                30.0,
                60.0,
                "payment duplicate",
            ]
        )
        ledger.append(
            [
                datetime(2026, 1, 4),
                "ABC Store",
                "credit_given",
                55.0,
                55.0,
                "invoice",
            ]
        )
        workbook.save(path)
        workbook.close()

    @staticmethod
    def _hash(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    async def asyncSetUp(self) -> None:
        self._environment = patch.dict(
            os.environ,
            {
                "VYAPAAR_DB_PATH": str(self.database),
                "VYAPAAR_LEDGER_XLSX": str(self.workbook),
                "VYAPAAR_MCP_PYTHON": str(Path(sys.executable).resolve()),
            },
        )
        self._environment.start()
        self._network_guard = patch(
            "requests.sessions.Session.request",
            autospec=True,
            side_effect=AssertionError("Outbound HTTP is disabled in this test suite."),
        )
        self.outbound_requests = self._network_guard.start()
        self._previous_gnani_client = self.api.gnani_mcp_client
        self.gnani_client = GnaniMCPClient()
        self.api.gnani_mcp_client = self.gnani_client

        # ASGITransport skips application lifespan startup, which initializes persistent app tables.
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.api.app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self) -> None:
        try:
            await self.http.aclose()
            await self.gnani_client.close()
            self.assertEqual(self.outbound_requests.call_count, 0)
            for path, before in self.fixture_hashes.items():
                self.assertEqual(self._hash(path), before, f"Fixture was modified: {path}")
        finally:
            self.api.gnani_mcp_client = self._previous_gnani_client
            self._network_guard.stop()
            self._environment.stop()

    async def _post(self, message: str, **extra: object) -> httpx.Response:
        return await self.http.post(
            "/api/gnani/orchestrate",
            json={"message": message, **extra},
        )

    def _assert_success(self, response: httpx.Response) -> dict[str, object]:
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "success", result)
        return result

    async def test_customer_ledger_summaries_and_read_only_tools(self) -> None:
        summary = self._assert_success(await self._post("Show ledger summary"))
        summary_result = summary["results"][0]["result"]
        self.assertEqual(set(summary_result["sources"]), {"sqlite", "excel"})
        self.assertFalse(summary_result["records_merged"])
        self.assertFalse(summary_result["records_synchronized"])
        self.assertIn("sqlite.ledger_entries", summary["sources"])
        self.assertIn("excel.data/ledger.xlsx#Ledger", summary["sources"])

        balance = self._assert_success(await self._post("What does customer ABC owe?"))
        balance_results = [
            item["result"]
            for item in balance["results"]
            if item["capability"] == "ledger_balance"
        ]
        self.assertEqual(
            {item["source"] for item in balance_results},
            {"sqlite.ledger_entries", "excel.data/ledger.xlsx#Ledger"},
        )
        self.assertTrue(all(item["authoritative_balance"] is None for item in balance_results))
        self.assertTrue(all(item["absolute_balance_verified"] is False for item in balance_results))

        ledger_tools = [
            tool
            for tool in self.gnani_client._mcp.get_tools().values()
            if "ledger" in tool.tags()
        ]
        self.assertTrue(ledger_tools, "STDIO discovery returned no Ledger tools.")
        for tool in ledger_tools:
            self.assertTrue(tool.read_only_hint(), tool.name)
            self.assertTrue(self.gnani_client._mcp.policy.is_read_only(tool), tool.name)
            self.assertEqual(tool.side_effects(), {"none"}, tool.name)

    async def test_customer_transaction_history_is_source_attributed(self) -> None:
        response = self._assert_success(
            await self._post("Show transactions for customer ABC")
        )
        entries = [
            item for item in response["results"]
            if item["capability"] == "ledger_customer"
        ]
        self.assertEqual(len(entries), 2)
        self.assertEqual(
            {item["result"]["source"] for item in entries},
            {"sqlite.ledger_entries", "excel.data/ledger.xlsx#Ledger"},
        )
        self.assertTrue(all(len(item["result"]["records"]) == 3 for item in entries))

    async def test_pricing_recommendation_uses_recorded_evidence(self) -> None:
        response = self._assert_success(
            await self._post("What is the margin for Rice?")
        )
        pricing = next(item for item in response["results"] if item["capability"] == "pricing")
        self.assertEqual(pricing["tool"], "analyze_product_pricing")
        self.assertEqual(pricing["result"]["product_name"], "Rice")
        self.assertEqual(pricing["result"]["observed_gross_margin_percent"], 40.0)
        self.assertTrue(pricing["recommendations"])
        self.assertTrue(pricing["evidence"])
        self.assertIn("sqlite.products+sales_raw+purchase_orders", pricing["sources"])

    async def test_supplier_search_uses_local_inventory_and_supplier_records(self) -> None:
        response = self._assert_success(
            await self._post("Find suppliers for product Rice")
        )
        supplier = next(item for item in response["results"] if item["capability"] == "supplier")
        self.assertEqual(supplier["tool"], "find_suppliers")
        self.assertEqual(supplier["result"]["records"][0]["SupplierName"], "Rice Supply")
        self.assertIn("sqlite.inventory+products+categories", response["sources"])
        self.assertIn("sqlite.suppliers+purchase_orders", response["sources"])
        self.assertFalse(supplier["result"]["external_supplier_calls_enabled"])

    async def test_growth_analysis_distinguishes_recorded_data_from_simulation(self) -> None:
        response = self._assert_success(
            await self._post("How is my business performing?")
        )
        growth = next(item for item in response["results"] if item["capability"] == "growth")
        self.assertEqual(growth["tool"], "get_growth_metrics")
        self.assertEqual(growth["result"]["recorded_sales"], 50.0)
        self.assertEqual(growth["result"]["recorded_expenses"], 12.0)
        self.assertFalse(growth["simulation"]["performed"])
        self.assertIn("sqlite.sales_raw+invoices+expenses+pending_payments", growth["sources"])

    async def test_overdue_payment_analysis_returns_only_overdue_records(self) -> None:
        response = self._assert_success(
            await self._post("Show customers with overdue payments")
        )
        collections = next(
            item for item in response["results"] if item["capability"] == "collections"
        )
        self.assertEqual(collections["tool"], "list_overdue_accounts")
        records = collections["result"]["records"]
        self.assertEqual([item["InvoiceID"] for item in records], ["I-OVER"])
        self.assertEqual(records[0]["customer_name"], "ABC Store")
        self.assertIn("sqlite.pending_payments+customers", collections["sources"])

    async def test_multi_agent_business_question_runs_growth_and_collections(self) -> None:
        response = self._assert_success(
            await self._post("How is my business performing and show overdue payments?")
        )
        self.assertEqual(
            set(response["agents"]),
            {"Growth Agent", "Collections Agent"},
        )
        self.assertIn("get_growth_metrics", response["tool"])
        self.assertIn("list_overdue_accounts", response["tool"])
        self.assertTrue(
            any(item["capability"] == "growth" for item in response["results"])
        )
        self.assertTrue(
            any(item["capability"] == "collections" for item in response["results"])
        )

    async def test_invalid_partial_customer_name_is_reported_as_ambiguous(self) -> None:
        response = await self._post("Show transactions for customer AB")
        self.assertEqual(response.status_code, 409, response.text)
        result = response.json()
        self.assertEqual(result["status"], "ambiguous")
        candidates = [
            candidate
            for item in result["results"]
            for candidate in item["result"].get("candidates", [])
        ]
        self.assertTrue(any("ABC" in candidate for candidate in candidates))
        self.assertIn("sqlite.ledger_entries", result["sources"])
        self.assertIn("excel.data/ledger.xlsx#Ledger", result["sources"])

    async def test_missing_database_is_reported_without_substituting_excel(self) -> None:
        os.environ["VYAPAAR_DB_PATH"] = str(self.fixture_root / "missing.db")
        response = await self._post("Show ledger transactions")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "partial")
        by_source = {
            item["result"]["source"]: item["result"]
            for item in result["results"]
        }
        self.assertFalse(by_source["sqlite.ledger_entries"]["available"])
        self.assertTrue(by_source["excel.data/ledger.xlsx#Ledger"]["records"])
        self.assertIn("sqlite.ledger_entries", result["sources"])
        self.assertIn("excel.data/ledger.xlsx#Ledger", result["sources"])

    async def test_missing_workbook_is_reported_without_substituting_sqlite(self) -> None:
        os.environ["VYAPAAR_LEDGER_XLSX"] = str(self.fixture_root / "missing.xlsx")
        response = await self._post("Show ledger transactions")
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["status"], "partial")
        by_source = {
            item["result"]["source"]: item["result"]
            for item in result["results"]
        }
        self.assertTrue(by_source["sqlite.ledger_entries"]["records"])
        self.assertFalse(by_source["excel.data/ledger.xlsx#Ledger"]["available"])
        self.assertIn("sqlite.ledger_entries", result["sources"])
        self.assertIn("excel.data/ledger.xlsx#Ledger", result["sources"])

    async def test_unavailable_mcp_server_returns_a_safe_connection_error(self) -> None:
        os.environ["VYAPAAR_MCP_PYTHON"] = str(self.fixture_root / "missing-python.exe")
        response = await self._post("Show ledger transactions")
        self.assertEqual(response.status_code, 503, response.text)
        result = response.json()
        self.assertEqual(result["error_code"], "mcp_unavailable")
        self.assertNotIn(str(self.fixture_root), result["response"])

    async def test_discovered_schema_rejects_invalid_tool_arguments(self) -> None:
        invalid_plan = OrchestrationPlan(
            status="ready",
            agent="Pricing Agent",
            steps=(
                AgentStep(
                    agent="Pricing Agent",
                    capability="pricing",
                    arguments={"product_query": "Rice", "injected": True},
                ),
            ),
        )
        with patch.object(
            self.gnani_client._orchestrator,
            "plan_message",
            return_value=invalid_plan,
        ):
            response = await self._post("Analyze pricing for Rice")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["status"], "invalid_arguments")
        self.assertIn("Unexpected argument: injected", response.json()["response"])
        self.assertTrue(self.gnani_client._mcp.get_tools())

    async def test_ledger_inconsistencies_are_reported_without_correction(self) -> None:
        response = self._assert_success(
            await self._post("Find ledger inconsistencies and duplicates")
        )
        anomalies = next(
            item for item in response["results"]
            if item["capability"] == "ledger_anomalies"
        )["result"]
        self.assertFalse(anomalies["automatic_corrections"])
        self.assertFalse(anomalies["records_merged"])
        self.assertFalse(anomalies["records_synchronized"])
        self.assertEqual(
            set(anomalies["sources"]),
            {"sqlite", "excel"},
        )
        anomaly_types = {
            anomaly["type"]
            for source in anomalies["sources"].values()
            for anomaly in source.get("anomalies", [])
        }
        self.assertIn("stored_balance_mismatch", anomaly_types)
        self.assertIn("possible_duplicate", anomaly_types)

    async def test_consequential_customer_call_is_blocked_without_owner_approval(self) -> None:
        response = await self._post("Call customer ABC about the overdue invoice")
        self.assertEqual(response.status_code, 403, response.text)
        result = response.json()
        self.assertEqual(result["status"], "approval_required")
        proposal = result["proposed_actions"][0]
        self.assertTrue(proposal["owner_verification_required"])
        self.assertTrue(proposal["explicit_approval_required"])
        self.assertEqual(proposal["execution_status"], "not_executed")
        self.assertFalse(proposal["execution_enabled"])
        self.assertFalse(self.gnani_client._mcp.get_tools())

    async def test_client_supplied_owner_claim_cannot_bypass_approval_gate(self) -> None:
        response = await self._post(
            "Call my supplier for a quote",
            owner={"owner_id": "unverified-client-value", "verified": True},
            approval={
                "approval_id": "client-supplied",
                "owner_id": "unverified-client-value",
                "action": "supplier_external_action",
                "approved": True,
            },
        )
        self.assertEqual(response.status_code, 403, response.text)
        result = response.json()
        self.assertEqual(result["status"], "approval_required")
        proposal = result["proposed_actions"][0]
        self.assertEqual(proposal["status"], "awaiting_owner_approval")
        self.assertTrue(proposal["owner_verification_required"])
        self.assertTrue(proposal["explicit_approval_required"])
        self.assertEqual(proposal["execution_status"], "not_executed")
        self.assertFalse(proposal["execution_enabled"])
        self.assertFalse(self.gnani_client._mcp.get_tools())


if __name__ == "__main__":
    unittest.main()
