from __future__ import annotations

import hashlib
import importlib
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from gnani_client import (  # noqa: E402
    CustomerAmbiguityError,
    MCP_TOOL_ALLOWLIST,
    GnaniMCPClient,
    GnaniMCPError,
    ToolArgumentError,
    route_message,
    validate_tool_arguments,
)
from gnani_orchestrator import (
    ApprovalDecision,
    ConsequentialActionPolicy,
    GnaniOrchestrationService,
    OwnerIdentity,
)
from mcp_client import (
    MCPConnectionError,
    DiscoveredTool,
    MCPToolPolicy,
    MCPToolArgumentError,
    MCPToolNotFoundError,
    VyapaarMCPClient,
)


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_dynamic_discovery_resolves_capabilities_not_fixed_names(self) -> None:
        client = VyapaarMCPClient()
        try:
            await client.connect()
            pricing = client.resolve_tool("pricing", "Pricing Agent")
            supplier = client.resolve_tool("supplier", "Supplier Agent")
            ledger = client.resolve_tool("ledger_summary", "Ledger Agent")
            self.assertEqual(pricing.name, "analyze_product_pricing")
            self.assertEqual(supplier.name, "find_suppliers")
            self.assertEqual(ledger.name, "get_ledger_summary")
        finally:
            await client.close()

    async def test_unresolved_or_mutation_tools_are_not_executable(self) -> None:
        client = VyapaarMCPClient()
        try:
            await client.connect()
            with self.assertRaises(MCPToolNotFoundError):
                await client.call_resolved_tool(
                    "totally_unapproved_tool",
                    {},
                    "Gnani Orchestrator",
                )
            pricing = client.resolve_tool("pricing", "Pricing Agent")
            with self.assertRaises(MCPToolArgumentError):
                await client.call_resolved_tool(
                    pricing.name,
                    {"unexpected": True},
                    "Pricing Agent",
                )
        finally:
            await client.close()

    def test_read_only_policy_fails_closed_without_safe_metadata(self) -> None:
        policy = MCPToolPolicy()
        unspecified = DiscoveredTool(
            name="get_ledger_balance",
            description="Read ledger balance.",
            title="Ledger balance",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            annotations={},
            meta={"vyapaar": {"capabilities": ["ledger_balance"], "side_effect": "none"}},
        )
        declared_read_only = DiscoveredTool(
            name="get_ledger_balance",
            description="Read ledger balance.",
            title="Ledger balance",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            annotations={"readOnlyHint": True},
            meta={"vyapaar": {"capabilities": ["ledger_balance"], "side_effect": "none"}},
        )
        mutation_metadata = DiscoveredTool(
            name="update_ledger",
            description="Read ledger balance.",
            title="Update ledger",
            input_schema={"type": "object"},
            output_schema={"type": "object"},
            annotations={"readOnlyHint": True},
            meta={"vyapaar": {"capabilities": ["ledger_balance"], "side_effect": "write"}},
        )

        self.assertFalse(policy.is_read_only(unspecified))
        self.assertTrue(policy.is_read_only(declared_read_only))
        self.assertFalse(policy.is_read_only(mutation_metadata))

    async def test_discovery_rejects_disconnection_without_secret_exposure(self) -> None:
        client = VyapaarMCPClient()
        client.set_python_executable(ROOT / "missing-mcp-python.exe")
        with self.assertRaisesRegex(
            MCPConnectionError,
            "interpreter",
        ):
            await client.connect()

    def test_ledger_mutation_and_external_actions_require_restriction(self) -> None:
        service = GnaniOrchestrationService(
            resolver=self._unused_resolver,
            caller=self._unused_caller,
            formatter=lambda tool_name, result: str(result),
        )
        ledger = service.plan_message("Record a payment of 5000 for customer ABC")
        external = service.plan_message("Call my supplier for a quote")
        self.assertEqual(ledger.status, "blocked")
        self.assertIn("No transaction was created", ledger.response)
        self.assertEqual(external.status, "approval_required")
        self.assertEqual(external.action, "supplier_external_action")

    async def test_verified_owner_approval_never_executes_without_adapter(self) -> None:
        caller = AsyncMock(return_value={})
        service = GnaniOrchestrationService(
            resolver=self._unused_resolver,
            caller=caller,
            formatter=lambda tool_name, result: str(result),
        )
        owner = OwnerIdentity(owner_id="owner-1", verified=True)
        approval = ApprovalDecision(
            approval_id="approval-1",
            owner_id="owner-1",
            action="supplier_external_action",
            approved=True,
            expires_at=datetime(2026, 12, 1, 23, 59, 59),
        )
        result = await service.execute(
            "Call my supplier for a quote",
            owner=owner,
            approval=approval,
            today=date(2026, 12, 1),
        )
        self.assertEqual(result["status"], "blocked")
        self.assertIn("consequential action execution is not enabled", result["response"])
        self.assertEqual(result["proposed_actions"][0]["execution_status"], "not_executed")
        caller.assert_not_awaited()

    def test_consequential_action_requires_verified_owner_and_exact_approval(self) -> None:
        policy = ConsequentialActionPolicy()
        now = datetime(2026, 12, 1, 12, 0, 0)
        owner = OwnerIdentity(owner_id="owner-1", verified=True)

        allowed, reason = policy.evaluate(
            "supplier_call",
            owner,
            ApprovalDecision(
                approval_id="approval-1",
                owner_id="owner-1",
                action="supplier_call",
                approved=True,
                expires_at=now,
            ),
            now,
        )
        self.assertFalse(allowed)
        self.assertIn("expired", reason.casefold())

        allowed, reason = policy.evaluate(
            "supplier_call",
            OwnerIdentity(owner_id="owner-1", verified=False),
            ApprovalDecision(
                approval_id="approval-2",
                owner_id="owner-1",
                action="supplier_call",
                approved=True,
                expires_at=datetime(2026, 12, 1, 13, 0, 0),
            ),
            now,
        )
        self.assertFalse(allowed)
        self.assertIn("verified owner", reason.casefold())

        allowed, reason = policy.evaluate(
            "supplier_call",
            owner,
            ApprovalDecision(
                approval_id="approval-3",
                owner_id="owner-2",
                action="supplier_call",
                approved=True,
                expires_at=datetime(2026, 12, 1, 13, 0, 0),
            ),
            now,
        )
        self.assertFalse(allowed)
        self.assertIn("not owned", reason.casefold())

    async def _unused_resolver(self, capability: str, agent: str) -> str:
        return capability

    async def _unused_caller(self, tool_name: str, arguments: dict[str, object]) -> dict[str, object]:
        return {}

    async def test_stdio_connection_discovers_registered_tools(self) -> None:
        client = GnaniMCPClient()
        try:
            await client._connect()
            self.assertIsNotNone(client._tools)
            self.assertEqual(set(client._tools or {}), MCP_TOOL_ALLOWLIST)
        finally:
            await client.close()

    async def test_stdio_tool_execution_uses_temporary_business_sources(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            fixture_dir = Path(temp_dir)
            database = fixture_dir / "fixture.db"
            workbook_path = fixture_dir / "ledger.xlsx"
            connection = sqlite3.connect(database)
            try:
                connection.executescript(
                    """
                    CREATE TABLE categories (CategoryID TEXT, CategoryName TEXT);
                    CREATE TABLE products (
                        ProductID TEXT, ProductName TEXT, CategoryID TEXT,
                        SupplierID TEXT, DefaultSellingPrice REAL, StandardMarkup REAL
                    );
                    CREATE TABLE inventory (
                        ProductID TEXT, QuantityInStock REAL, ReorderPoint REAL
                    );
                    CREATE TABLE ledger_entries (
                        id INTEGER PRIMARY KEY, customer_name TEXT, type TEXT, amount REAL,
                        balance REAL, notes TEXT, created_at TEXT
                    );
                    INSERT INTO categories VALUES ('C1', 'Grocery');
                    INSERT INTO products VALUES ('P1', 'Flour', 'C1', 'S1', 10, 1.2);
                    INSERT INTO inventory VALUES ('P1', 2, 5);
                    INSERT INTO ledger_entries
                        (id, customer_name, type, amount, balance, notes, created_at)
                    VALUES (1, 'ABC', 'credit_given', 25, 25, 'invoice', '2026-03-01');
                    """
                )
                connection.commit()
            finally:
                connection.close()

            book = Workbook()
            customers = book.active
            customers.title = "Customers"
            customers.append(["Name", "Phone", "Balance"])
            customers.append(["ABC", "000", 25])
            ledger = book.create_sheet("Ledger")
            ledger.append(["Date", "Customer", "Type", "Amount", "Balance", "Notes"])
            ledger.append(["2026-03-01", "ABC", "credit_given", 25, 25, "invoice"])
            book.save(workbook_path)
            book.close()
            original_hashes = (
                hashlib.sha256(database.read_bytes()).hexdigest(),
                hashlib.sha256(workbook_path.read_bytes()).hexdigest(),
            )

            client = GnaniMCPClient()
            try:
                with patch.dict(
                    os.environ,
                    {
                        "VYAPAAR_DB_PATH": str(database),
                        "VYAPAAR_LEDGER_XLSX": str(workbook_path),
                    },
                ):
                    stock = await client.handle_message("Which products have low stock?")
                    ledger_result = await client.handle_message(
                        "Show transactions for customer ABC"
                    )
                    ambiguous = await client.handle_message("Show transactions for customer AB")
            finally:
                await client.close()

            missing_client = GnaniMCPClient()
            try:
                with patch.dict(
                    os.environ,
                    {
                        "VYAPAAR_DB_PATH": str(database),
                        "VYAPAAR_LEDGER_XLSX": str(fixture_dir / "missing.xlsx"),
                    },
                ):
                    partial = await missing_client.handle_message("Show my ledger transactions")
            finally:
                await missing_client.close()

            self.assertEqual(stock["status"], "success")
            self.assertIn("Flour", stock["response"])
            self.assertEqual(ledger_result["status"], "success")
            self.assertEqual(
                ledger_result["sources"],
                ["sqlite.ledger_entries", "excel.data/ledger.xlsx#Ledger"],
            )
            self.assertEqual(ambiguous["status"], "ambiguous")
            self.assertIn("ABC", ambiguous["response"])
            self.assertIn("sqlite.ledger_entries", ambiguous["sources"])
            self.assertEqual(partial["status"], "partial")
            self.assertIn("excel.data/ledger.xlsx#Ledger", partial["sources"])
            self.assertIn("unavailable", partial["response"])
            self.assertEqual(
                original_hashes,
                (
                    hashlib.sha256(database.read_bytes()).hexdigest(),
                    hashlib.sha256(workbook_path.read_bytes()).hexdigest(),
                ),
            )

    def test_domain_questions_select_actual_mcp_tools(self) -> None:
        tests = (
            ("Which products have low stock?", "get_low_stock_items"),
            ("How is the margin for Samsung Galaxy?", "analyze_product_pricing"),
            ("Find suppliers for my products", "find_suppliers"),
            ("How is my business performing?", "get_growth_metrics"),
            ("Show customers with overdue payments", "list_overdue_accounts"),
            ("Show me the transactions for customer ABC this month", "get_customer_ledger"),
            ("What did customer ABC pay this month?", "get_customer_ledger"),
            ("What does customer ABC owe?", "get_ledger_balance"),
        )
        for message, expected in tests:
            with self.subTest(message=message):
                plan = route_message(message, today=date(2026, 3, 10))
                self.assertEqual(plan.status, "ready")
                self.assertIn(expected, [call.name for call in plan.calls])

    async def test_stock_question_calls_discovered_tool(self) -> None:
        client = GnaniMCPClient()
        call = AsyncMock(return_value={
            "source": "sqlite.inventory+products+categories",
            "total": 1,
            "records": [{"ProductName": "Flour", "QuantityInStock": 2, "ReorderPoint": 5}],
        })
        client._call_tool = call
        response = await client.handle_message("Which products have low stock?")
        self.assertEqual(response["status"], "success")
        self.assertEqual(response["tool"], "get_low_stock_items")
        call.assert_awaited_once_with("get_low_stock_items", {"limit": 100, "offset": 0})

    async def test_pricing_question_routes_product_to_pricing_tool(self) -> None:
        client = GnaniMCPClient()
        call = AsyncMock(return_value={
            "source": "sqlite.products+sales_raw+purchase_orders",
            "status": "available",
            "product_name": "Samsung Galaxy",
            "current_selling_price": 100.0,
            "observed_average_purchase_cost": 75.0,
            "observed_gross_margin_percent": 25.0,
        })
        client._call_tool = call
        response = await client.handle_message("How is the margin for Samsung Galaxy?")
        self.assertEqual(response["tool"], "analyze_product_pricing")
        call.assert_awaited_once_with("analyze_product_pricing", {"product_query": "Samsung Galaxy"})
        assessment = response["results"][0]
        self.assertEqual(assessment["agent"], "Pricing Agent")
        self.assertIn("sqlite.products+sales_raw+purchase_orders", assessment["sources"])
        self.assertTrue(assessment["evidence"])
        self.assertTrue(assessment["recommendations"])
        self.assertIn("Competitor prices", " ".join(assessment["missing_data"]))

    async def test_supplier_question_resolves_category_before_search(self) -> None:
        client = GnaniMCPClient()

        async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            if name == "get_inventory":
                return {
                    "source": "sqlite.inventory+products+categories",
                    "total": 1,
                    "records": [{"ProductName": "Samsung Galaxy", "CategoryName": "Phones"}],
                }
            return {
                "source": "sqlite.suppliers+purchase_orders",
                "total": 0,
                "records": [],
            }

        client._call_tool = AsyncMock(side_effect=call_tool)
        response = await client.handle_message("Find suppliers for product Samsung Galaxy")
        calls = client._call_tool.await_args_list
        self.assertEqual(response["status"], "success")
        self.assertEqual(response["tool"], ["get_inventory", "find_suppliers"])
        self.assertEqual(calls[0].args, ("get_inventory", {"limit": 200, "offset": 0}))
        self.assertEqual(
            calls[1].args,
            ("find_suppliers", {"query": "", "category": "Phones", "limit": 20, "offset": 0}),
        )
        self.assertEqual(response["results"][0]["agent"], "Gnani Orchestrator")
        self.assertEqual(response["results"][1]["agent"], "Supplier Agent")
        self.assertIn("Current quotations", " ".join(response["results"][1]["missing_data"]))

    def test_supplier_quote_query_is_not_mistaken_for_a_product(self) -> None:
        service = GnaniOrchestrationService(
            resolver=self._unused_resolver,
            caller=self._unused_caller,
            formatter=lambda tool_name, result: f"{tool_name}: {result}",
        )

        plan = service.plan_message("Find supplier Acme for a current quote")

        self.assertEqual(plan.status, "ready")
        self.assertEqual(len(plan.steps), 1)
        self.assertEqual(plan.steps[0].capability, "supplier")
        self.assertEqual(plan.steps[0].arguments["query"], "Acme")

    async def test_supplier_purchase_plan_uses_reorder_point_without_ordering(self) -> None:
        client = GnaniMCPClient()

        async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            if name == "get_inventory":
                self.assertEqual(arguments, {"limit": 200, "offset": 0})
                return {
                    "source": "sqlite.inventory+products+categories",
                    "total": 1,
                    "records": [
                        {
                            "ProductName": "Samsung Galaxy",
                            "CategoryName": "Phones",
                            "QuantityInStock": 2,
                            "ReorderPoint": 5,
                        }
                    ],
                }
            return {
                "source": "sqlite.suppliers+purchase_orders",
                "total": 1,
                "records": [
                    {
                        "SupplierID": "S1",
                        "SupplierName": "Phone Supply",
                        "ReliabilityScore": 0.9,
                    }
                ],
            }

        client._call_tool = AsyncMock(side_effect=call_tool)
        try:
            response = await client.handle_message("Plan a purchase of Samsung Galaxy")
        finally:
            await client.close()

        self.assertEqual(response["status"], "success")
        supplier_result = response["results"][-1]
        self.assertEqual(supplier_result["agent"], "Supplier Agent")
        self.assertEqual(supplier_result["purchase_plan"]["status"], "minimum_reorder_quantity")
        self.assertEqual(supplier_result["purchase_plan"]["minimum_reorder_quantity"], 3.0)
        self.assertEqual(
            supplier_result["purchase_plan"]["execution_status"],
            "not_executed",
        )
        self.assertIn(
            "sqlite.inventory+products+categories",
            supplier_result["sources"],
        )
        self.assertTrue(
            any(
                "Unit of measure" in item
                for item in supplier_result["missing_data"]
            )
        )
        client._call_tool.assert_awaited()
        self.assertEqual(client._call_tool.await_count, 2)

    def test_purchase_plan_requires_a_product_and_discloses_missing_stock(self) -> None:
        service = GnaniOrchestrationService(
            resolver=self._unused_resolver,
            caller=self._unused_caller,
            formatter=lambda tool_name, result: f"{tool_name}: {result}",
        )

        plan = service.plan_message("Plan a purchase")
        purchase_plan, _, recommendations, missing_data = service._assess_purchase_plan(
            {"ProductName": "Flour"},
            ["sqlite.inventory+products+categories"],
        )

        self.assertEqual(plan.status, "clarification")
        self.assertIsNone(purchase_plan["minimum_reorder_quantity"])
        self.assertEqual(purchase_plan["status"], "insufficient_data")
        self.assertEqual(recommendations, [])
        self.assertTrue(any("on-hand inventory" in item for item in missing_data))
        self.assertTrue(any("reorder point" in item for item in missing_data))

    async def test_pricing_and_supplier_agents_cooperate_for_product_comparison(self) -> None:
        client = GnaniMCPClient()

        async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            if name == "analyze_product_pricing":
                return {
                    "source": "sqlite.products+sales_raw+purchase_orders",
                    "status": "available",
                    "product_name": "Samsung Galaxy",
                    "current_selling_price": 100.0,
                    "observed_average_purchase_cost": 75.0,
                    "observed_gross_margin_percent": 25.0,
                    "sale_row_count": 4,
                    "units_sold": 8,
                    "recorded_sales_amount": 800.0,
                }
            if name == "get_inventory":
                return {
                    "source": "sqlite.inventory+products+categories",
                    "total": 1,
                    "records": [
                        {"ProductName": "Samsung Galaxy", "CategoryName": "Phones"}
                    ],
                }
            return {
                "source": "sqlite.suppliers+purchase_orders",
                "total": 1,
                "records": [
                    {
                        "SupplierID": "S1",
                        "SupplierName": "Phone Supply",
                        "PrimaryCategory": "Phones",
                        "ReliabilityScore": 0.9,
                        "purchase_order_count": 3,
                        "recorded_purchase_total": 240.0,
                    }
                ],
            }

        client._call_tool = AsyncMock(side_effect=call_tool)
        try:
            response = await client.handle_message(
                "Compare pricing and suppliers for product Samsung Galaxy"
            )
        finally:
            await client.close()

        self.assertEqual(response["status"], "success")
        self.assertEqual(
            [item["agent"] for item in response["results"]],
            ["Pricing Agent", "Gnani Orchestrator", "Supplier Agent"],
        )
        self.assertEqual(
            [item["capability"] for item in response["results"]],
            ["pricing", "inventory", "supplier"],
        )
        self.assertTrue(response["results"][0]["recommendations"])
        self.assertTrue(response["results"][2]["recommendations"])
        self.assertEqual(
            response["results"][2]["result"]["records"][0]["SupplierName"],
            "Phone Supply",
        )

    async def test_supplier_call_draft_uses_bolna_without_dispatching(self) -> None:
        client = GnaniMCPClient()

        async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            if name == "get_inventory":
                return {
                    "source": "sqlite.inventory+products+categories",
                    "total": 1,
                    "records": [
                        {"ProductName": "Samsung Galaxy", "CategoryName": "Phones"}
                    ],
                }
            return {
                "source": "sqlite.suppliers+purchase_orders",
                "total": 1,
                "records": [
                    {
                        "SupplierID": "S1",
                        "SupplierName": "Phone Supply",
                        "ReliabilityScore": 0.9,
                    }
                ],
            }

        client._call_tool = AsyncMock(side_effect=call_tool)
        try:
            response = await client.handle_message(
                "Prepare a supplier call request for product Samsung Galaxy"
            )
        finally:
            await client.close()

        proposal = response["results"][-1]["proposed_actions"][0]
        self.assertEqual(proposal["type"], "supplier_call_request")
        self.assertEqual(proposal["integration"], "Existing Bolna supplier-call integration")
        self.assertEqual(proposal["execution_status"], "not_executed")
        self.assertTrue(proposal["owner_verification_required"])
        self.assertTrue(proposal["explicit_approval_required"])
        self.assertIn("No order is being placed", proposal["draft_script"])
        self.assertEqual(client._call_tool.await_count, 2)

    async def test_growth_and_collections_questions_route_correctly(self) -> None:
        for message, expected in (
            ("How is my business performing?", "get_growth_metrics"),
            ("Show customers with overdue payments", "list_overdue_accounts"),
        ):
            client = GnaniMCPClient()
            client._call_tool = AsyncMock(return_value={"source": "sqlite.test", "records": []})
            response = await client.handle_message(message)
            self.assertEqual(response["tool"], expected)
            self.assertEqual(response["results"][0]["agent"], "Growth Agent" if expected == "get_growth_metrics" else "Collections Agent")
            self.assertIsInstance(response["results"][0]["evidence"], list)
            self.assertIsInstance(response["results"][0]["missing_data"], list)

    async def test_growth_and_collections_cooperate_with_draft_followups(self) -> None:
        client = GnaniMCPClient()

        async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            if name == "get_growth_metrics":
                return {
                    "source": "sqlite.sales_raw+invoices+expenses+pending_payments",
                    "recorded_sales": 500.0,
                    "sales_row_count": 5,
                    "invoiced_amount": 650.0,
                    "invoice_count": 6,
                    "recorded_expenses": 300.0,
                    "expense_count": 4,
                    "pending_receivables": 150.0,
                    "pending_invoice_count": 2,
                    "forecasts_or_growth_initiatives_included": False,
                }
            return {
                "source": "sqlite.pending_payments+customers",
                "total": 1,
                "records": [
                    {
                        "InvoiceID": "I-1",
                        "CustomerID": "C-1",
                        "customer_name": "ABC Store",
                        "DueDate": "2026-11-01",
                        "AmountPending": 150.0,
                        "DaysOverdue": 30,
                    }
                ],
            }

        client._call_tool = AsyncMock(side_effect=call_tool)
        try:
            response = await client.handle_message(
                "How is my business performing and draft reminder messages for overdue accounts"
            )
        finally:
            await client.close()

        self.assertEqual(
            [item["agent"] for item in response["results"]],
            ["Growth Agent", "Collections Agent"],
        )
        growth = response["results"][0]
        self.assertFalse(growth["simulation"]["performed"])
        self.assertTrue(any("time series" in item for item in growth["missing_data"]))
        collections = response["results"][1]
        self.assertEqual(collections["priority_order"][0]["invoice_id"], "I-1")
        self.assertEqual(collections["proposed_actions"][0]["status"], "draft_only")
        self.assertEqual(
            collections["proposed_actions"][0]["execution_status"],
            "not_executed",
        )
        self.assertIn("ABC Store", collections["proposed_actions"][0]["draft_text"])
        self.assertTrue(collections["proposed_actions"][0]["explicit_approval_required"])

    async def test_ledger_keeps_both_sources_separate_and_attributed(self) -> None:
        client = GnaniMCPClient()

        async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            if name == "health_check":
                return {
                    "sources": {
                        "sqlite": {"available": True},
                        "excel": {"available": True},
                    }
                }
            source = arguments["source"]
            return {
                "source": "sqlite.ledger_entries" if source == "sqlite" else "excel.data/ledger.xlsx#Ledger",
                "records": [{"source": "sqlite.ledger_entries" if source == "sqlite" else "excel.data/ledger.xlsx#Ledger"}],
                "total": 1,
            }

        client._call_tool = AsyncMock(side_effect=call_tool)
        response = await client.handle_message("Show my ledger transactions")
        self.assertEqual(response["tool"], "get_ledger_transactions")
        self.assertEqual(
            response["sources"],
            ["sqlite.ledger_entries", "excel.data/ledger.xlsx#Ledger"],
        )
        self.assertEqual(len(response["results"]), 2)
        self.assertTrue(all(item["agent"] == "Ledger Agent" for item in response["results"]))
        self.assertTrue(all(item["evidence"] for item in response["results"]))
        self.assertEqual(
            [item["sources"] for item in response["results"]],
            [["sqlite.ledger_entries"], ["excel.data/ledger.xlsx#Ledger"]],
        )
        self.assertEqual(
            [
                call.args[1]["source"]
                for call in client._call_tool.await_args_list
                if call.args[0] == "get_ledger_transactions"
            ],
            ["sqlite", "excel"],
        )

    async def test_unavailable_ledger_source_is_not_called_after_health_check(self) -> None:
        client = GnaniMCPClient()

        async def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            if name == "health_check":
                return {
                    "sources": {
                        "sqlite": {"available": True},
                        "excel": {"available": False},
                    }
                }
            if arguments.get("source") == "sqlite":
                return {"source": "sqlite.ledger_entries", "records": [], "total": 0}
            self.fail(f"Ledger tool {name} should not run for an unavailable source.")
            return {}

        client._call_tool = AsyncMock(side_effect=call_tool)
        response = await client.handle_message("Show my ledger transactions")
        self.assertEqual(response["status"], "partial")
        self.assertIn("excel.data/ledger.xlsx#Ledger", response["sources"])
        self.assertEqual(client._call_tool.await_args_list[0].args[0], "health_check")
        self.assertEqual(len(client._call_tool.await_args_list), 2)

    def test_ledger_date_validation_and_mutation_block(self) -> None:
        invalid = route_message("Show ledger transactions from 2026-03-10 to 2026-02-01")
        self.assertEqual(invalid.status, "clarification")
        blocked = route_message("Record payment 100 for customer ABC")
        self.assertEqual(blocked.status, "blocked")
        self.assertIn("No transaction was created", blocked.response)

    def test_tool_arguments_are_validated_against_discovered_schema(self) -> None:
        tool = SimpleNamespace(
            inputSchema={
                "type": "object",
                "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200}},
                "required": ["limit"],
                "additionalProperties": False,
            }
        )
        with self.assertRaises(ToolArgumentError):
            validate_tool_arguments(tool, {"limit": "many"})
        with self.assertRaises(ToolArgumentError):
            validate_tool_arguments(tool, {"limit": 201})
        with self.assertRaises(ToolArgumentError):
            validate_tool_arguments(tool, {"limit": 10, "sql": "SELECT 1"})

    def test_ambiguous_customer_errors_include_source_and_candidates(self) -> None:
        result = SimpleNamespace(
            isError=True,
            content=[
                SimpleNamespace(
                    type="text",
                    text="ValueError: No exact customer match. Possible matches: ['ABC Store', 'ABC Mart']",
                )
            ],
        )
        from gnani_client import _extract_tool_data

        with self.assertRaises(CustomerAmbiguityError) as raised:
            _extract_tool_data(result, "excel")
        self.assertIn("ABC Store", str(raised.exception))
        self.assertEqual(raised.exception.source, "excel.data/ledger.xlsx#Ledger")

    def test_allowlist_contains_no_mutation_tools(self) -> None:
        self.assertFalse(any(
            name.startswith(("post_", "edit_", "delete_", "execute_", "write_"))
            for name in MCP_TOOL_ALLOWLIST
        ))
        self.assertIn("prepare_ledger_entry", MCP_TOOL_ALLOWLIST)

    async def test_missing_interpreter_is_reported_without_starting_process(self) -> None:
        client = GnaniMCPClient()
        with patch("gnani_client._python_executable", return_value=ROOT / "missing-python.exe"):
            with self.assertRaisesRegex(GnaniMCPError, "interpreter was not found"):
                await client._connect()
        await client.close()


class FastApiIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.test_db = Path(cls.temp.name) / "isolated.db"
        cls.project_db = ROOT / "sme_data.db"
        cls.workbook = ROOT / "data" / "ledger.xlsx"
        cls.db_hash = hashlib.sha256(cls.project_db.read_bytes()).hexdigest()
        cls.workbook_hash = hashlib.sha256(cls.workbook.read_bytes()).hexdigest()
        original_connect = sqlite3.connect

        def isolated_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
            if isinstance(database, (str, os.PathLike)) and Path(database).resolve() == cls.project_db.resolve():
                database = cls.test_db
            return original_connect(database, *args, **kwargs)

        with patch.object(sqlite3, "connect", side_effect=isolated_connect):
            cls.api = importlib.import_module("api")

    @classmethod
    def tearDownClass(cls) -> None:
        if hashlib.sha256(cls.project_db.read_bytes()).hexdigest() != cls.db_hash:
            raise AssertionError("API route tests modified the business database.")
        if hashlib.sha256(cls.workbook.read_bytes()).hexdigest() != cls.workbook_hash:
            raise AssertionError("API route tests modified the ledger workbook.")
        cls.temp.cleanup()

    def test_existing_chat_and_voice_routes_remain_registered(self) -> None:
        paths = {route.path for route in self.api.app.routes}
        self.assertIn("/api/chat", paths)
        self.assertIn("/api/gnani/stt", paths)
        self.assertIn("/api/gnani/orchestrate", paths)

    def test_orchestration_route_returns_agent_tool_and_sources(self) -> None:
        from fastapi.testclient import TestClient

        result = {
            "status": "success",
            "agent": "Ledger Agent",
            "tool": "get_ledger_transactions",
            "sources": ["sqlite.ledger_entries", "excel.data/ledger.xlsx#Ledger"],
            "response": "Separate source results.",
        }
        with patch.object(self.api.gnani_mcp_client, "handle_message", new=AsyncMock(return_value=result)):
            response = TestClient(self.api.app).post(
                "/api/gnani/orchestrate",
                json={"message": "Show ledger transactions"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), result)

    def test_orchestration_route_uses_safe_status_codes(self) -> None:
        from fastapi.testclient import TestClient

        client = TestClient(self.api.app)
        for result, expected_code in (
            ({"status": "ambiguous", "response": "Specify an exact customer."}, 409),
            ({"status": "unavailable", "response": "A data source is unavailable."}, 503),
        ):
            with self.subTest(status=result["status"]):
                with patch.object(
                    self.api.gnani_mcp_client,
                    "handle_message",
                    new=AsyncMock(return_value=result),
                ):
                    response = client.post(
                        "/api/gnani/orchestrate",
                        json={"message": "Show ledger transactions"},
                    )
                self.assertEqual(response.status_code, expected_code)
    def test_orchestration_route_blocks_legacy_ledger_write_intent(self) -> None:
        from fastapi.testclient import TestClient

        with patch.object(self.api.gnani_mcp_client, "handle_message", new=AsyncMock()) as handler:
            response = TestClient(self.api.app).post(
                "/api/gnani/orchestrate",
                json={"message": "Arun paid me today 3k"},
            )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["status"], "blocked")
        handler.assert_not_awaited()

    def test_existing_gnani_config_route_still_responds(self) -> None:
        from fastapi.testclient import TestClient

        response = TestClient(self.api.app).get("/api/gnani/config")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "success")


if __name__ == "__main__":
    unittest.main()
