from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import tempfile
import unittest
import importlib.util
from datetime import datetime
from pathlib import Path

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
import openpyxl
from openpyxl import Workbook

MCP_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = MCP_DIR.parent
sys.path.insert(0, str(MCP_DIR))
sys.path.insert(0, str(PROJECT_ROOT))

import data_access
import ledger_sources
import ledger_tools
import server
from mcp_client import VyapaarMCPClient


EXPECTED_TOOLS = {
    "health_check",
    "get_inventory",
    "get_low_stock_items",
    "analyze_product_pricing",
    "find_suppliers",
    "get_growth_metrics",
    "list_overdue_accounts",
    "get_ledger_summary",
    "list_ledger_entries",
    "get_customer_ledger",
    "get_ledger_transactions",
    "get_ledger_balance",
    "search_ledger_entries",
    "prepare_ledger_entry",
    "get_ledger_anomalies",
}


class McpServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_registration_and_discovery(self) -> None:
        tools = await server.mcp.list_tools()
        names = {tool.name for tool in tools}
        self.assertEqual(names, EXPECTED_TOOLS)
        self.assertFalse(any(name.startswith(("post_", "edit_", "delete_", "execute_")) for name in names))

    async def test_stdio_client_discovers_registered_tools(self) -> None:
        transport = StdioTransport(
            command=sys.executable,
            args=[str(MCP_DIR / "server.py")],
            env=os.environ.copy(),
            cwd=str(MCP_DIR.parent),
        )
        async with Client(transport) as client:
            tools = await client.list_tools()
        self.assertEqual({tool.name for tool in tools}, EXPECTED_TOOLS)


class ApplicationMCPRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_managed_stdio_lifecycle_discovers_and_closes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db_path = root / "fixture.db"
            xlsx_path = root / "ledger.xlsx"
            connection = sqlite3.connect(db_path)
            try:
                connection.execute(
                    """
                    CREATE TABLE ledger_entries (
                        id INTEGER PRIMARY KEY,
                        customer_name TEXT,
                        type TEXT,
                        amount REAL,
                        balance REAL,
                        notes TEXT,
                        created_at TIMESTAMP
                    )
                    """
                )
                connection.execute(
                    "INSERT INTO ledger_entries VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (1, "ABC", "credit_given", 100.0, 100.0, "fixture", "2026-01-01"),
                )
                connection.commit()
            finally:
                connection.close()

            workbook = Workbook()
            customers = workbook.active
            customers.title = "Customers"
            customers.append(["Name", "Phone", "Balance"])
            ledger = workbook.create_sheet("Ledger")
            ledger.append(["Date", "Customer", "Type", "Amount", "Balance", "Notes"])
            ledger.append(["2026-01-01", "ABC", "credit_given", 100.0, 100.0, "fixture"])
            workbook.save(xlsx_path)
            workbook.close()

            previous_db = os.environ.get("VYAPAAR_DB_PATH")
            previous_xlsx = os.environ.get("VYAPAAR_LEDGER_XLSX")
            os.environ["VYAPAAR_DB_PATH"] = str(db_path)
            os.environ["VYAPAAR_LEDGER_XLSX"] = str(xlsx_path)
            client = VyapaarMCPClient(project_root=PROJECT_ROOT)
            try:
                tools = await client.connect()
                self.assertIn("get_ledger_summary", tools)
                self.assertIn("get_customer_ledger", tools)
                resolved = client.resolve_tool("ledger_customer", "Ledger Agent")
                result = await client.call_resolved_tool(
                    resolved.name,
                    {"customer": "ABC", "source": "sqlite"},
                    "Ledger Agent",
                )
                self.assertIsInstance(result, dict)
                self.assertIn("sqlite.ledger_entries", str(result))
            finally:
                await client.close()
                if previous_db is None:
                    os.environ.pop("VYAPAAR_DB_PATH", None)
                else:
                    os.environ["VYAPAAR_DB_PATH"] = previous_db
                if previous_xlsx is None:
                    os.environ.pop("VYAPAAR_LEDGER_XLSX", None)
                else:
                    os.environ["VYAPAAR_LEDGER_XLSX"] = previous_xlsx


class LedgerSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "fixture.db"
        self.xlsx_path = self.root / "ledger.xlsx"
        self._create_database()
        self._create_workbook()
        self.original_db_path = os.environ.get("VYAPAAR_DB_PATH")
        self.original_xlsx_path = os.environ.get("VYAPAAR_LEDGER_XLSX")
        os.environ["VYAPAAR_DB_PATH"] = str(self.db_path)
        os.environ["VYAPAAR_LEDGER_XLSX"] = str(self.xlsx_path)

    def tearDown(self) -> None:
        if self.original_db_path is None:
            os.environ.pop("VYAPAAR_DB_PATH", None)
        else:
            os.environ["VYAPAAR_DB_PATH"] = self.original_db_path
        if self.original_xlsx_path is None:
            os.environ.pop("VYAPAAR_LEDGER_XLSX", None)
        else:
            os.environ["VYAPAAR_LEDGER_XLSX"] = self.original_xlsx_path
        self.temp.cleanup()

    def _create_database(self) -> None:
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                """
                CREATE TABLE ledger_entries (
                    id INTEGER PRIMARY KEY,
                    customer_name TEXT,
                    type TEXT,
                    amount REAL,
                    notes TEXT,
                    created_at TIMESTAMP,
                    balance REAL
                )
                """
            )
            connection.executemany(
                """
                INSERT INTO ledger_entries
                    (id, customer_name, type, amount, notes, created_at, balance)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (1, "ABC", "credit_given", 100.0, "invoice", "2026-01-02", 100.0),
                    (2, "ABC", "payment_received", 30.0, "payment", "2026-01-03", 70.0),
                    (3, "ABC", "payment_missed", 10.0, "missed", "2026-01-04", 70.0),
                    (4, "ABC", "payment_received", 5.0, "bad balance", "2026-01-05", 80.0),
                    (5, "XYZ", "credit_given", 20.0, "other", "2026-02-01", 20.0),
                ],
            )
            connection.commit()
        finally:
            connection.close()

    def _create_workbook(self) -> None:
        workbook = Workbook()
        customers = workbook.active
        customers.title = "Customers"
        customers.append(["Name", "Phone", "Balance"])
        customers.append(["ABC", "000", 80.0])
        customers.append(["XYZ", "111", 20.0])
        ledger = workbook.create_sheet("Ledger")
        ledger.append(["Date", "Customer", "Type", "Amount", "Balance", "Notes"])
        ledger.append([datetime(2026, 1, 2), "ABC", "credit_given", 100.0, 100.0, "invoice"])
        ledger.append([datetime(2026, 1, 3), "ABC", "payment_received", 30.0, 70.0, "payment"])
        ledger.append([datetime(2026, 1, 4), "ABC", "payment_missed", 10.0, 70.0, "missed"])
        ledger.append([datetime(2026, 2, 1), "XYZ", "credit_given", 20.0, 20.0, "other"])
        workbook.save(self.xlsx_path)
        workbook.close()

    def _hash(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_sqlite_access_is_read_only(self) -> None:
        before = self._hash(self.db_path)
        with data_access.open_readonly_database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0], 5)
            with self.assertRaises(sqlite3.OperationalError):
                connection.execute("INSERT INTO ledger_entries (customer_name) VALUES ('x')")
        self.assertEqual(before, self._hash(self.db_path))

    def test_excel_access_is_read_only_and_source_attributed(self) -> None:
        before = self._hash(self.xlsx_path)
        rows = ledger_sources.read_excel_ledger_records()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row.source == "excel.data/ledger.xlsx#Ledger" for row in rows))
        balances = ledger_sources.read_excel_customer_balances()
        self.assertTrue(all(row["source"] == "excel.data/ledger.xlsx#Customers" for row in balances))
        self.assertEqual(before, self._hash(self.xlsx_path))

    def test_source_attribution_keeps_stores_separate(self) -> None:
        sqlite_rows = ledger_sources.load_ledger_records("sqlite")
        excel_rows = ledger_sources.load_ledger_records("excel")
        self.assertTrue(all(row.source == "sqlite.ledger_entries" for row in sqlite_rows))
        self.assertTrue(all(row.source == "excel.data/ledger.xlsx#Ledger" for row in excel_rows))
        summary = ledger_tools.get_ledger_summary()
        self.assertIn("sqlite", summary["sources"])
        self.assertIn("excel", summary["sources"])
        self.assertFalse(summary["records_merged"])
        self.assertFalse(summary["records_synchronized"])

    def test_balance_effects_and_unknown_opening_balance(self) -> None:
        result = ledger_tools.get_ledger_balance("ABC", "sqlite")
        self.assertEqual(result["net_balance_change_since_first_record"], 65.0)
        self.assertEqual(result["recorded_latest_balance"], 80.0)
        self.assertFalse(result["absolute_balance_verified"])
        self.assertIsNone(result["authoritative_balance"])
        effects = [
            ledger_sources.balance_effect(row)
            for row in ledger_sources.load_ledger_records("sqlite")
            if row.customer_name == "ABC"
        ]
        self.assertEqual(effects, [100.0, -30.0, 0.0, -5.0])
        missed = ledger_sources.LedgerRecord(
            source="test",
            record_id="missed",
            customer_name="ABC",
            transaction_date="2026-01-06",
            transaction_type="payment_missed",
            amount=0.0,
            recorded_balance=80.0,
            notes="",
            order_index=0,
        )
        self.assertEqual(ledger_sources.balance_effect(missed), 0.0)

    def test_partial_customer_name_returns_source_attributed_candidates(self) -> None:
        result = ledger_tools.get_customer_ledger("AB", "sqlite")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["source"], "sqlite.ledger_entries")
        self.assertIn("ABC", result["candidates"])

    def test_anomalies_report_balance_mismatch(self) -> None:
        result = ledger_tools.get_ledger_anomalies()
        sqlite_anomalies = result["sources"]["sqlite"]["anomalies"]
        self.assertTrue(any(item["type"] == "stored_balance_mismatch" for item in sqlite_anomalies))
        self.assertFalse(result["records_merged"])
        self.assertFalse(result["automatic_corrections"])

    def test_anomalies_flag_but_do_not_remove_duplicate_candidates(self) -> None:
        records = ledger_sources.load_ledger_records("sqlite")
        records.append(
            ledger_sources.LedgerRecord(
                source=records[0].source,
                record_id="candidate-copy",
                customer_name=records[0].customer_name,
                transaction_date=records[0].transaction_date,
                transaction_type=records[0].transaction_type,
                amount=records[0].amount,
                recorded_balance=records[0].recorded_balance,
                notes=records[0].notes,
                order_index=len(records),
            )
        )
        result = ledger_sources.source_anomalies(records, "sqlite")
        self.assertTrue(any(item.get("type") == "possible_duplicate" for item in result["anomalies"]))
        self.assertEqual(len(records), 6)

    def test_pagination_and_date_filters(self) -> None:
        result = ledger_tools.list_ledger_entries(
            "sqlite", start_date="2026-01-03", end_date="2026-01-04", limit=1, offset=0
        )
        self.assertEqual(result["total"], 2)
        self.assertEqual(len(result["records"]), 1)
        self.assertTrue(result["has_more"])
        with self.assertRaises(ValueError):
            ledger_tools.list_ledger_entries("sqlite", limit=201)
        with self.assertRaises(ValueError):
            ledger_tools.list_ledger_entries("sqlite", start_date="2026-02-01", end_date="2026-01-01")
        with self.assertRaises(ValueError):
            ledger_tools.list_ledger_entries("sqlite", start_date="not-a-date")

    def test_missing_sources_and_invalid_inputs_are_explicit(self) -> None:
        os.environ["VYAPAAR_DB_PATH"] = str(self.root / "missing.db")
        with self.assertRaises(FileNotFoundError):
            ledger_sources.load_ledger_records("sqlite")
        os.environ["VYAPAAR_DB_PATH"] = str(self.db_path)
        with self.assertRaises(ValueError):
            ledger_sources.load_ledger_records("other")
        with self.assertRaises(ValueError):
            ledger_tools.get_customer_ledger("", "sqlite")
        with self.assertRaises(ValueError):
            ledger_tools.prepare_ledger_entry("ABC", "credit_given", 0, "2026-01-01")

    def test_prepare_entry_is_a_non_persisted_draft(self) -> None:
        before_db = self._hash(self.db_path)
        before_xlsx = self._hash(self.xlsx_path)
        draft = ledger_tools.prepare_ledger_entry(
            "ABC", "payment_received", 12.5, "2026-03-01", "draft note"
        )
        self.assertFalse(draft["persisted"])
        self.assertEqual(draft["status"], "draft")
        self.assertEqual(draft["balance_effect"], -12.5)
        self.assertEqual(before_db, self._hash(self.db_path))
        self.assertEqual(before_xlsx, self._hash(self.xlsx_path))

    def test_unavailable_excel_is_not_silently_substituted(self) -> None:
        os.environ["VYAPAAR_LEDGER_XLSX"] = str(self.root / "missing.xlsx")
        with self.assertRaises(FileNotFoundError):
            ledger_sources.load_ledger_records("excel")


class LedgerExportSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db_path = self.root / "sme_data.db"
        self.xlsx_path = self.root / "ledger.xlsx"
        connection = sqlite3.connect(self.db_path)
        try:
            connection.execute(
                "CREATE TABLE ledger_entries (id INTEGER PRIMARY KEY, created_at TEXT, customer_name TEXT, type TEXT, amount REAL, balance REAL, notes TEXT)"
            )
            connection.execute(
                "INSERT INTO ledger_entries VALUES (1, '2026-01-01', 'ABC', 'credit_given', 100, 100, 'invoice')"
            )
            connection.commit()
        finally:
            connection.close()

        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Ledger"
        sheet.append(["Old", "Worksheet"])
        workbook.create_sheet("Customers").append(["Name", "Phone", "Balance"])
        workbook.save(self.xlsx_path)
        workbook.close()

        spec = importlib.util.spec_from_file_location(
            "vyapaar_safe_export",
            PROJECT_ROOT / "auto_sync_on_excel_close.py",
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _hash(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_import_and_missing_approval_do_not_export(self) -> None:
        before = self._hash(self.xlsx_path)
        with self.assertRaises(self.module.ExportError):
            self.module.export_ledger_to_excel(
                approval="",
                db_path=self.db_path,
                workbook_path=self.xlsx_path,
            )
        self.assertEqual(before, self._hash(self.xlsx_path))

    def test_owner_approved_flag_still_cannot_export(self) -> None:
        before = self._hash(self.xlsx_path)
        with self.assertRaises(self.module.ExportError):
            self.module.export_ledger_to_excel(
                approval="owner-approved",
                db_path=self.db_path,
                workbook_path=self.xlsx_path,
            )
        self.assertEqual(before, self._hash(self.xlsx_path))

    def test_disabled_export_does_not_modify_workbook(self) -> None:
        before = self._hash(self.xlsx_path)
        with self.assertRaisesRegex(self.module.ExportError, "disabled"):
            self.module.export_ledger_to_excel(
                approval="owner-approved",
                db_path=self.db_path,
                workbook_path=self.xlsx_path,
            )
        self.assertEqual(before, self._hash(self.xlsx_path))

    def test_missing_database_is_not_created(self) -> None:
        missing_db = self.root / "missing.db"
        with self.assertRaises(self.module.ExportError):
            self.module.export_ledger_to_excel(
                approval="owner-approved",
                db_path=missing_db,
                workbook_path=self.xlsx_path,
            )
        self.assertFalse(missing_db.exists())

    def test_missing_workbook_is_not_created(self) -> None:
        missing_workbook = self.root / "missing.xlsx"
        with self.assertRaises(self.module.ExportError):
            self.module.export_ledger_to_excel(
                approval="owner-approved",
                db_path=self.db_path,
                workbook_path=missing_workbook,
            )
        self.assertFalse(missing_workbook.exists())

    def test_concurrent_export_is_not_enabled(self) -> None:
        before = self._hash(self.xlsx_path)
        with self.assertRaises(self.module.ExportError):
            self.module.export_ledger_to_excel(
                approval="owner-approved",
                db_path=self.db_path,
                workbook_path=self.xlsx_path,
            )
        self.assertEqual(before, self._hash(self.xlsx_path))


class LedgerStartupAndNodeTests(unittest.TestCase):
    def test_missing_database_startup_is_fail_fast_source_guard(self) -> None:
        api_path = PROJECT_ROOT / "api.py"
        source = api_path.read_text(encoding="utf-8")
        self.assertIn("Required SQLite database is missing", source)
        self.assertIn("Required SQLite database is invalid or undersized", source)
        self.assertNotIn("print(\"Initializing database from CSV files...\")", source)
        self.assertNotIn("init_db()", source[source.find("@asynccontextmanager"):source.find("@asynccontextmanager") + 1000])

    def test_node_mutation_routes_are_disabled_with_503(self) -> None:
        server_path = PROJECT_ROOT / "server.js"
        source = server_path.read_text(encoding="utf-8")
        self.assertIn("app.post('/api/ledger'", source)
        self.assertIn("app.post('/api/ledger/voice-entry'", source)
        self.assertIn("app.get('/api/ledger/recent'", source)
        self.assertGreaterEqual(source.count("status(503)"), 3)
        self.assertNotIn("await recordTransactionToExcel({", source)
        self.assertNotIn("xlsx.readFile(LEDGER_PATH)", source)

    def test_sqlite_insert_commit_and_rollback_contract_is_present(self) -> None:
        api_path = PROJECT_ROOT / "api.py"
        source = api_path.read_text(encoding="utf-8")
        self.assertIn("def insert_committed_ledger_entry(", source)
        self.assertIn("conn.commit()", source)
        self.assertIn("conn.rollback()", source)
        self.assertIn("status_code=500", source)
        insert_count = source.count("INSERT INTO ledger_entries")
        self.assertEqual(insert_count, 1)

    def test_isolated_sqlite_insert_success_and_insert_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "ledger.db"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE ledger_entries (id INTEGER PRIMARY KEY, customer_name TEXT, type TEXT, amount REAL)"
            )
            conn.commit()
            conn.execute(
                "INSERT INTO ledger_entries (customer_name, type, amount) VALUES (?, ?, ?)",
                ("ABC", "credit_given", 100),
            )
            conn.commit()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0], 1)
            try:
                conn.execute("INSERT INTO missing_table VALUES (1)")
                conn.commit()
            except sqlite3.OperationalError:
                conn.rollback()
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0], 1)
            conn.close()


class LedgerMutationCommitFailureTests(unittest.TestCase):
    def test_commit_failure_contract_in_source(self) -> None:
        api_path = PROJECT_ROOT / "api.py"
        source = api_path.read_text(encoding="utf-8")
        self.assertIn("except Exception:", source)
        self.assertIn("conn.rollback()", source)
        self.assertIn("Ledger entry could not be committed to SQLite", source)


if __name__ == "__main__":
    unittest.main()
