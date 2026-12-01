"""Dedicated, policy-controlled STDIO client for the Vyapaar AI MCP server."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StdioTransport


LOGGER = logging.getLogger(__name__)


class MCPClientError(RuntimeError):
    """Base exception for safe MCP client failures."""


class MCPConnectionError(MCPClientError):
    """The local MCP server could not be started or reached."""


class MCPDiscoveryError(MCPClientError):
    """Tool discovery failed or returned unusable metadata."""


class MCPToolNotFoundError(MCPClientError):
    """No discovered tool can safely satisfy a capability."""


class MCPToolArgumentError(MCPClientError):
    """Arguments do not match the discovered tool schema."""


class MCPToolExecutionError(MCPClientError):
    """The MCP tool could not complete or returned a tool-level error."""


class MCPReadOnlyViolationError(MCPClientError):
    """A discovered tool is not safely read-only for this orchestration client."""


class MCPSourceUnavailableError(MCPClientError):
    """A configured SQLite or Excel source could not be opened."""

    def __init__(self, source: str) -> None:
        self.source = source
        super().__init__(f"The configured business data source is unavailable: {source}.")


class MCPCustomerAmbiguityError(MCPClientError):
    """A Ledger customer query matches more than one exact candidate."""

    def __init__(self, candidates: list[str], source: str | None = None) -> None:
        self.candidates = candidates
        self.source = source
        super().__init__("Customer name is ambiguous.")


@dataclass(frozen=True)
class DiscoveredTool:
    name: str
    description: str
    title: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    annotations: dict[str, Any]
    meta: dict[str, Any]

    def read_only_hint(self) -> bool | None:
        for container in (self.annotations, self.meta):
            if not isinstance(container, dict):
                continue
            for key in ("readOnlyHint", "read_only_hint"):
                if key in container:
                    value = container[key]
                    if isinstance(value, bool):
                        return value
        return None

    def tags(self) -> set[str]:
        values: set[str] = set()

        def visit(container: Any) -> None:
            if isinstance(container, dict):
                for key, raw in container.items():
                    if key.casefold() in {"tag", "tags", "capability", "capabilities"}:
                        if isinstance(raw, (list, tuple, set)):
                            values.update(str(item).casefold() for item in raw)
                        elif isinstance(raw, str):
                            values.add(raw.casefold())
                    visit(raw)
            elif isinstance(container, (list, tuple, set)):
                for item in container:
                    visit(item)
        visit(self.meta)
        return values

    def side_effects(self) -> set[str]:
        values: set[str] = set()

        def visit(container: Any) -> None:
            if isinstance(container, dict):
                for key, raw in container.items():
                    if key.casefold() in {"side_effect", "side_effects"}:
                        if isinstance(raw, (list, tuple, set)):
                            values.update(str(item).casefold() for item in raw)
                        elif isinstance(raw, str):
                            values.add(raw.casefold())
                        elif raw is False:
                            values.add("none")
                        else:
                            values.add("unknown")
                    visit(raw)
            elif isinstance(container, (list, tuple, set)):
                for item in container:
                    visit(item)

        visit(self.meta)
        return values

    def capabilities(self) -> set[str]:
        values: set[str] = set()

        def visit(container: Any) -> None:
            if isinstance(container, dict):
                for key, raw in container.items():
                    if key.casefold() in {"capability", "capabilities"}:
                        if isinstance(raw, (list, tuple, set)):
                            values.update(
                                str(item).casefold().replace("-", "_").replace(" ", "_")
                                for item in raw
                            )
                        elif isinstance(raw, str):
                            values.add(
                                raw.casefold().replace("-", "_").replace(" ", "_")
                            )
                    visit(raw)
            elif isinstance(container, (list, tuple, set)):
                for item in container:
                    visit(item)

        visit(self.meta)
        return values


@dataclass(frozen=True)
class MCPToolPolicy:
    """Conservative policy for tools discovered from the existing local server."""

    mutation_name_patterns: tuple[str, ...] = (
        r"^(post|put|patch|edit|update|delete|remove|write|execute|create|insert)",
        r"(ledger[_-]?write|record[_-]?transaction|place[_-]?order|send[_-]?email)",
        r"(call_customer|call_supplier|make[_-]?payment|verify[_-]?payment)",
    )
    mutation_description_terms: tuple[str, ...] = (
        "create or persist",
        "persist",
        "post ",
        "post a",
        "write ",
        "writes ",
        "edit ",
        "delete ",
        "remove ",
        "execute ",
        "send email",
        "place order",
        "make payment",
        "record transaction",
        "update ledger",
        "change ledger",
    )

    def is_read_only(self, tool: DiscoveredTool) -> bool:
        hint = tool.read_only_hint()
        if hint is False:
            return False

        tags = {
            tag.replace("-", "_").replace(" ", "_")
            for tag in tool.tags()
        }
        if tags.intersection(
            {"mutation", "side_effect", "write", "execute", "consequential"}
        ):
            return False

        effects = tool.side_effects()
        if effects and not effects.issubset(
            {"none", "read_only", "readonly", "no", "false"}
        ):
            return False

        name = tool.name.casefold().replace("-", "_")
        description = tool.description.casefold()
        if any(re.search(pattern, name) for pattern in self.mutation_name_patterns):
            return False
        if any(term in description for term in self.mutation_description_terms):
            return False

        return hint is True or bool(
            tags.intersection({"read_only", "readonly", "safe_read"})
        )

    def allows_for_agent(self, tool: DiscoveredTool, agent: str) -> bool:
        if not self.is_read_only(tool):
            return False

        normalized_agent = agent.casefold()
        haystack = f"{tool.name} {tool.description} {' '.join(sorted(tool.tags()))}".casefold()
        if "gnani" in normalized_agent:
            return bool(
                re.search(r"\b(health|inventory|stock|read|source|availability)\b", haystack)
            )

        domain_terms = {
            "pricing agent": ("pricing", "price", "margin", "cost", "product"),
            "supplier agent": ("supplier", "vendor", "purchase", "procure", "inventory", "stock"),
            "growth agent": ("growth", "sales", "revenue", "expense", "invoice", "metrics", "receivable"),
            "collections agent": ("collection", "overdue", "receivable", "pending", "payment"),
            "ledger agent": (
                "ledger",
                "transaction",
                "customer",
                "balance",
                "anomal",
                "search",
                "summary",
            ),
        }
        terms = domain_terms.get(normalized_agent, ())
        return any(term in haystack for term in terms)


class VyapaarMCPClient:
    """Owns STDIO connection, tool discovery, validation and safe read-only calls."""

    def __init__(
        self,
        project_root: Path | str | None = None,
        timeout_seconds: float = 15.0,
        discovery_timeout_seconds: float = 15.0,
    ) -> None:
        self.project_root = (
            Path(project_root).resolve()
            if project_root is not None
            else Path(__file__).resolve().parent
        )
        self.timeout_seconds = timeout_seconds
        self.discovery_timeout_seconds = discovery_timeout_seconds
        self.server_path = self.project_root / "mcp_server" / "server.py"
        self._client: Client | None = None
        self._tools: dict[str, DiscoveredTool] = {}
        self._resolved_names: set[str] = set()
        self._lock = asyncio.Lock()
        self._closed = False
        self.policy = MCPToolPolicy()
        self._python_override: Path | None = None

    def set_python_executable(self, python: Path | str) -> None:
        self._python_override = Path(python).expanduser().resolve()

    def _python_executable(self) -> Path:
        if self._python_override is not None:
            return self._python_override
        configured = os.environ.get("VYAPAAR_MCP_PYTHON", "").strip()
        if configured:
            return Path(configured).expanduser().resolve()
        if os.name == "nt":
            local = self.project_root / "mcp_server" / ".venv" / "Scripts" / "python.exe"
        else:
            local = self.project_root / "mcp_server" / ".venv" / "bin" / "python"
        return local if local.is_file() else Path(sys.executable).resolve()

    def _child_environment(self) -> dict[str, str]:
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
        environment = {key: os.environ[key] for key in allowed if key in os.environ}
        environment.setdefault("VYAPAAR_DB_PATH", str(self.project_root / "sme_data.db"))
        environment.setdefault(
            "VYAPAAR_LEDGER_XLSX",
            str(self.project_root / "data" / "ledger.xlsx"),
        )
        return environment

    async def connect(self) -> dict[str, DiscoveredTool]:
        if self._closed:
            raise MCPConnectionError("The MCP client is closed.")

        async with self._lock:
            if self._client is not None:
                return dict(self._tools)

            python = self._python_executable()
            if not python.is_file():
                raise MCPConnectionError("The configured MCP Python interpreter was not found.")
            if not self.server_path.is_file():
                raise MCPConnectionError("The MCP server entry point was not found.")

            transport = StdioTransport(
                command=str(python),
                args=[str(self.server_path)],
                env=self._child_environment(),
                cwd=str(self.project_root),
                keep_alive=True,
            )
            client = Client(transport, timeout=self.discovery_timeout_seconds)
            try:
                await asyncio.wait_for(
                    client.__aenter__(),
                    timeout=self.discovery_timeout_seconds,
                )
                discovered = await asyncio.wait_for(
                    client.list_tools(),
                    timeout=self.discovery_timeout_seconds,
                )
            except asyncio.TimeoutError as exc:
                try:
                    await client.__aexit__(None, None, None)
                except Exception:
                    pass
                LOGGER.warning("MCP connection timed out")
                raise MCPConnectionError("Timed out while starting or discovering the MCP server.") from exc
            except Exception as exc:
                try:
                    await client.__aexit__(type(exc), exc, exc.__traceback__)
                except Exception:
                    pass
                LOGGER.warning("MCP connection failed (%s)", type(exc).__name__)
                raise MCPConnectionError("The MCP server is unavailable or discovery failed.") from exc

            tools: dict[str, DiscoveredTool] = {}
            for raw_tool in discovered:
                name = str(getattr(raw_tool, "name", "")).strip()
                if not name:
                    continue
                input_schema = (
                    getattr(raw_tool, "input_schema", None)
                    or getattr(raw_tool, "inputSchema", None)
                    or {"type": "object", "properties": {}, "additionalProperties": False}
                )
                output_schema = (
                    getattr(raw_tool, "output_schema", None)
                    or getattr(raw_tool, "outputSchema", None)
                    or {"type": "object", "additionalProperties": True}
                )
                if not isinstance(input_schema, dict):
                    raise MCPDiscoveryError("MCP tool discovery returned an invalid input schema.")
                if not isinstance(output_schema, dict):
                    raise MCPDiscoveryError("MCP tool discovery returned an invalid output schema.")

                annotations = getattr(raw_tool, "annotations", None)
                if hasattr(annotations, "model_dump"):
                    annotations = annotations.model_dump(exclude_none=True)
                elif not isinstance(annotations, dict):
                    annotations = {}

                meta = getattr(raw_tool, "meta", None)
                if not isinstance(meta, dict):
                    meta = {}

                tools[name] = DiscoveredTool(
                    name=name,
                    description=str(getattr(raw_tool, "description", "") or ""),
                    title=str(getattr(raw_tool, "title", "") or name),
                    input_schema=input_schema,
                    output_schema=output_schema,
                    annotations=annotations,
                    meta=meta,
                )

            if not tools:
                LOGGER.warning("MCP discovery returned no tools")
                raise MCPDiscoveryError("The MCP server returned no discoverable tools.")

            self._client = client
            self._tools = tools
            LOGGER.info("MCP discovery completed (%d tools)", len(tools))
            return dict(tools)

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            if self._client is not None:
                client = self._client
                self._client = None
                self._tools = {}
                self._resolved_names = set()
                try:
                    await client.__aexit__(None, None, None)
                except Exception as exc:
                    LOGGER.warning("MCP shutdown failed (%s)", type(exc).__name__)

    def get_tools(self) -> dict[str, DiscoveredTool]:
        return dict(self._tools)

    def resolve_tool(self, capability: str, agent: str = "Gnani Orchestrator") -> DiscoveredTool:
        capability_key = capability.strip().casefold().replace("-", "_").replace(" ", "_")

        # Prefer capability metadata published by the MCP server. This avoids
        # coupling routing to tool names or descriptions.
        candidates = [
            tool
            for tool in self._tools.values()
            if self.policy.is_read_only(tool)
            and self.policy.allows_for_agent(tool, agent)
        ]
        metadata_matches = [
            tool
            for tool in candidates
            if capability_key in tool.capabilities()
        ]
        if metadata_matches:
            metadata_matches.sort(key=lambda tool: tool.name)
            resolved = metadata_matches[0]
            self._resolved_names.add(resolved.name)
            return resolved

        definitions: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
            "health": (("health", "availability"), ("source", "read")),
            "inventory": (("inventory", "stock"), ("inventory", "stock")),
            "low_stock": (("stock", "inventory"), ("low", "reorder", "out")),
            "pricing": (("pricing", "product", "margin", "cost"), ("price", "margin", "cost", "product")),
            "supplier": (("supplier", "vendor"), ("supplier", "vendor", "purchase", "procure")),
            "growth": (("growth", "metrics", "sales", "revenue"), ("growth", "metrics", "sales", "revenue")),
            "collections": (("collection", "overdue", "receivable", "pending"), ("overdue", "collection", "receivable", "pending")),
            "ledger_summary": (("ledger",), ("summary", "overview", "separate", "source")),
            "ledger_list": (("ledger",), ("list", "transaction", "entries")),
            "ledger_transactions": (("ledger",), ("transaction", "entries", "history")),
            "ledger_customer": (("customer",), ("ledger", "history", "customer")),
            "ledger_balance": (("ledger", "balance"), ("balance", "net")),
            "ledger_search": (("search",), ("ledger", "search", "customer", "type", "notes")),
            "ledger_anomalies": (("ledger", "anomal"), ("anomal", "inconsisten", "mismatch", "duplicate")),
            "ledger_draft": (("ledger",), ("draft", "validate", "prepare")),
        }
        required, preferred = definitions.get(
            capability_key,
            ((capability_key,), (capability_key,)),
        )

        candidates = [
            tool
            for tool in self._tools.values()
            if self.policy.is_read_only(tool)
            and self.policy.allows_for_agent(tool, agent)
        ]
        scored: list[tuple[int, DiscoveredTool]] = []
        for tool in candidates:
            haystack = f"{tool.name} {tool.description} {' '.join(sorted(tool.tags()))}".casefold()
            score = 0
            required_satisfied = True
            for group in (required,):
                if not any(term in haystack for term in group):
                    required_satisfied = False
                    break
                score += 3
            if not required_satisfied:
                continue
            score += sum(2 for term in preferred if term in haystack)
            scored.append((score, tool))

        if not scored:
            raise MCPToolNotFoundError(
                f"No safe discovered tool is available for capability '{capability}'."
            )
        scored.sort(key=lambda item: (-item[0], item[1].name))
        resolved = scored[0][1]
        self._resolved_names.add(resolved.name)
        return resolved

    def validate_tool_arguments(
        self,
        tool: DiscoveredTool,
        arguments: dict[str, Any],
    ) -> None:
        schema = tool.input_schema
        if not isinstance(schema, dict) or schema.get("type") not in (None, "object"):
            raise MCPDiscoveryError("MCP tool discovery returned an invalid input schema.")

        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            raise MCPDiscoveryError("MCP tool discovery returned an invalid input schema.")

        required = schema.get("required", [])
        if not isinstance(required, list):
            raise MCPDiscoveryError("MCP tool discovery returned an invalid required field.")
        for key in required:
            if key not in arguments:
                raise MCPToolArgumentError(f"Missing required argument: {key}.")

        if schema.get("additionalProperties") is False:
            extras = set(arguments) - set(properties)
            if extras:
                raise MCPToolArgumentError(
                    f"Unexpected argument: {sorted(extras)[0]}."
                )

        for key, value in arguments.items():
            if key not in properties:
                continue
            property_schema = properties[key]
            if isinstance(property_schema, dict):
                self._validate_schema_value(value, property_schema, key)

    def _validate_schema_value(
        self,
        value: Any,
        schema: dict[str, Any],
        location: str,
    ) -> None:
        if "anyOf" in schema and isinstance(schema["anyOf"], list):
            for candidate in schema["anyOf"]:
                if not isinstance(candidate, dict):
                    continue
                try:
                    self._validate_schema_value(value, candidate, location)
                    break
                except MCPToolArgumentError:
                    continue
            else:
                raise MCPToolArgumentError(f"{location} does not match the accepted types.")
            return

        if "oneOf" in schema and isinstance(schema["oneOf"], list):
            matches = 0
            for candidate in schema["oneOf"]:
                if not isinstance(candidate, dict):
                    continue
                try:
                    self._validate_schema_value(value, candidate, location)
                    matches += 1
                except MCPToolArgumentError:
                    pass
            if matches != 1:
                raise MCPToolArgumentError(f"{location} does not match exactly one accepted type.")
            return

        if "enum" in schema and value not in schema["enum"]:
            raise MCPToolArgumentError(f"{location} is not an allowed value.")
        if "const" in schema and value != schema["const"]:
            raise MCPToolArgumentError(f"{location} has an unexpected value.")

        expected = schema.get("type")
        type_matches = {
            "string": lambda item: isinstance(item, str),
            "integer": lambda item: isinstance(item, int) and not isinstance(item, bool),
            "number": lambda item: isinstance(item, (int, float)) and not isinstance(item, bool),
            "boolean": lambda item: isinstance(item, bool),
            "object": lambda item: isinstance(item, dict),
            "array": lambda item: isinstance(item, list),
            "null": lambda item: item is None,
        }
        if expected in type_matches and not type_matches[expected](value):
            raise MCPToolArgumentError(f"{location} must be {expected}.")

        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                raise MCPToolArgumentError(f"{location} is below the allowed minimum.")
            if "maximum" in schema and value > schema["maximum"]:
                raise MCPToolArgumentError(f"{location} exceeds the allowed maximum.")

        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                raise MCPToolArgumentError(f"{location} is too short.")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                raise MCPToolArgumentError(f"{location} is too long.")
            if "pattern" in schema:
                try:
                    pattern_matches = re.search(str(schema["pattern"]), value)
                except re.error:
                    pattern_matches = False
                if pattern_matches is None:
                    raise MCPToolArgumentError(f"{location} has an invalid format.")

        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                raise MCPToolArgumentError(f"{location} has too few items.")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                raise MCPToolArgumentError(f"{location} has too many items.")
            item_schema = schema.get("items")
            if isinstance(item_schema, dict):
                for index, item in enumerate(value):
                    self._validate_schema_value(item, item_schema, f"{location}[{index}]")

        if isinstance(value, dict):
            if schema.get("additionalProperties") is False:
                properties = schema.get("properties", {})
                if isinstance(properties, dict):
                    extras = set(value) - set(properties)
                    if extras:
                        raise MCPToolArgumentError(
                            f"{location}.{sorted(extras)[0]} is unexpected."
                        )
            properties = schema.get("properties", {})
            if isinstance(properties, dict):
                for key, item in value.items():
                    if key in properties and isinstance(properties[key], dict):
                        self._validate_schema_value(
                            item,
                            properties[key],
                            f"{location}.{key}",
                        )

    async def call_resolved_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        agent: str | None = None,
    ) -> Any:
        await self.connect()
        tool = self._tools.get(name)
        if tool is None:
            raise MCPToolNotFoundError("The MCP server did not advertise the requested tool.")
        if name not in self._resolved_names:
            raise MCPToolNotFoundError(
                "The tool was not resolved through an approved capability."
            )
        if not self.policy.is_read_only(tool):
            raise MCPReadOnlyViolationError(
                "The discovered tool is not read-only."
            )
        if agent is not None and not self.policy.allows_for_agent(tool, agent):
            raise MCPReadOnlyViolationError(
                "The discovered tool is not allowed for this agent."
            )
        self.validate_tool_arguments(tool, arguments)

        return await self._call_with_reconnect(tool.name, arguments, agent)

    async def call_capability(
        self,
        capability: str,
        arguments: dict[str, Any],
        agent: str = "Gnani Orchestrator",
    ) -> Any:
        await self.connect()
        tool = self.resolve_tool(capability, agent)
        return await self.call_resolved_tool(tool.name, arguments, agent)

    async def _call_with_reconnect(
        self,
        name: str,
        arguments: dict[str, Any],
        agent: str | None = None,
    ) -> Any:
        if self._client is None:
            raise MCPConnectionError("The MCP client is unavailable.")

        try:
            result = await asyncio.wait_for(
                self._client.call_tool(
                    name,
                    arguments,
                    timeout=self.timeout_seconds,
                    raise_on_error=False,
                ),
                timeout=self.timeout_seconds + 2,
            )
        except asyncio.TimeoutError as exc:
            LOGGER.warning("MCP tool timed out (%s)", name)
            raise MCPToolExecutionError("The selected MCP tool timed out.") from exc
        except Exception as exc:
            LOGGER.warning(
                "MCP tool call failed; attempting one reconnect (%s)",
                type(exc).__name__,
            )
            await self._reset_connection()
            try:
                await self.connect()
                if self._client is None:
                    raise MCPConnectionError("The MCP client is unavailable after reconnect.")
                tool = self._tools.get(name)
                if tool is None:
                    raise MCPConnectionError(
                        "The MCP server disconnected and no longer advertises the resolved tool."
                    )
                if not self.policy.is_read_only(tool):
                    raise MCPReadOnlyViolationError(
                        "The resolved tool is no longer read-only."
                    )
                if agent is not None and not self.policy.allows_for_agent(tool, agent):
                    raise MCPReadOnlyViolationError(
                        "The resolved tool is no longer allowed for this agent."
                    )
                self._resolved_names.add(name)
                result = await asyncio.wait_for(
                    self._client.call_tool(
                        name,
                        arguments,
                        timeout=self.timeout_seconds,
                        raise_on_error=False,
                    ),
                    timeout=self.timeout_seconds + 2,
                )
            except asyncio.TimeoutError as exc:
                LOGGER.warning("MCP tool timed out after reconnect (%s)", name)
                raise MCPToolExecutionError(
                    "The selected MCP tool timed out after reconnect."
                ) from exc
            except Exception as reconnect_exc:
                LOGGER.warning(
                    "MCP reconnect or retry failed (%s)",
                    type(reconnect_exc).__name__,
                )
                raise MCPConnectionError(
                    "The MCP server disconnected and could not be reached again."
                ) from reconnect_exc

        if getattr(result, "isError", False) or getattr(result, "is_error", False):
            text = self._extract_error_text(result)
            LOGGER.warning("MCP tool returned an error (%s)", name)
            raise MCPToolExecutionError(text or "The MCP tool returned an execution error.")

        return self._extract_structured_data(result)

    async def _reset_connection(self) -> None:
        async with self._lock:
            if self._client is not None:
                client = self._client
                self._client = None
                self._tools = {}
                self._resolved_names = set()
                try:
                    await client.__aexit__(None, None, None)
                except Exception as exc:
                    LOGGER.warning("MCP connection cleanup failed (%s)", type(exc).__name__)

    def _extract_error_text(self, result: Any) -> str:
        text_blocks: list[str] = []
        for item in getattr(result, "content", None) or []:
            item_type = getattr(item, "type", None)
            text = getattr(item, "text", None)
            if item_type == "text" and isinstance(text, str):
                text_blocks.append(text)
        return self._sanitize_error_text("\n".join(text_blocks))

    def _sanitize_error_text(self, text: str) -> str:
        secret_names = (
            "VOICE_API_KEY",
            "BOLNA_API_KEY",
            "API_KEY",
            "GEMINI_API_KEY",
            "SARVAM_API_KEY",
            "DRONAHQ_API_KEY",
            "DRONAHQ_WEBHOOK_URL",
            "NVIDIA_API_KEY",
            "GNANI_API_KEY",
            "LEDGER_SECRET",
        )
        sanitized = text
        for name in secret_names:
            value = os.environ.get(name, "").strip()
            if value:
                sanitized = sanitized.replace(value, "[REDACTED]")
        sanitized = re.sub(
            r"(?i)(authorization|bearer|api[_-]?key|token)\s*[:=]\s*[^\s,;]+",
            r"\1=[REDACTED]",
            sanitized,
        )
        return sanitized

    def _extract_structured_data(self, result: Any) -> Any:
        structured = getattr(result, "structured_content", None)
        if structured is None:
            structured = getattr(result, "structuredContent", None)
        if structured is not None:
            return structured

        text_blocks: list[str] = []
        for item in getattr(result, "content", None) or []:
            item_type = getattr(item, "type", None)
            text = getattr(item, "text", None)
            if item_type == "text" and isinstance(text, str):
                text_blocks.append(text)
        if len(text_blocks) == 1:
            try:
                return json.loads(text_blocks[0])
            except json.JSONDecodeError:
                return {"text": text_blocks[0]}
        if text_blocks:
            return {"text": "\n".join(text_blocks)}
        return {}
