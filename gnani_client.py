"""Compatibility facade for Gnani orchestration and the dedicated MCP client."""

from __future__ import annotations

import ast
import calendar
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from mcp_client import (
    MCPConnectionError,
    MCPDiscoveryError,
    MCPReadOnlyViolationError,
    MCPToolArgumentError,
    MCPToolExecutionError,
    MCPToolNotFoundError,
    VyapaarMCPClient,
)
from gnani_orchestrator import (
    AgentStep,
    ApprovalDecision,
    ConsequentialActionPolicy,
    GnaniOrchestrationService,
    OrchestrationPlan,
    OwnerIdentity,
)


LOGGER = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parent
MCP_SERVER_PATH = PROJECT_ROOT / "mcp_server" / "server.py"

# Deprecated compatibility export. Execution is policy-controlled and dynamically
# resolved by VyapaarMCPClient; this set is not used as an execution allowlist.
MCP_TOOL_ALLOWLIST = frozenset(
    {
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
)


class GnaniMCPError(RuntimeError):
    """A safe, user-presentable MCP integration failure."""


class ToolArgumentError(ValueError):
    """A proposed MCP argument does not match the discovered tool schema."""


class CustomerAmbiguityError(ToolArgumentError):
    """The Ledger source found partial customer-name matches, not an exact match."""

    def __init__(self, candidates: list[str], source: str | None = None) -> None:
        self.candidates = candidates
        self.source = source
        super().__init__(
            "Customer name is ambiguous"
            + (f" in {source}" if source else "")
            + ". Possible exact matches: "
            + ", ".join(candidates[:10])
            + "."
        )


class MCPSourceUnavailableError(GnaniMCPError):
    """A configured business-data source could not be opened."""

    def __init__(self, source: str) -> None:
        self.source = source
        super().__init__(f"The configured business data source is unavailable: {source}.")


@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class RoutingPlan:
    status: str
    agent: str
    calls: tuple[ToolCall, ...] = ()
    response: str = ""


def _extract_customer(message: str) -> str | None:
    match = re.search(
        r"\b(?:customer|client|account|ग्राहक|ಗ್ರಾಹಕ|ఖాతాదారు|வாடிக்கையாளர்)\s+(?:named\s+)?([A-Za-z0-9][A-Za-z0-9 &'’.-]{0,79}?)"
        r"(?=\s+(?:this|last|from|between|in|for|paid|pay|payment|payments|received|owe|owes|owed|owing|statement|history|transaction|transactions|balance|outstanding)\b|[?.!,]|$)",
        message,
        re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r"(?:ग्राहक|ಗ್ರಾಹಕ|ఖాతాదారు|வாடிக்கையாளர்)\s+([^\s,.!?]+)",
            message,
        )
    if not match:
        return None
    customer = match.group(1).strip(" '\"")
    return customer or None


def _extract_product_query(message: str) -> str | None:
    match = re.search(
        r"\b(?:for|on|about|product)\s+(?:the\s+)?(?:product\s+)?[\"']?(.+?)"
        r"(?:[\"']?\s+(?:price|pricing|margin|this|last|today)\b|[?.!,]|$)",
        message,
        re.IGNORECASE,
    )
    if not match:
        match = re.search(
            r"(?:उत्पाद|ಸಾಮಾನು|ఉత్పత్తి|தயாரிப்பு)\s+([^\s,.!?]+)",
            message,
        )
    if not match:
        return None
    product = match.group(1).strip(" '\"")
    if product.casefold() in {
        "my product",
        "my products",
        "products",
        "all products",
        "उत्पाद",
        "ಸಾಮಾನು",
        "ఉత్పత్తి",
        "தயாரிப்பு",
    }:
        return None
    return product or None


def _extract_date_range(message: str, today: date | None = None) -> dict[str, str]:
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


def _invalid_explicit_dates(message: str) -> bool:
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


def _source_calls(name: str, arguments: dict[str, Any]) -> tuple[ToolCall, ...]:
    return tuple(
        ToolCall(name, {**arguments, "source": source})
        for source in ("sqlite", "excel")
    )


def route_message(message: str, today: date | None = None) -> RoutingPlan:
    """Legacy routing-plan facade; execution uses capability-based orchestration."""
    service = GnaniOrchestrationService(
        resolver=lambda capability, agent: _resolver_stub(capability),
        caller=lambda tool_name, arguments: _caller_stub(tool_name),
        formatter=lambda tool_name, result: str(result),
    )
    plan = service.plan_message(message, today=today)
    capability_to_legacy_name = {
        "health": "health_check",
        "inventory": "get_inventory",
        "low_stock": "get_low_stock_items",
        "pricing": "analyze_product_pricing",
        "supplier": "find_suppliers",
        "growth": "get_growth_metrics",
        "collections": "list_overdue_accounts",
        "ledger_summary": "get_ledger_summary",
        "ledger_list": "list_ledger_entries",
        "ledger_transactions": "get_ledger_transactions",
        "ledger_customer": "get_customer_ledger",
        "ledger_balance": "get_ledger_balance",
        "ledger_search": "search_ledger_entries",
        "ledger_anomalies": "get_ledger_anomalies",
        "ledger_draft": "prepare_ledger_entry",
    }
    calls = tuple(
        ToolCall(
            capability_to_legacy_name.get(step.capability, step.capability),
            dict(step.arguments),
        )
        for step in plan.steps
    )
    return RoutingPlan(
        status=plan.status,
        agent=plan.agent,
        calls=calls,
        response=plan.response,
    )


async def _resolver_stub(capability: str) -> str:
    return capability


async def _caller_stub(tool_name: str) -> dict[str, Any]:
    return {}


def _validate_value(value: Any, schema: dict[str, Any], location: str) -> None:
    expected = schema.get("type")
    type_matches = {
        "string": lambda item: isinstance(item, str),
        "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
        "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
        "boolean": lambda item: isinstance(item, bool),
        "object": lambda item: isinstance(item, dict),
        "array": lambda item: isinstance(item, list),
    }
    if expected in type_matches and not type_matches[expected](value):
        raise ToolArgumentError(f"{location} must be {expected}.")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolArgumentError(f"{location} is not an allowed value.")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolArgumentError(f"{location} is below the allowed minimum.")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolArgumentError(f"{location} exceeds the allowed maximum.")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise ToolArgumentError(f"{location} is too short.")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise ToolArgumentError(f"{location} is too long.")


def validate_tool_arguments(tool: Any, arguments: dict[str, Any]) -> None:
    schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None)
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise GnaniMCPError("MCP tool discovery returned an invalid input schema.")
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        raise GnaniMCPError("MCP tool discovery returned an invalid input schema.")
    required = schema.get("required", [])
    for key in required:
        if key not in arguments:
            raise ToolArgumentError(f"Missing required argument: {key}.")
    if schema.get("additionalProperties") is False:
        extras = set(arguments) - set(properties)
        if extras:
            raise ToolArgumentError(f"Unexpected argument: {sorted(extras)[0]}.")
    for key, value in arguments.items():
        if key not in properties:
            continue
        property_schema = properties[key]
        if isinstance(property_schema, dict):
            _validate_value(value, property_schema, key)


def _child_environment() -> dict[str, str]:
    allowed = (
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "HOME",
        "TMPDIR",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "COMSPEC",
        "PATHEXT",
        "PYTHONUTF8",
        "VYAPAAR_DB_PATH",
        "VYAPAAR_LEDGER_XLSX",
    )
    return {key: os.environ[key] for key in allowed if key in os.environ}


def _python_executable() -> Path:
    configured = os.environ.get("VYAPAAR_MCP_PYTHON", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    if os.name == "nt":
        local = PROJECT_ROOT / "mcp_server" / ".venv" / "Scripts" / "python.exe"
    else:
        local = PROJECT_ROOT / "mcp_server" / ".venv" / "bin" / "python"
    return local if local.is_file() else Path(sys.executable).resolve()


def _extract_tool_data(result: Any, source: str | None = None) -> Any:
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        text_blocks = [
            item.text
            for item in (getattr(result, "content", None) or [])
            if getattr(item, "type", None) == "text"
            and isinstance(getattr(item, "text", None), str)
        ]
        message = "\n".join(text_blocks)
        if "SQLite database not found" in message:
            source_label = (
                "sqlite.ledger_entries"
                if source == "sqlite"
                else "sqlite business database"
            )
            raise MCPSourceUnavailableError(source_label)
        if "Ledger workbook not found" in message:
            raise MCPSourceUnavailableError("excel.data/ledger.xlsx#Ledger")
        marker = "Possible matches:"
        if marker in message:
            candidate_match = re.search(r"Possible matches:\s*(\[[^\]]*\])", message)
            if candidate_match:
                try:
                    candidates = ast.literal_eval(candidate_match.group(1))
                except (ValueError, SyntaxError):
                    candidates = []
                if candidates and all(isinstance(item, str) for item in candidates):
                    source_label = {
                        "sqlite": "sqlite.ledger_entries",
                        "excel": "excel.data/ledger.xlsx#Ledger",
                    }.get(source or "")
                    raise CustomerAmbiguityError(candidates, source_label)
        if any(
            phrase in message
            for phrase in (
                "must use YYYY-MM-DD",
                "must be between",
                "must not be empty",
            )
        ):
            raise ToolArgumentError("The MCP tool rejected invalid search parameters.")
        raise GnaniMCPError("The MCP tool reported an execution error.")

    structured = getattr(result, "structured_content", None)
    if structured is None:
        structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return structured
    text_blocks = [
        item.text
        for item in (getattr(result, "content", None) or [])
        if getattr(item, "type", None) == "text"
        and isinstance(getattr(item, "text", None), str)
    ]
    if len(text_blocks) == 1:
        try:
            return json.loads(text_blocks[0])
        except json.JSONDecodeError:
            return {"text": text_blocks[0]}
    if text_blocks:
        return {"text": "\n".join(text_blocks)}
    return {}


def _source_labels(value: Any) -> list[str]:
    labels: list[str] = []
    if isinstance(value, dict):
        source = value.get("source")
        if isinstance(source, str):
            labels.append(source)
        for child in value.values():
            labels.extend(_source_labels(child))
    elif isinstance(value, list):
        for child in value:
            labels.extend(_source_labels(child))
    return list(dict.fromkeys(labels))


def _format_tool_result(tool_name: str, result: Any) -> str:
    values = result if isinstance(result, list) else [result]
    lines: list[str] = []
    for value in values:
        if not isinstance(value, dict):
            lines.append(str(value))
            continue
        if value.get("available") is False:
            lines.append(
                f"{value.get('source', 'Business data source')} unavailable: "
                f"{value.get('error', 'source not available')}."
            )
            continue
        if value.get("status") == "ambiguous":
            candidates = value.get("candidates", [])
            lines.append(
                f"Customer query '{value.get('customer_query', '')}' is ambiguous in "
                f"{value.get('source')}. Possible exact matches: "
                + (
                    ", ".join(str(item) for item in candidates)
                    if candidates
                    else "please provide an exact name"
                )
                + "."
            )
            continue
        if tool_name in {"get_ledger_summary", "ledger_summary", "get_ledger_anomalies", "ledger_anomalies"}:
            for source_name, source_data in (value.get("sources") or {}).items():
                if not isinstance(source_data, dict):
                    continue
                label = source_data.get("source", source_name)
                if tool_name in {"get_ledger_anomalies", "ledger_anomalies"}:
                    anomalies = source_data.get("anomalies", [])
                    lines.append(
                        f"{label}: {source_data.get('anomaly_count', len(anomalies))} "
                        "possible inconsistency/anomaly item(s)."
                    )
                    continue
                lines.append(
                    f"{label}: {source_data.get('record_count', 'unknown')} record(s); "
                    f"history completeness: {source_data.get('history_completeness', 'unknown')}; "
                    f"absolute balance verified: {source_data.get('absolute_balance_verified', False)}."
                )
            comparison = value.get("cross_source_comparison")
            if isinstance(comparison, dict):
                lines.append(
                    "Cross-source comparison only (not merged): "
                    f"{comparison.get('exact_candidate_matches_including_date', 0)} "
                    "exact candidate match(es); "
                    f"{comparison.get('candidate_matches_excluding_date', 0)} "
                    "candidate match(es) excluding date."
                )
            continue
        if isinstance(value.get("records"), list):
            source = value.get("source")
            records = value["records"]
            lines.append(
                f"{value.get('total', len(records))} record(s) from "
                f"{source or 'the MCP data source'}."
            )
            if value.get("undated_records_excluded_by_date_filter", 0):
                lines.append(
                    f"{value['undated_records_excluded_by_date_filter']} "
                    "undated record(s) were excluded by the date filter."
                )
            for record in records[:10]:
                if not isinstance(record, dict):
                    continue
                label = (
                    record.get("customer_name")
                    or record.get("ProductName")
                    or record.get("product_name")
                    or record.get("SupplierName")
                    or record.get("supplier_name")
                    or record.get("InvoiceID")
                    or record.get("record_id")
                    or "Record"
                )
                details = ", ".join(
                    f"{key}: {item}"
                    for key, item in record.items()
                    if key
                    not in {
                        "customer_name",
                        "ProductName",
                        "product_name",
                        "SupplierName",
                        "supplier_name",
                        "InvoiceID",
                        "record_id",
                        "source",
                    }
                    and item is not None
                )
                lines.append(f"- {label}" + (f" — {details}" if details else ""))
            if len(records) > 10:
                lines.append(
                    f"- {len(records) - 10} more record(s) are available through pagination."
                )
            continue
        if tool_name in {
            "get_ledger_balance",
            "ledger_balance",
        }:
            lines.append(
                f"{value.get('customer_query', 'Customer')} ({value.get('source')}): "
                f"net recorded change since first record: "
                f"{value.get('net_balance_change_since_first_record')}; "
                f"history completeness: {value.get('history_completeness', 'unknown')}."
            )
            continue
        if tool_name in {"analyze_product_pricing", "pricing"}:
            if value.get("status") == "not_found":
                lines.append(
                    f"No product matched the query '{value.get('product_query', '')}'."
                )
                continue
            lines.append(
                f"{value.get('product_name', value.get('status', 'Pricing result'))} "
                f"({value.get('source')}): selling price "
                f"{value.get('current_selling_price')}, observed purchase cost "
                f"{value.get('observed_average_purchase_cost')}, observed gross margin "
                f"{value.get('observed_gross_margin_percent')}%. "
                f"{value.get('note', 'No recommendation was inferred.')}"
            )
            continue
        source = value.get("source")
        displayed = [
            f"{key.replace('_', ' ')}: {item}"
            for key, item in value.items()
            if key not in {"source", "records"}
            and not isinstance(item, (dict, list))
        ]
        lines.append(
            f"{source}: " + "; ".join(displayed)
            if source
            else "; ".join(displayed)
        )
    return "\n".join(lines) if lines else "The selected tool returned no business records."


class GnaniMCPClient:
    """Lazily started, serialized MCP client used by the existing FastAPI app."""

    def __init__(self) -> None:
        self._mcp = VyapaarMCPClient(project_root=PROJECT_ROOT)
        self._client = None
        self._tools: dict[str, Any] | None = None
        self._lock = self._mcp._lock
        self._closed = False
        self._orchestrator = GnaniOrchestrationService(
            resolver=self._resolve_tool_name,
            caller=lambda name, arguments: self._call_tool(name, arguments),
            formatter=_format_tool_result,
            action_policy=ConsequentialActionPolicy(),
        )

    async def _connect(self) -> dict[str, Any]:
        if self._closed:
            raise GnaniMCPError("Gnani MCP client is shutting down.")
        python = _python_executable()
        if not python.is_file():
            raise GnaniMCPError("The configured MCP Python interpreter was not found.")
        self._mcp.set_python_executable(python)
        try:
            tools = await self._mcp.connect()
        except MCPConnectionError as exc:
            raise GnaniMCPError("The MCP server is unavailable or tool discovery failed.") from exc
        except MCPDiscoveryError as exc:
            raise GnaniMCPError("MCP tool discovery failed.") from exc
        self._tools = tools
        return tools

    async def start(self) -> dict[str, Any]:
        """Start the application-owned MCP session and discover tools once."""
        if self._closed:
            raise GnaniMCPError("Gnani MCP client is shutting down.")
        return await self._connect()

    def discovered_tools(self) -> dict[str, Any]:
        """Return a snapshot of tools discovered by the application MCP session."""
        if self._tools is None:
            return {}
        return dict(self._tools)

    async def _resolve_tool_name(self, capability: str, agent: str) -> str:
        try:
            await self._mcp.connect()
            tool = self._mcp.resolve_tool(capability, agent)
            return tool.name
        except (MCPConnectionError, MCPDiscoveryError, MCPToolNotFoundError) as exc:
            raise GnaniMCPError(
                f"The MCP server did not provide a safe tool for capability '{capability}'."
            ) from exc

    async def _call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
    ) -> Any:
        try:
            return await self._mcp.call_resolved_tool(name, arguments)
        except MCPToolArgumentError as exc:
            raise ToolArgumentError(str(exc)) from exc
        except MCPReadOnlyViolationError as exc:
            raise GnaniMCPError(str(exc)) from exc
        except MCPToolNotFoundError as exc:
            raise GnaniMCPError(str(exc)) from exc
        except MCPToolExecutionError as exc:
            message = str(exc)
            if "SQLite database not found" in message:
                raise MCPSourceUnavailableError("sqlite.ledger_entries") from exc
            if "Ledger workbook not found" in message:
                raise MCPSourceUnavailableError("excel.data/ledger.xlsx#Ledger") from exc
            raise GnaniMCPError("The selected MCP tool could not complete the request.") from exc
        except MCPConnectionError as exc:
            raise GnaniMCPError(
                "The MCP server disconnected and could not be reached again."
            ) from exc

    async def handle_message(
        self,
        message: str,
        owner: OwnerIdentity | None = None,
        approval: ApprovalDecision | None = None,
        language_code: str | None = None,
        today: date | None = None,
    ) -> dict[str, Any]:
        if not isinstance(message, str) or not message.strip():
            return {
                "status": "clarification",
                "agent": "Gnani Orchestrator",
                "response": "Please enter a business question.",
                "tool": None,
                "sources": [],
            }
        try:
            return await self._orchestrator.execute(
                message=message,
                today=today,
                language_code=language_code,
                owner=owner,
                approval=approval,
            )
        except CustomerAmbiguityError:
            raise
        except ToolArgumentError:
            raise
        except MCPToolArgumentError as exc:
            raise ToolArgumentError(str(exc)) from exc
        except MCPSourceUnavailableError:
            raise
        except GnaniMCPError:
            raise
        except (MCPConnectionError, MCPDiscoveryError) as exc:
            raise GnaniMCPError("The MCP server is unavailable or discovery failed.") from exc
        except Exception as exc:
            LOGGER.warning("Gnani orchestration failed (%s)", type(exc).__name__)
            raise GnaniMCPError("The MCP request could not be completed.") from exc

    async def close(self) -> None:
        await self._mcp.close()
        self._closed = True
        self._tools = None
