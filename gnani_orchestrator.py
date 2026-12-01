"""Controlled orchestration service for Vyapaar's five first-class agents."""

from __future__ import annotations

import calendar
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable


ToolResolver = Callable[[str, str], Awaitable[str]]
ToolCaller = Callable[[str, dict[str, Any]], Awaitable[Any]]
ResultFormatter = Callable[[str, Any], str]


@dataclass(frozen=True)
class AgentStep:
    agent: str
    capability: str
    arguments: dict[str, Any]
    dependencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class OrchestrationPlan:
    status: str
    agent: str
    steps: tuple[AgentStep, ...] = ()
    response: str = ""
    locale: str = "en-IN"
    action: str | None = None


@dataclass(frozen=True)
class OwnerIdentity:
    owner_id: str | None = None
    verified: bool = False


@dataclass(frozen=True)
class ApprovalDecision:
    approval_id: str
    owner_id: str
    action: str
    approved: bool = True
    expires_at: datetime | None = None


class ConsequentialActionPolicy:
    """Verifies owner identity and approval before consequential operations."""

    def evaluate(
        self,
        action: str,
        owner: OwnerIdentity | None,
        approval: ApprovalDecision | None,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        if owner is None or not owner.verified or not owner.owner_id:
            return False, "A verified owner identity is required before this action."
        if approval is None:
            return False, "Explicit owner approval is required before this action."
        if not approval.approved:
            return False, "The proposed action was not approved."
        if approval.owner_id != owner.owner_id:
            return False, "The approval is not owned by the verified owner."
        if approval.action != action:
            return False, "The approval does not match the proposed action."
        if approval.expires_at is not None:
            current = now or datetime.now()
            if approval.expires_at <= current:
                return False, "The owner approval has expired."
        return True, ""


class GnaniOrchestrationService:
    """Routes text and transcribed voice messages through discovered MCP capabilities."""

    def __init__(
        self,
        resolver: ToolResolver,
        caller: ToolCaller,
        formatter: ResultFormatter,
        action_policy: ConsequentialActionPolicy | None = None,
    ) -> None:
        self.resolver = resolver
        self.caller = caller
        self.formatter = formatter
        self.action_policy = action_policy or ConsequentialActionPolicy()

    def detect_locale(self, message: str, language_code: str | None = None) -> str:
        if language_code:
            return language_code
        if re.search(r"[ಕ-೯]", message):
            return "kn-IN"
        if re.search(r"[క-౯]", message):
            return "te-IN"
        if re.search(r"[க-௿]", message):
            return "ta-IN"
        if re.search(r"[ऀ-ॿ]", message):
            return "hi-IN"
        return "en-IN"

    def plan_message(
        self,
        message: str,
        today: date | None = None,
        language_code: str | None = None,
    ) -> OrchestrationPlan:
        text = message.strip()
        locale = self.detect_locale(text, language_code)
        lowered = text.casefold()
        if not text:
            return OrchestrationPlan(
                "clarification",
                "Gnani Orchestrator",
                response="Please enter a business question.",
                locale=locale,
            )

        if self._ledger_mutation_intent(lowered):
            return OrchestrationPlan(
                "blocked",
                "Ledger Agent",
                response="Ledger changes are disabled in this read-only integration. No transaction was created or changed.",
                locale=locale,
            )

        if self._consequential_intent(lowered) and not self._draft_only_intent(lowered):
            if self._supplier_action_intent(lowered):
                agent = "Supplier Agent"
                action = "supplier_external_action"
            elif self._collection_action_intent(lowered):
                agent = "Collections Agent"
                action = "collections_external_action"
            else:
                agent = "Gnani Orchestrator"
                action = "external_business_action"
            return OrchestrationPlan(
                "approval_required",
                agent,
                response="Owner verification and explicit approval are required before this action.",
                locale=locale,
                action=action,
            )

        ledger_request = self._ledger_intent(lowered)
        collections_request = self._collections_intent(lowered)
        purchase_request = self._purchase_planning_intent(lowered)
        supplier_request = self._supplier_intent(lowered) or purchase_request
        pricing_request = self._pricing_intent(lowered)
        growth_request = self._growth_intent(lowered)
        inventory_request = self._inventory_intent(lowered)

        if ledger_request:
            if self._invalid_explicit_dates(text):
                return OrchestrationPlan(
                    "clarification",
                    "Ledger Agent",
                    response="That date range is invalid. Use YYYY-MM-DD dates with the start date on or before the end date.",
                    locale=locale,
                )

            if any(term in lowered for term in ("anomal", "inconsisten", "discrep", "duplicate", "mismatch", "विसंगति")):
                return OrchestrationPlan(
                    "ready",
                    "Ledger Agent",
                    (
                        AgentStep("Gnani Orchestrator", "health", {}),
                        AgentStep("Ledger Agent", "ledger_anomalies", {}),
                    ),
                    locale=locale,
                )

            if any(term in lowered for term in ("summary", "overview", "compare", "difference", "total", "सारांश")):
                return OrchestrationPlan(
                    "ready",
                    "Ledger Agent",
                    (
                        AgentStep("Ledger Agent", "ledger_summary", {}),
                    ),
                    locale=locale,
                )

            dates = self._extract_date_range(text, today)
            customer = self._extract_customer(text)
            if any(term in lowered for term in ("balance", "owe", "owed", "owing", "outstanding", "बकाया", "बाकी", "ಬಾಕಿ", "బాకీ", "பாக்கி")):
                if not customer:
                    return OrchestrationPlan(
                        "clarification",
                        "Ledger Agent",
                        response="Which exact customer should I look up? SQLite and Excel balances will be reported separately.",
                        locale=locale,
                    )
                return OrchestrationPlan(
                    "ready",
                    "Ledger Agent",
                    tuple(
                        [AgentStep("Gnani Orchestrator", "health", {})]
                        + [
                            AgentStep(
                                "Ledger Agent",
                                "ledger_balance",
                                {"customer": customer, "source": source},
                            )
                            for source in ("sqlite", "excel")
                        ]
                    ),
                    locale=locale,
                )

            if customer:
                return OrchestrationPlan(
                    "ready",
                    "Ledger Agent",
                    tuple(
                        [AgentStep("Gnani Orchestrator", "health", {})]
                        + [
                            AgentStep(
                                "Ledger Agent",
                                "ledger_customer",
                                {"customer": customer, "source": source, **dates, "limit": 50, "offset": 0},
                            )
                            for source in ("sqlite", "excel")
                        ]
                    ),
                    locale=locale,
                )

            if "search" in lowered or "खोज" in lowered or "search" in lowered:
                query_match = re.search(
                    r"\b(?:search|find)\s+(?:the\s+)?ledger(?:\s+for)?\s+(.+?)(?:[?.!]|$)",
                    text,
                    re.IGNORECASE,
                )
                query = query_match.group(1).strip() if query_match else ""
                if not query:
                    return OrchestrationPlan(
                        "clarification",
                        "Ledger Agent",
                        response="What customer, transaction, note, or reference should I search for?",
                        locale=locale,
                    )
                return OrchestrationPlan(
                    "ready",
                    "Ledger Agent",
                    tuple(
                        [AgentStep("Gnani Orchestrator", "health", {})]
                        + [
                            AgentStep(
                                "Ledger Agent",
                                "ledger_search",
                                {"query": query, "source": source, **dates, "limit": 50, "offset": 0},
                            )
                            for source in ("sqlite", "excel")
                        ]
                    ),
                    locale=locale,
                )

            return OrchestrationPlan(
                "ready",
                "Ledger Agent",
                tuple(
                    [AgentStep("Gnani Orchestrator", "health", {})]
                    + [
                        AgentStep(
                            "Ledger Agent",
                            "ledger_transactions",
                            {**dates, "source": source, "limit": 50, "offset": 0},
                        )
                        for source in ("sqlite", "excel")
                    ]
                ),
                locale=locale,
            )

        if supplier_request and pricing_request:
            product = self._extract_product_query(text)
            if not product:
                return OrchestrationPlan(
                    "clarification",
                    "Gnani Orchestrator",
                    response="Which exact product should I compare across pricing and supplier records?",
                    locale=locale,
                )
            supplier_query = self._extract_supplier_query(text) or ""
            return OrchestrationPlan(
                "ready",
                "Gnani Orchestrator",
                (
                    AgentStep(
                        "Pricing Agent",
                        "pricing",
                        {"product_query": product},
                    ),
                    AgentStep(
                        "Gnani Orchestrator",
                        "inventory",
                        {"limit": 200, "offset": 0},
                    ),
                    AgentStep(
                        "Supplier Agent",
                        "supplier",
                        {"query": supplier_query, "limit": 20, "offset": 0},
                        dependencies=("inventory",),
                    ),
                ),
                locale=locale,
            )

        if supplier_request:
            product = self._extract_product_query(text)
            if product:
                supplier_query = self._extract_supplier_query(text) or ""
                return OrchestrationPlan(
                    "ready",
                    "Supplier Agent",
                    (
                        AgentStep("Gnani Orchestrator", "inventory", {"limit": 200, "offset": 0}),
                        AgentStep(
                            "Supplier Agent",
                            "supplier",
                            {"query": supplier_query, "limit": 20, "offset": 0},
                            dependencies=("inventory",),
                        ),
                    ),
                    locale=locale,
                )
            if purchase_request:
                return OrchestrationPlan(
                    "clarification",
                    "Supplier Agent",
                    response="Which exact product should I prepare a reorder-threshold plan for?",
                    locale=locale,
                )
            return OrchestrationPlan(
                "ready",
                "Supplier Agent",
                (
                    AgentStep(
                        "Supplier Agent",
                        "supplier",
                        {
                            "query": self._extract_supplier_query(text) or "",
                            "limit": 20,
                            "offset": 0,
                        },
                    ),
                ),
                locale=locale,
            )

        if pricing_request:
            product = self._extract_product_query(text)
            if not product:
                return OrchestrationPlan(
                    "clarification",
                    "Pricing Agent",
                    response="Which product should I analyze?",
                    locale=locale,
                )
            steps: list[AgentStep] = [
                AgentStep(
                    "Pricing Agent",
                    "pricing",
                    {"product_query": product},
                )
            ]
            return OrchestrationPlan(
                "ready",
                "Pricing Agent",
                tuple(steps),
                locale=locale,
            )

        if growth_request or collections_request:
            steps = []
            if growth_request:
                steps.append(AgentStep("Growth Agent", "growth", {}))
            if collections_request:
                steps.append(
                    AgentStep(
                        "Collections Agent",
                        "collections",
                        {"limit": 50, "offset": 0},
                    )
                )
            return OrchestrationPlan(
                "ready",
                "Growth Agent" if len(steps) == 1 and growth_request else "Gnani Orchestrator",
                tuple(steps),
                locale=locale,
            )

        if inventory_request:
            capability = "low_stock" if any(
                term in lowered
                for term in (
                    "low stock",
                    "out of stock",
                    "reorder",
                    "स्टॉक",
                    "ಕಡಿಮೆ",
                    "తక్కువ",
                    "குறைந்த",
                )
            ) else "inventory"
            return OrchestrationPlan(
                "ready",
                "Gnani Orchestrator",
                (
                    AgentStep(
                        "Gnani Orchestrator",
                        capability,
                        {"limit": 100, "offset": 0},
                    ),
                ),
                locale=locale,
            )

        return OrchestrationPlan(
            "unsupported",
            "Gnani Orchestrator",
            response="This request is outside the read-only MCP capabilities. I can route inventory, pricing, supplier, growth, collections, and ledger questions.",
            locale=locale,
        )

    async def execute(
        self,
        message: str,
        today: date | None = None,
        language_code: str | None = None,
        owner: OwnerIdentity | None = None,
        approval: ApprovalDecision | None = None,
    ) -> dict[str, Any]:
        plan = self.plan_message(message, today=today, language_code=language_code)
        if plan.status == "approval_required":
            allowed, reason = self.action_policy.evaluate(
                plan.action or "external_business_action",
                owner,
                approval,
            )
            action_proposal = self._action_proposal(
                plan.action or "external_business_action",
                plan.agent,
                message,
                state="blocked" if allowed else "awaiting_owner_approval",
            )
            if allowed:
                return {
                    "status": "blocked",
                    "agent": plan.agent,
                    "tool": None,
                    "sources": [],
                    "response": "The owner approval is verified, but consequential action execution is not enabled in this integration.",
                    "approval_required": True,
                    "locale": plan.locale,
                    "results": [],
                    "proposed_actions": [action_proposal],
                }
            return {
                "status": plan.status,
                "agent": plan.agent,
                "tool": None,
                "sources": [],
                "response": f"{plan.response} {reason}".strip(),
                "approval_required": True,
                "locale": plan.locale,
                "results": [],
                "proposed_actions": [action_proposal],
            }
        if plan.status != "ready":
            return {
                "status": plan.status,
                "agent": plan.agent,
                "tool": None,
                "sources": [],
                "response": plan.response,
                "approval_required": False,
                "locale": plan.locale,
                "results": [],
            }

        results: list[dict[str, Any]] = []
        sources: list[str] = []
        source_health: dict[str, Any] = {}

        for step in plan.steps:
            if step.capability == "health":
                tool_name = await self.resolver(step.capability, step.agent)
                health = await self.caller(tool_name, step.arguments)
                if isinstance(health, dict):
                    source_health = health.get("sources", {}) if isinstance(health.get("sources", {}), dict) else {}
                    sources.extend(self._source_labels(health))
                continue

            source = step.arguments.get("source")
            if source and source_health:
                health_result = source_health.get(source)
                if not (
                    isinstance(health_result, dict)
                    and health_result.get("available") is True
                ):
                    label = {
                        "sqlite": "sqlite.ledger_entries",
                        "excel": "excel.data/ledger.xlsx#Ledger",
                    }.get(source, source)
                    unavailable_result = {
                        "source": label,
                        "available": False,
                        "error": "The configured ledger source is not available.",
                    }
                    entry = self._build_agent_result(
                        step,
                        None,
                        unavailable_result,
                        message,
                        plan.locale,
                    )
                    results.append(entry)
                    sources.append(label)
                    continue

            purchase_inventory: dict[str, Any] | None = None
            purchase_inventory_sources: list[str] = []
            if step.capability == "supplier" and step.dependencies:
                dependency_entries = [
                    item
                    for item in results
                    if item.get("capability") in step.dependencies
                ]
                inventory_result = next(
                    (
                        item["result"]
                        for item in dependency_entries
                        if item.get("capability") == "inventory"
                    ),
                    {},
                )
                query = self._extract_product_query(message)
                records = (
                    inventory_result.get("records", [])
                    if isinstance(inventory_result, dict)
                    else []
                )
                matching_records = [
                    item
                    for item in records
                    if isinstance(item, dict)
                    and query
                    and query.casefold()
                    in str(item.get("ProductName", "")).casefold()
                ]
                exact_matches = [
                    item
                    for item in matching_records
                    if str(item.get("ProductName", "")).casefold()
                    == (query or "").casefold()
                ]
                matches = exact_matches or matching_records
                if len(matches) > 1:
                    return {
                        "status": "clarification",
                        "agent": "Supplier Agent",
                        "tool": None,
                        "sources": self._source_labels(inventory_result),
                        "response": "That product name matches multiple inventory items. Please specify the exact product name.",
                        "approval_required": False,
                        "locale": plan.locale,
                        "results": results,
                    }
                if not matches:
                    return {
                        "status": "unavailable",
                        "agent": "Supplier Agent",
                        "tool": None,
                        "sources": self._source_labels(inventory_result),
                        "response": f"No exact product match was found for '{query}'.",
                        "approval_required": False,
                        "locale": plan.locale,
                        "results": results,
                    }
                purchase_inventory = matches[0]
                purchase_inventory_sources = self._source_labels(inventory_result)
                category = matches[0].get("CategoryName")
                if not category:
                    return {
                        "status": "unavailable",
                        "agent": "Supplier Agent",
                        "tool": None,
                        "sources": self._source_labels(inventory_result),
                        "response": f"The inventory record for '{matches[0].get('ProductName')}' has no recorded category.",
                        "approval_required": False,
                        "locale": plan.locale,
                        "results": results,
                    }
                arguments = {
                    **step.arguments,
                    "category": str(category),
                }
            else:
                arguments = dict(step.arguments)

            tool_name = await self.resolver(step.capability, step.agent)
            result = await self.caller(tool_name, arguments)
            entry = self._build_agent_result(
                step,
                tool_name,
                result,
                message,
                plan.locale,
            )
            if (
                purchase_inventory is not None
                and self._purchase_planning_intent(message.casefold())
            ):
                (
                    purchase_plan,
                    purchase_evidence,
                    purchase_recommendations,
                    purchase_missing_data,
                ) = self._assess_purchase_plan(
                    purchase_inventory,
                    purchase_inventory_sources,
                )
                entry["purchase_plan"] = purchase_plan
                entry["sources"] = list(
                    dict.fromkeys(
                        [*entry["sources"], *purchase_inventory_sources]
                    )
                )
                entry["evidence"].extend(purchase_evidence)
                entry["recommendations"].extend(purchase_recommendations)
                entry["missing_data"] = list(
                    dict.fromkeys(
                        [*entry["missing_data"], *purchase_missing_data]
                    )
                )
            results.append(entry)
            sources.extend(entry["sources"])

        unique_sources = list(dict.fromkeys(sources))
        names = list(
            dict.fromkeys(
                item["tool"]
                for item in results
                if item.get("tool") is not None
            )
        )
        data = [item["result"] for item in results]
        unavailable = [
            item
            for item in data
            if isinstance(item, dict) and item.get("available") is False
        ]
        ambiguous = [
            item
            for item in data
            if isinstance(item, dict) and item.get("status") == "ambiguous"
        ]
        status = (
            "ambiguous"
            if ambiguous
            else "partial"
            if unavailable and len(unavailable) < len(data)
            else "unavailable"
            if unavailable
            else "success"
        )

        response_lines = [self._format_agent_result(item) for item in results]

        return {
            "status": status,
            "agent": plan.agent,
            "agents": list(dict.fromkeys(item["agent"] for item in results)),
            "tool": names[0] if len(names) == 1 else names,
            "sources": unique_sources,
            "response": "\n".join(response_lines),
            "approval_required": False,
            "locale": plan.locale,
            "results": results,
        }

    def _source_labels(self, value: Any) -> list[str]:
        labels: list[str] = []
        if isinstance(value, dict):
            source = value.get("source")
            if isinstance(source, str):
                if source in {
                    "sqlite.ledger_entries",
                    "excel.data/ledger.xlsx#Ledger",
                }:
                    labels.append(source)
                elif " and " in source and "sqlite.ledger_entries" in source:
                    labels.extend(
                        [
                            "sqlite.ledger_entries",
                            "excel.data/ledger.xlsx#Ledger",
                        ]
                    )
                elif source.startswith("sqlite.") or source.startswith("excel."):
                    labels.append(source)
            for child in value.values():
                labels.extend(self._source_labels(child))
        elif isinstance(value, list):
            for child in value:
                labels.extend(self._source_labels(child))
        return list(dict.fromkeys(labels))

    def _build_agent_result(
        self,
        step: AgentStep,
        tool_name: str | None,
        result: Any,
        message: str,
        locale: str,
    ) -> dict[str, Any]:
        sources = self._source_labels(result)
        evidence: list[dict[str, Any]] = []
        recommendations: list[dict[str, Any]] = []
        missing_data: list[str] = []
        proposed_actions: list[dict[str, Any]] = []
        additional: dict[str, Any] = {}
        structured = isinstance(result, dict)

        if not structured:
            missing_data.append("The MCP tool did not return a structured object.")
        elif step.agent == "Pricing Agent":
            evidence, recommendations, missing_data = self._assess_pricing(result)
        elif step.agent == "Supplier Agent":
            evidence, recommendations, missing_data = self._assess_suppliers(result)
            if self._draft_only_intent(message.casefold()):
                proposed_actions.append(
                    self._supplier_call_proposal(result, message, locale)
                )
        elif step.agent == "Growth Agent":
            evidence, recommendations, missing_data = self._assess_growth(result)
            additional["simulation"] = {
                "performed": False,
                "note": "The reported figures are stored aggregates; no forecast or simulation was run.",
            }
        elif step.agent == "Collections Agent":
            evidence, recommendations, missing_data, priority_order = (
                self._assess_collections(result)
            )
            additional["priority_order"] = priority_order
            if self._draft_only_intent(message.casefold()):
                proposed_actions.extend(
                    self._collection_action_proposals(result, message)
                )
        elif step.agent == "Ledger Agent":
            evidence, recommendations, missing_data = self._assess_ledger(
                step.capability,
                result,
            )
        else:
            evidence = self._assess_general_result(result)
            if result.get("available") is False:
                missing_data.append(
                    str(result.get("error") or "The configured data source is unavailable.")
                )

        result_status = "success"
        if structured:
            if result.get("available") is False:
                result_status = "unavailable"
            elif result.get("status") in {
                "ambiguous",
                "not_found",
                "no_history",
                "partial",
            }:
                result_status = str(result["status"])

        entry = {
            "agent": step.agent,
            "capability": step.capability,
            "status": result_status,
            "tool": tool_name,
            "sources": sources,
            "result": result,
            "evidence": evidence,
            "recommendations": recommendations,
            "missing_data": list(dict.fromkeys(missing_data)),
            "proposed_actions": proposed_actions,
        }
        entry.update(additional)
        return entry

    def _assess_pricing(
        self,
        result: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        source = result.get("source")
        evidence = [
            {"field": field, "value": result.get(field), "source": source}
            for field in (
                "product_name",
                "current_selling_price",
                "observed_average_purchase_cost",
                "observed_gross_margin_percent",
                "sale_row_count",
                "units_sold",
                "recorded_sales_amount",
            )
            if field in result
        ]
        recommendations: list[dict[str, Any]] = []
        missing_data: list[str] = []
        status = result.get("status")

        if status == "ambiguous":
            evidence.append(
                {
                    "field": "candidates",
                    "value": result.get("candidates", []),
                    "source": source,
                }
            )
            missing_data.append("An exact product must be selected before pricing can be assessed.")
            return evidence, recommendations, missing_data
        if status == "not_found":
            missing_data.append("No matching product was found in the recorded catalog.")
            return evidence, recommendations, missing_data
        if status != "available":
            missing_data.append("The pricing tool did not return an available product analysis.")
            return evidence, recommendations, missing_data

        price = self._number(result.get("current_selling_price"))
        cost = self._number(result.get("observed_average_purchase_cost"))
        margin = self._number(result.get("observed_gross_margin_percent"))
        if price is None:
            missing_data.append("A recorded selling price is unavailable.")
        if cost is None:
            missing_data.append("An observed average purchase cost is unavailable.")
        if price is not None and price <= 0:
            missing_data.append("The recorded selling price is not positive; margin was not assessed.")
        elif price is not None and cost is not None:
            if price <= cost:
                recommendations.append(
                    {
                        "type": "review_price_vs_cost",
                        "text": "Review this product's selling price against its recorded average purchase cost; the observed price is at or below cost, so the recorded unit margin is non-positive before other expenses.",
                        "evidence_fields": [
                            "current_selling_price",
                            "observed_average_purchase_cost",
                        ],
                    }
                )
            else:
                recommendations.append(
                    {
                        "type": "compare_margin_to_owner_target",
                        "text": "Use the observed gross margin as a review baseline against the owner's target; this data alone does not justify a specific price change.",
                        "evidence_fields": [
                            "current_selling_price",
                            "observed_average_purchase_cost",
                            "observed_gross_margin_percent",
                        ],
                    }
                )
        if result.get("sale_row_count") == 0:
            missing_data.append("No sales rows were recorded, so demand and sales volume cannot be assessed.")
        missing_data.append(
            "Competitor prices, demand elasticity, and the owner's target margin were not provided."
        )
        if margin is None and price is not None and cost is not None and price > 0:
            missing_data.append("The MCP result did not include a calculated gross-margin percentage.")
        return evidence, recommendations, missing_data

    def _assess_suppliers(
        self,
        result: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        source = result.get("source")
        records = result.get("records")
        records = records if isinstance(records, list) else []
        evidence: list[dict[str, Any]] = [
            {"field": "supplier_count", "value": result.get("total", len(records)), "source": source}
        ]
        scored: list[tuple[float, dict[str, Any]]] = []
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                continue
            details = {
                field: record.get(field)
                for field in (
                    "SupplierID",
                    "SupplierName",
                    "PrimaryCategory",
                    "ReliabilityScore",
                    "purchase_order_count",
                    "recorded_purchase_total",
                )
                if field in record
            }
            evidence.append(
                {
                    "field": f"suppliers[{index}]",
                    "value": details,
                    "source": source,
                }
            )
            score = self._number(record.get("ReliabilityScore"))
            if score is not None:
                scored.append((score, record))

        recommendations: list[dict[str, Any]] = []
        missing_data: list[str] = []
        if scored:
            _, top_record = max(scored, key=lambda item: item[0])
            evidence.append(
                {
                    "field": "highest_recorded_reliability_score",
                    "value": {
                        "supplier_name": top_record.get("SupplierName"),
                        "reliability_score": top_record.get("ReliabilityScore"),
                    },
                    "source": source,
                }
            )
            recommendations.append(
                {
                    "type": "shortlist_for_quote_review",
                    "text": "Consider starting quote review with the supplier having the highest recorded reliability score; this score is historical and is not a current quote or availability check.",
                    "evidence_fields": ["highest_recorded_reliability_score"],
                }
            )
        elif records:
            recommendations.append(
                {
                    "type": "verify_supplier_details",
                    "text": "Review the recorded supplier and purchase-order details; no usable reliability score was returned to rank suppliers.",
                    "evidence_fields": ["supplier_count"],
                }
            )
        else:
            missing_data.append("No matching supplier records were returned.")
        missing_data.append(
            "Current quotations, live stock, delivery lead times, and payment terms are not available in the supplier records."
        )
        return evidence, recommendations, missing_data

    def _assess_purchase_plan(
        self,
        inventory: dict[str, Any],
        sources: list[str],
    ) -> tuple[
        dict[str, Any],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[str],
    ]:
        source = sources[0] if sources else inventory.get("source")
        stock = self._number(inventory.get("QuantityInStock"))
        reorder_point = self._number(inventory.get("ReorderPoint"))
        missing_data = [
            "Unit of measure, demand, lead time, supplier minimum order quantity and availability, purchase cost, and target stock are unavailable; this is only a reorder-threshold estimate."
        ]
        if stock is None:
            missing_data.append("Recorded on-hand inventory is missing or not numeric.")
        elif stock < 0:
            missing_data.append("Recorded on-hand inventory is negative; no quantity was estimated.")
        if reorder_point is None:
            missing_data.append("The configured reorder point is missing or not numeric.")
        elif reorder_point < 0:
            missing_data.append("The configured reorder point is negative; no quantity was estimated.")

        valid_values = (
            stock is not None
            and stock >= 0
            and reorder_point is not None
            and reorder_point >= 0
        )
        minimum_reorder_quantity = (
            max(reorder_point - stock, 0.0) if valid_values else None
        )
        product_name = inventory.get("ProductName")
        if minimum_reorder_quantity is None:
            status = "insufficient_data"
        elif minimum_reorder_quantity > 0:
            status = "minimum_reorder_quantity"
        else:
            status = "no_threshold_gap"

        purchase_plan = {
            "status": status,
            "product_name": product_name,
            "on_hand_quantity": inventory.get("QuantityInStock"),
            "configured_reorder_point": inventory.get("ReorderPoint"),
            "minimum_reorder_quantity": minimum_reorder_quantity,
            "source": source,
            "execution_status": "not_executed",
        }
        evidence = [
            {"field": "ProductName", "value": product_name, "source": source},
            {
                "field": "QuantityInStock",
                "value": inventory.get("QuantityInStock"),
                "source": source,
            },
            {
                "field": "ReorderPoint",
                "value": inventory.get("ReorderPoint"),
                "source": source,
            },
        ]
        recommendations: list[dict[str, Any]] = []
        if minimum_reorder_quantity is not None:
            evidence.append(
                {
                    "field": "minimum_reorder_quantity",
                    "value": minimum_reorder_quantity,
                    "source": source,
                }
            )
            if minimum_reorder_quantity > 0:
                text = (
                    f"Recorded stock is {stock:g}, which is "
                    f"{minimum_reorder_quantity:g} below the configured reorder "
                    f"point {reorder_point:g}. Consider this as a minimum quantity "
                    "to reach that threshold, not as a demand-based or final order."
                )
                recommendation_type = "threshold_restock_suggestion"
            else:
                text = (
                    "Recorded stock is at or above the configured reorder point; "
                    "the threshold alone indicates no minimum restock quantity."
                )
                recommendation_type = "no_threshold_restock_needed"
            recommendations.append(
                {
                    "type": recommendation_type,
                    "text": text,
                    "evidence_fields": [
                        "QuantityInStock",
                        "ReorderPoint",
                        "minimum_reorder_quantity",
                    ],
                }
            )
        return purchase_plan, evidence, recommendations, missing_data

    def _assess_growth(
        self,
        result: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        source = result.get("source")
        fields = (
            "recorded_sales",
            "sales_row_count",
            "invoiced_amount",
            "invoice_count",
            "recorded_expenses",
            "expense_count",
            "pending_receivables",
            "pending_invoice_count",
        )
        evidence = [
            {"field": field, "value": result.get(field), "source": source}
            for field in fields
            if field in result
        ]
        sales = self._number(result.get("recorded_sales"))
        expenses = self._number(result.get("recorded_expenses"))
        receivables = self._number(result.get("pending_receivables"))
        recommendations: list[dict[str, Any]] = []
        if receivables is not None and receivables > 0:
            recommendations.append(
                {
                    "type": "review_pending_receivables",
                    "text": "Review pending receivables as a cash-flow follow-up opportunity; no collection action was taken.",
                    "evidence_fields": ["pending_receivables", "pending_invoice_count"],
                }
            )
        if sales is not None and expenses is not None and expenses > sales:
            recommendations.append(
                {
                    "type": "verify_aggregate_periods",
                    "text": "Recorded expenses exceed recorded sales in the supplied aggregates; verify period alignment and data completeness before drawing a profitability conclusion.",
                    "evidence_fields": ["recorded_sales", "recorded_expenses"],
                }
            )
        missing_data = [
            "No date-bounded time series was returned, so a growth rate or trend cannot be calculated.",
            "No product margins, customer segments, or channel data was returned to quantify growth opportunities.",
        ]
        if result.get("forecasts_or_growth_initiatives_included") is False:
            missing_data.append("No forecast or simulated growth outcome is included.")
        return evidence, recommendations, missing_data

    def _assess_collections(
        self,
        result: dict[str, Any],
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[str],
        list[dict[str, Any]],
    ]:
        source = result.get("source")
        raw_records = result.get("records")
        records = [
            (index, record)
            for index, record in enumerate(raw_records if isinstance(raw_records, list) else [])
            if isinstance(record, dict)
        ]

        def priority(record: dict[str, Any]) -> tuple[bool, float, bool, float]:
            days = self._number(record.get("DaysOverdue"))
            amount = self._number(record.get("AmountPending"))
            return (
                days is None,
                -(days or 0.0),
                amount is None,
                -(amount or 0.0),
            )

        ordered = sorted(records, key=lambda item: (*priority(item[1]), item[0]))
        evidence: list[dict[str, Any]] = [
            {
                "field": "overdue_account_count",
                "value": result.get("total", len(records)),
                "source": source,
            }
        ]
        priority_order: list[dict[str, Any]] = []
        missing_data: list[str] = []
        for rank, (_, record) in enumerate(ordered, start=1):
            fields = {
                "customer_name": record.get("customer_name"),
                "invoice_id": record.get("InvoiceID"),
                "due_date": record.get("DueDate"),
                "days_overdue": record.get("DaysOverdue"),
                "amount_pending": record.get("AmountPending"),
            }
            evidence.append(
                {
                    "field": f"overdue_accounts[{rank - 1}]",
                    "value": fields,
                    "source": source,
                }
            )
            priority_order.append({"rank": rank, **fields})
            if self._number(record.get("DaysOverdue")) is None:
                missing_data.append(
                    f"Days overdue is missing for invoice {record.get('InvoiceID') or rank}."
                )
            if self._number(record.get("AmountPending")) is None:
                missing_data.append(
                    f"Pending amount is missing for invoice {record.get('InvoiceID') or rank}."
                )

        recommendations: list[dict[str, Any]] = []
        if ordered:
            recommendations.append(
                {
                    "type": "prioritize_follow_up",
                    "text": "Review accounts in descending days-overdue order, using pending amount as the tie-breaker; this is a transparent ordering, not a risk score.",
                    "evidence_fields": [
                        "overdue_accounts[0].days_overdue",
                        "overdue_accounts[0].amount_pending",
                    ],
                }
            )
        else:
            missing_data.append("No overdue accounts were returned for follow-up.")
        return evidence, recommendations, missing_data, priority_order

    def _assess_ledger(
        self,
        capability: str,
        result: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        source = result.get("source")
        evidence: list[dict[str, Any]] = []
        recommendations: list[dict[str, Any]] = []
        missing_data: list[str] = []

        if capability == "ledger_summary":
            source_summaries = result.get("sources")
            if isinstance(source_summaries, dict):
                for source_key, summary in source_summaries.items():
                    if not isinstance(summary, dict):
                        continue
                    label = summary.get("source", source_key)
                    for field in (
                        "record_count",
                        "history_completeness",
                        "absolute_balance_verified",
                        "anomaly_count",
                    ):
                        if field in summary:
                            evidence.append(
                                {
                                    "field": f"{source_key}.{field}",
                                    "value": summary[field],
                                    "source": label,
                                }
                            )
                    if summary.get("available") is False:
                        missing_data.append(f"{label} is unavailable.")
                    if summary.get("absolute_balance_verified") is False:
                        missing_data.append(
                            f"{label} has no verified absolute opening balance."
                        )
            evidence.extend(
                [
                    {
                        "field": "records_merged",
                        "value": result.get("records_merged"),
                        "source": source,
                    },
                    {
                        "field": "records_synchronized",
                        "value": result.get("records_synchronized"),
                        "source": source,
                    },
                ]
            )
            recommendations.append(
                {
                    "type": "preserve_source_separation",
                    "text": "Keep SQLite and Excel summaries separate; cross-source matches are candidates only and do not verify or reconcile balances.",
                    "evidence_fields": ["records_merged", "records_synchronized"],
                }
            )
        elif capability == "ledger_balance":
            for field in (
                "customer_query",
                "net_balance_change_since_first_record",
                "recorded_latest_balance",
                "history_completeness",
                "absolute_balance_verified",
                "authoritative_balance",
                "unknown_or_invalid_effect_record_ids",
            ):
                if field in result:
                    evidence.append(
                        {"field": field, "value": result[field], "source": source}
                    )
            if result.get("absolute_balance_verified") is not True:
                missing_data.append(
                    "No verified opening balance and complete transaction history are available; an authoritative customer balance is not reported."
                )
                recommendations.append(
                    {
                        "type": "do_not_treat_net_movement_as_balance",
                        "text": "Treat the reported value only as recorded movement since the first available row, not as the customer's absolute balance.",
                        "evidence_fields": [
                            "net_balance_change_since_first_record",
                            "history_completeness",
                            "absolute_balance_verified",
                        ],
                    }
                )
        elif capability == "ledger_anomalies":
            source_results = result.get("sources")
            anomaly_total = 0
            if isinstance(source_results, dict):
                for source_key, source_result in source_results.items():
                    if not isinstance(source_result, dict):
                        continue
                    label = source_result.get("source", source_key)
                    count = source_result.get("anomaly_count")
                    if count is not None:
                        evidence.append(
                            {
                                "field": f"{source_key}.anomaly_count",
                                "value": count,
                                "source": label,
                            }
                        )
                        anomaly_total += int(count) if isinstance(count, int) else 0
                    if source_result.get("available") is False:
                        missing_data.append(f"{label} is unavailable for anomaly review.")
            evidence.append(
                {
                    "field": "automatic_corrections",
                    "value": result.get("automatic_corrections"),
                    "source": source,
                }
            )
            if anomaly_total:
                recommendations.append(
                    {
                        "type": "manual_anomaly_review",
                        "text": "Review reported inconsistency and duplicate candidates manually; no record was changed or removed.",
                        "evidence_fields": ["sources.sqlite.anomaly_count", "sources.excel.anomaly_count"],
                    }
                )
        else:
            if result.get("status") == "ambiguous":
                evidence.append(
                    {
                        "field": "candidates",
                        "value": result.get("candidates", []),
                        "source": source,
                    }
                )
                missing_data.append("Select an exact customer name before interpreting this result.")
            for field in ("total", "record_count", "records", "undated_records_excluded_by_date_filter"):
                if field in result and field != "records":
                    evidence.append(
                        {"field": field, "value": result[field], "source": source}
                    )
            if isinstance(result.get("records"), list) and not result["records"]:
                missing_data.append("No ledger rows matched this query in the selected source.")
            if result.get("available") is False:
                missing_data.append("The selected ledger source is unavailable.")
        return evidence, recommendations, missing_data

    def _assess_general_result(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        source = result.get("source")
        evidence = []
        for field in ("total", "limit", "offset", "records"):
            if field in result:
                value = (
                    len(result[field])
                    if field == "records" and isinstance(result[field], list)
                    else result[field]
                )
                evidence.append(
                    {
                        "field": "record_count" if field == "records" else field,
                        "value": value,
                        "source": source,
                    }
                )
        return evidence

    def _supplier_call_proposal(
        self,
        result: dict[str, Any],
        message: str,
        locale: str,
    ) -> dict[str, Any]:
        records = result.get("records")
        records = [item for item in records if isinstance(item, dict)] if isinstance(records, list) else []
        selected = records[0] if len(records) == 1 else None
        lowered = message.casefold()
        call_reason = (
            "stock_confirmation"
            if "stock" in lowered or "availability" in lowered
            else "delivery_followup"
            if "delivery" in lowered or "shipment" in lowered
            else "price_review"
            if "discount" in lowered or "price review" in lowered
            else "quote"
        )
        product = self._extract_product_query(message)
        missing_inputs = [
            "A verified supplier contact phone number",
            "Order quantity and requested delivery date, if relevant",
            "Verified owner identity and explicit approval before dispatch",
        ]
        if selected is None:
            missing_inputs.insert(0, "Select one exact supplier from the returned records")
        return {
            "type": "supplier_call_request",
            "status": "draft_only",
            "execution_status": "not_executed",
            "integration": "Existing Bolna supplier-call integration",
            "source": result.get("source"),
            "supplier": (
                {
                    "supplier_id": selected.get("SupplierID"),
                    "supplier_name": selected.get("SupplierName"),
                }
                if selected is not None
                else None
            ),
            "call_reason": call_reason,
            "product_name": product,
            "language": locale.split("-", 1)[0],
            "draft_script": (
                "Please provide a current quotation, minimum order quantity, "
                f"stock availability, and delivery lead time for {product or '[product]'}. "
                "No order is being placed."
            ),
            "required_inputs": missing_inputs,
            "owner_verification_required": True,
            "explicit_approval_required": True,
        }

    def _collection_action_proposals(
        self,
        result: dict[str, Any],
        message: str,
    ) -> list[dict[str, Any]]:
        raw_records = result.get("records")
        records = raw_records if isinstance(raw_records, list) else []
        lowered = message.casefold()
        is_call = bool(re.search(r"\bcall(?:ing)?\b", lowered))
        proposals: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            customer = record.get("customer_name") or record.get("CustomerID")
            amount = self._number(record.get("AmountPending"))
            if not customer or amount is None or amount <= 0:
                continue
            invoice = record.get("InvoiceID")
            days = record.get("DaysOverdue")
            due_date = record.get("DueDate")
            facts = (
                f"invoice {invoice}, " if invoice is not None else ""
            ) + f"pending amount {record.get('AmountPending')}"
            if days is not None:
                facts += f", {days} days overdue"
            if due_date:
                facts += f", due {due_date}"
            draft_text = (
                f"Hello {customer}, our records show {facts}. "
                "Could you confirm the expected payment date? If this has already been paid, "
                "please disregard this reminder and share the payment reference."
            )
            proposals.append(
                {
                    "type": "collection_call_request" if is_call else "collection_message",
                    "status": "draft_only",
                    "execution_status": "not_executed",
                    "integration": (
                        "Existing Bolna collections-call integration"
                        if is_call
                        else "No outbound messaging integration invoked"
                    ),
                    "source": result.get("source"),
                    "customer_name": customer,
                    "invoice_id": invoice,
                    "amount_pending": record.get("AmountPending"),
                    "draft_text": draft_text,
                    "owner_verification_required": True,
                    "explicit_approval_required": True,
                }
            )
        return proposals

    def _action_proposal(
        self,
        action: str,
        agent: str,
        message: str,
        state: str = "awaiting_owner_approval",
    ) -> dict[str, Any]:
        if agent == "Supplier Agent":
            integration = "Existing Bolna supplier-call integration"
        elif agent == "Collections Agent":
            integration = (
                "Existing Bolna collections-call integration"
                if re.search(r"\b(call|dial|phone)\b", message.casefold())
                else "Existing collections messaging workflow"
            )
        else:
            integration = None
        return {
            "type": action,
            "status": state,
            "execution_status": "not_executed",
            "integration": integration,
            "owner_verification_required": True,
            "explicit_approval_required": True,
            "execution_enabled": False,
        }

    def _format_agent_result(self, item: dict[str, Any]) -> str:
        tool_name = item.get("tool") or item["capability"]
        lines = [self.formatter(tool_name, item["result"])]
        evidence_by_field = {
            entry["field"]: entry
            for entry in item.get("evidence", [])
            if isinstance(entry, dict) and "field" in entry
        }
        for recommendation in item.get("recommendations", []):
            if not isinstance(recommendation, dict):
                continue
            lines.append(f"Recommendation: {recommendation.get('text', '')}")
            evidence_fields = recommendation.get("evidence_fields", [])
            evidence_text = [
                f"{field}={evidence_by_field[field].get('value')}"
                for field in evidence_fields
                if field in evidence_by_field
            ]
            if evidence_text:
                lines.append("Evidence: " + "; ".join(evidence_text))
        for missing in item.get("missing_data", []):
            lines.append(f"Missing data: {missing}")
        for proposal in item.get("proposed_actions", []):
            if isinstance(proposal, dict) and proposal.get("status") == "draft_only":
                lines.append(
                    "Draft prepared only; it was not sent or called. "
                    "Verified owner identity and explicit approval are required before dispatch."
                )
        return "\n".join(line for line in lines if line)

    @staticmethod
    def _number(value: Any) -> float | None:
        if isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    def _draft_only_intent(self, lowered: str) -> bool:
        has_draft_verb = bool(
            re.search(r"\b(?:prepare|draft|compose|write|generate)\b", lowered)
        )
        has_request_type = bool(
            re.search(
                r"\b(?:call(?:ing)?|email|message|reminder|follow[- ]?up|request)\b",
                lowered,
            )
        )
        contains_execution_verb = bool(
            re.search(
                r"\b(?:send|dial|phone|contact|place|submit|execute)\b",
                lowered,
            )
            or re.search(
                r"\bcall\s+(?:my|the|a|supplier|vendor|customer|client|them|him|her|now)\b",
                lowered,
            )
        )
        return has_draft_verb and has_request_type and not contains_execution_verb

    def _ledger_mutation_intent(self, lowered: str) -> bool:
        return bool(
            re.search(
                r"\b(record|post|edit|update|delete|remove|add|enter|log|create)\b"
                r".*\b(ledger|transaction|payment|entry|खाता|उधार|ಬಾಕಿ|లెడ్జర్|பாக்கி)\b",
                lowered,
            )
            or re.search(r"\b(paid\s+me|gave\s+me)\b.*\b\d+", lowered)
        )

    def _consequential_intent(self, lowered: str) -> bool:
        return bool(
            re.search(r"\b(call|dial|phone|contact)\b", lowered)
            or re.search(r"\b(place|submit)\s+(?:a\s+)?(?:purchase\s+)?order\b", lowered)
            or re.search(r"\bsend\s+(?:an?\s+)?email\b", lowered)
            or re.search(r"\bverify\s+(?:a\s+)?payment\b", lowered)
            or re.search(r"\breject\s+(?:a\s+)?(?:payment\s+)?claim\b", lowered)
        )

    def _supplier_action_intent(self, lowered: str) -> bool:
        return bool(
            re.search(
                r"\b(supplier|vendor|procurement|purchase order)\b",
                lowered,
            )
            and re.search(
                r"\b(call|dial|phone|contact|send|place|submit|email|order)\b",
                lowered,
            )
        )

    def _collection_action_intent(self, lowered: str) -> bool:
        return bool(
            re.search(
                r"\b(customer|client|collection|payment|receivable)\b",
                lowered,
            )
            and re.search(
                r"\b(call|dial|phone|contact|send|email|verify|reject)\b",
                lowered,
            )
        )

    def _ledger_intent(self, lowered: str) -> bool:
        terms = (
            "ledger",
            "katha",
            "transaction",
            "ledger balance",
            "payment history",
            "खाता",
            "लेजर",
            "उधार",
            "बही",
            "ಕತೆ",
            "ಲೆಡ್ಜರ್",
            "బాకీ",
            "లెడ్జర్",
            "புத்தகம்",
            "பாக்கி",
        )
        if any(term in lowered for term in terms):
            return True
        if re.search(r"\bwhat\s+did\s+customer\s+\w+", lowered):
            return True
        return bool(
            re.search(r"\b(customer|client|account)\b", lowered)
            and re.search(
                r"\b(balance|payment|payments|received|owe|owes|owed|owing|statement|history|outstanding)\b",
                lowered,
            )
        )

    def _collections_intent(self, lowered: str) -> bool:
        terms = (
            "overdue",
            "collections",
            "collection",
            "past due",
            "late payment",
            "payment reminder",
            "payment follow-up",
            "payment follow up",
            "receivable",
            "बकाया",
            "वसूली",
            "ಬಾಕಿ",
            "వసూది",
            "பாக்கி",
        )
        return any(term in lowered for term in terms)

    def _supplier_intent(self, lowered: str) -> bool:
        terms = (
            "supplier",
            "suppliers",
            "vendor",
            "vendors",
            "sourcing",
            "procure",
            "procurement",
            "विक्रेता",
            "सप्लायर",
            "ಸರಬರಾಜುದಾರ",
            "విక్రేత",
            "சப்ளையர்",
        )
        return any(term in lowered for term in terms)

    def _purchase_planning_intent(self, lowered: str) -> bool:
        return bool(
            re.search(
                r"\b(?:plan(?:ning)?\s+(?:(?:a|my|the)\s+)?(?:purchase|reorder)|"
                r"purchase\s+(?:plan|planning)|reorder\s+quantity|order\s+quantity|"
                r"quantity\s+to\s+(?:order|purchase|reorder)|"
                r"how\s+much\s+to\s+(?:order|purchase)|"
                r"how\s+many(?:\s+units)?\s+to\s+(?:order|purchase))\b",
                lowered,
            )
        )

    def _pricing_intent(self, lowered: str) -> bool:
        terms = (
            "pricing",
            "price",
            "margin",
            "markup",
            "price revision",
            "reprice",
            "कीमत",
            "मूल्य",
            "ಬೆಲೆ",
            "లాభ",
            "ధర",
            "விலை",
        )
        return any(term in lowered for term in terms)

    def _growth_intent(self, lowered: str) -> bool:
        terms = (
            "growth",
            "business performance",
            "business performing",
            "revenue",
            "sales trend",
            "how is my business",
            "बिक्री",
            "राजस्व",
            "ಮಾರಾಟ",
            "ఆదాయం",
            "விற்பனை",
        )
        return any(term in lowered for term in terms)

    def _inventory_intent(self, lowered: str) -> bool:
        terms = (
            "low stock",
            "out of stock",
            "reorder",
            "inventory",
            "stock level",
            "स्टॉक",
            "ಕಡಿಮೆ",
            "తక్కువ",
            "குறைந்த",
        )
        return any(term in lowered for term in terms)

    def _extract_customer(self, message: str) -> str | None:
        match = re.search(
            r"\b(?:customer|client|account)\s+(?:named\s+)?([A-Za-z0-9][A-Za-z0-9 &'’.-]{0,79}?)"
            r"(?=\s+(?:this|last|from|between|in|for|paid|pay|payment|payments|received|owe|owes|owed|owing|statement|history|transaction|transactions|balance|outstanding)\b|[?.!,]|$)",
            message,
            re.IGNORECASE,
        )
        if not match:
            return None
        customer = match.group(1).strip(" '\"")
        return customer or None

    def _extract_product_query(self, message: str) -> str | None:
        match = re.search(
            r"\b(?:for|on|about|of)\s+(?:the\s+)?(?:product\s+)?[\"']?(.+?)"
            r"(?:[\"']?\s+(?:price|pricing|margin|this|last|today|quote|quotation|call|request|order|stock|availability)\b|[?.!,]|$)",
            message,
            re.IGNORECASE,
        )
        if not match:
            return None
        product = match.group(1).strip(" '\"")
        normalized_product = re.sub(
            r"^(?:(?:the|a|an)\s+)?(?:(?:current|latest|best)\s+)?",
            "",
            product.casefold(),
        ).strip()
        if normalized_product in {
            "",
            "current",
            "latest",
            "best",
            "quote",
            "quotation",
            "call",
            "request",
            "order",
            "stock",
            "availability",
            "price",
            "pricing",
        }:
            return None
        if product.casefold() in {"my product", "my products", "products", "all products"}:
            return None
        return product or None

    def _extract_supplier_query(self, message: str) -> str | None:
        match = re.search(
            r"\b(?:supplier|suppliers|vendor|vendors)\s+(?:named\s+)?"
            r"([A-Za-z0-9][A-Za-z0-9 &'’.-]{0,79}?)"
            r"(?=\s+(?:for|from|with|about|who|that|quote|call|price|pricing)\b|[?.!,]|$)",
            message,
            re.IGNORECASE,
        )
        if not match:
            return None
        supplier = match.group(1).strip(" '\"")
        if supplier.casefold().startswith(("for ", "from ", "with ", "about ")):
            return None
        if supplier.casefold() in {"my suppliers", "all suppliers", "suppliers"}:
            return None
        return supplier or None

    def _extract_date_range(
        self,
        message: str,
        today: date | None = None,
    ) -> dict[str, str]:
        today = today or date.today()
        lowered = message.lower()
        if "last month" in lowered:
            last_month = today.month - 1 or 12
            year = today.year if today.month > 1 else today.year - 1
            return {
                "start_date": date(year, last_month, 1).isoformat(),
                "end_date": date(
                    year,
                    last_month,
                    calendar.monthrange(year, last_month)[1],
                ).isoformat(),
            }
        if "this month" in lowered:
            return {
                "start_date": date(today.year, today.month, 1).isoformat(),
                "end_date": today.isoformat(),
            }
        if "yesterday" in lowered:
            yesterday = today - timedelta(days=1)
            return {"start_date": yesterday.isoformat(), "end_date": yesterday.isoformat()}
        if "today" in lowered:
            return {"start_date": today.isoformat(), "end_date": today.isoformat()}
        dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", message)
        if len(dates) >= 2:
            try:
                start, end = (
                    datetime.strptime(value, "%Y-%m-%d").date()
                    for value in dates[:2]
                )
            except ValueError:
                return {}
            if start > end:
                return {}
            return {"start_date": start.isoformat(), "end_date": end.isoformat()}
        if dates:
            try:
                return {
                    "start_date": datetime.strptime(
                        dates[0],
                        "%Y-%m-%d",
                    ).date().isoformat()
                }
            except ValueError:
                return {}
        return {}

    def _invalid_explicit_dates(self, message: str) -> bool:
        if re.search(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{4}\b", message):
            return True
        dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", message)
        if not dates:
            return False
        try:
            parsed = [
                datetime.strptime(value, "%Y-%m-%d").date()
                for value in dates
            ]
        except ValueError:
            return True
        return len(parsed) > 1 and parsed[0] > parsed[1]


def capabilities_from_plan(plan: OrchestrationPlan) -> set[str]:
    return {step.capability for step in plan.steps}
