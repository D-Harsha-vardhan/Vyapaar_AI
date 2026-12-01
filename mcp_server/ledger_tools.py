"""Read-only ledger MCP tool implementations."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Literal

from ledger_sources import (
    BALANCE_EFFECTS,
    LedgerRecord,
    compare_source_signatures,
    load_ledger_records,
    normalize_date,
    read_excel_customer_balances,
    source_anomalies,
    source_summary,
    validate_source,
)


MAX_PAGE_SIZE = 200
MAX_OFFSET = 1_000_000


class AmbiguousCustomerError(ValueError):
    def __init__(self, candidates: list[str]) -> None:
        self.candidates = candidates
        super().__init__("The customer query has multiple possible matches.")


def validate_pagination(limit: int, offset: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError(f"limit must be between 1 and {MAX_PAGE_SIZE}.")
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= MAX_OFFSET:
        raise ValueError(f"offset must be between 0 and {MAX_OFFSET}.")


def validate_date_range(start_date: str | None, end_date: str | None) -> tuple[str | None, str | None]:
    parsed: list[str | None] = []
    for label, value in (("start_date", start_date), ("end_date", end_date)):
        if value is None or value == "":
            parsed.append(None)
            continue
        if not isinstance(value, str):
            raise ValueError(f"{label} must use YYYY-MM-DD format.")
        try:
            parsed.append(datetime.strptime(value, "%Y-%m-%d").date().isoformat())
        except ValueError as exc:
            raise ValueError(f"{label} must use YYYY-MM-DD format.") from exc
    start, end = parsed
    if start and end and start > end:
        raise ValueError("start_date must be on or before end_date.")
    return start, end


def _filter_date_range(
    records: list[LedgerRecord],
    start_date: str | None,
    end_date: str | None,
) -> tuple[list[LedgerRecord], int]:
    start, end = validate_date_range(start_date, end_date)
    if not start and not end:
        return records, 0
    selected: list[LedgerRecord] = []
    excluded_undated = 0
    for record in records:
        if record.transaction_date is None:
            excluded_undated += 1
            continue
        if start and record.transaction_date < start:
            continue
        if end and record.transaction_date > end:
            continue
        selected.append(record)
    return selected, excluded_undated


def _page(records: list[LedgerRecord], limit: int, offset: int) -> dict[str, object]:
    validate_pagination(limit, offset)
    return {
        "records": [record.as_dict() for record in records[offset : offset + limit]],
        "total": len(records),
        "limit": limit,
        "offset": offset,
        "has_more": offset + limit < len(records),
    }


def _find_customer_records(records: list[LedgerRecord], customer: str) -> list[LedgerRecord]:
    query = customer.strip().casefold()
    if not query:
        raise ValueError("customer is required.")
    matching = [record for record in records if record.customer_name.casefold() == query]
    if not matching:
        partial = sorted(
            {record.customer_name for record in records if query in record.customer_name.casefold()}
        )
        if partial:
            raise AmbiguousCustomerError(partial[:10])
        return []
    return matching


def list_ledger_entries(
    source: Literal["sqlite", "excel"],
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    selected = validate_source(source)
    records, undated = _filter_date_range(
        load_ledger_records(selected), start_date, end_date
    )
    result = _page(records, limit, offset)
    return {
        "source": "sqlite.ledger_entries" if selected == "sqlite" else "excel.data/ledger.xlsx#Ledger",
        **result,
        "undated_records_excluded_by_date_filter": undated,
    }


def get_customer_ledger(
    customer: str,
    source: Literal["sqlite", "excel"],
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    selected = validate_source(source)
    source_label = "sqlite.ledger_entries" if selected == "sqlite" else "excel.data/ledger.xlsx#Ledger"
    try:
        records = _find_customer_records(load_ledger_records(selected), customer)
    except AmbiguousCustomerError as exc:
        return {
            "source": source_label,
            "customer_query": customer.strip(),
            "status": "ambiguous",
            "candidates": exc.candidates,
        }
    records, undated = _filter_date_range(records, start_date, end_date)
    result = _page(records, limit, offset)
    return {
        "source": source_label,
        "customer_query": customer.strip(),
        **result,
        "undated_records_excluded_by_date_filter": undated,
    }


def get_ledger_transactions(
    source: Literal["sqlite", "excel"],
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    return list_ledger_entries(source, start_date, end_date, limit, offset)


def get_ledger_balance(
    customer: str,
    source: Literal["sqlite", "excel"],
) -> dict[str, object]:
    selected = validate_source(source)
    source_label = "sqlite.ledger_entries" if selected == "sqlite" else "excel.data/ledger.xlsx#Ledger"
    try:
        records = _find_customer_records(load_ledger_records(selected), customer)
    except AmbiguousCustomerError as exc:
        return {
            "source": source_label,
            "customer_query": customer.strip(),
            "status": "ambiguous",
            "candidates": exc.candidates,
        }
    if not records:
        return {
            "source": source_label,
            "customer_query": customer.strip(),
            "status": "no_history",
            "history_completeness": "unknown",
            "absolute_balance_verified": False,
            "net_balance_change": 0.0,
            "recorded_latest_balance": None,
            "authoritative_balance": None,
        }

    net_change = 0.0
    unknown_effects: list[str] = []
    for record in records:
        if record.transaction_type not in BALANCE_EFFECTS:
            unknown_effects.append(record.record_id)
            continue
        if record.amount is None or record.amount < 0 or (
            record.transaction_type != "payment_missed" and record.amount == 0
        ):
            unknown_effects.append(record.record_id)
            continue
        net_change += record.amount * BALANCE_EFFECTS[record.transaction_type]

    anomalies = source_anomalies(
        records,
        selected,
        read_excel_customer_balances() if selected == "excel" else None,
    )
    customer_key = customer.strip().casefold()
    customer_anomalies = [
        anomaly
        for anomaly in anomalies["anomalies"]
        if str(anomaly.get("customer_name", "")).casefold() == customer_key
        or anomaly.get("record_id") in {record.record_id for record in records}
    ]
    latest = records[-1]
    sequence_consistent = not any(
        item["type"] == "stored_balance_mismatch" for item in customer_anomalies
    )
    return {
        "source": source_label,
        "customer_query": customer.strip(),
        "status": "available" if not unknown_effects else "partial",
        "record_count": len(records),
        "history_completeness": "unknown",
        "opening_balance": None,
        "opening_balance_reason": "No verified opening balance is stored in this source.",
        "net_balance_change_since_first_record": round(net_change, 2),
        "recorded_latest_balance": latest.recorded_balance,
        "recorded_balance_sequence_consistent": sequence_consistent,
        "absolute_balance_verified": False,
        "authoritative_balance": None,
        "unknown_or_invalid_effect_record_ids": unknown_effects,
        "anomalies": customer_anomalies,
        "balance_effect_rules": {
            "credit_given": "increases customer receivable balance",
            "payment_received": "decreases customer receivable balance",
            "payment_missed": "no balance change",
        },
        "accounting_classification": "not provided; no verified debit/credit mapping exists",
    }


def search_ledger_entries(
    query: str,
    source: Literal["sqlite", "excel"],
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, object]:
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query must not be empty.")
    selected = validate_source(source)
    records, undated = _filter_date_range(
        load_ledger_records(selected), start_date, end_date
    )
    needle = query.strip().casefold()
    matching = [
        record
        for record in records
        if needle in record.customer_name.casefold()
        or needle in record.transaction_type
        or needle in record.notes.casefold()
        or needle in record.record_id.casefold()
    ]
    result = _page(matching, limit, offset)
    return {
        "source": "sqlite.ledger_entries" if selected == "sqlite" else "excel.data/ledger.xlsx#Ledger",
        "query": query.strip(),
        **result,
        "undated_records_excluded_by_date_filter": undated,
    }


def prepare_ledger_entry(
    customer: str,
    transaction_type: Literal["credit_given", "payment_received", "payment_missed"],
    amount: float,
    transaction_date: str,
    notes: str = "",
) -> dict[str, object]:
    if not isinstance(customer, str) or not customer.strip():
        raise ValueError("customer must not be empty.")
    if transaction_type not in BALANCE_EFFECTS:
        raise ValueError("transaction_type must be a documented ledger transaction type.")
    if isinstance(amount, bool) or not isinstance(amount, (int, float)) or amount <= 0:
        raise ValueError("amount must be a positive number.")
    normalized_date, _ = validate_date_range(transaction_date, transaction_date)
    return {
        "source": "draft-only; not persisted",
        "status": "draft",
        "persisted": False,
        "customer": customer.strip(),
        "transaction_type": transaction_type,
        "amount": round(float(amount), 2),
        "transaction_date": normalized_date,
        "notes": notes.strip(),
        "balance_effect": round(float(amount) * BALANCE_EFFECTS[transaction_type], 2),
        "accounting_classification": "not provided; no verified debit/credit mapping exists",
    }


def get_ledger_summary() -> dict[str, object]:
    from ledger_sources import (
        SOURCE_LABELS,
        compare_source_signatures,
        read_excel_ledger_records,
        source_anomalies,
        source_summary,
    )

    per_source: dict[str, object] = {}
    records_by_source: dict[str, list[LedgerRecord]] = {}
    errors: dict[str, str] = {}
    for source in ("sqlite", "excel"):
        try:
            records = load_ledger_records(source)
            records_by_source[source] = records
            per_source[source] = source_summary(records, source)
        except (FileNotFoundError, ValueError, OSError, sqlite3.Error) as exc:
            errors[source] = str(exc)
            per_source[source] = {
                "source": SOURCE_LABELS[source],
                "available": False,
                "error": str(exc),
            }
    if "excel" in records_by_source:
        try:
            excel_anomalies = source_anomalies(
                records_by_source["excel"],
                "excel",
                read_excel_customer_balances(),
            )
            per_source["excel"]["anomaly_count"] = excel_anomalies["anomaly_count"]
        except (FileNotFoundError, ValueError, OSError) as exc:
            errors["excel_customers"] = str(exc)
    if "sqlite" in records_by_source:
        per_source["sqlite"]["anomaly_count"] = source_anomalies(
            records_by_source["sqlite"], "sqlite"
        )["anomaly_count"]

    comparison = None
    if "sqlite" in records_by_source and "excel" in records_by_source:
        comparison = compare_source_signatures(
            records_by_source["sqlite"], records_by_source["excel"]
        )
    return {
        "source": "sqlite.ledger_entries and excel.data/ledger.xlsx#Ledger (kept separate)",
        "sources": per_source,
        "cross_source_comparison": comparison,
        "errors": errors,
        "records_merged": False,
        "records_synchronized": False,
        "absolute_balances_verified": False,
    }


def get_ledger_anomalies() -> dict[str, object]:
    from ledger_sources import (
        SOURCE_LABELS,
        compare_source_signatures,
        read_excel_customer_balances,
        source_anomalies,
    )

    results: dict[str, object] = {}
    records_by_source: dict[str, list[LedgerRecord]] = {}
    errors: dict[str, str] = {}
    for source in ("sqlite", "excel"):
        try:
            records = load_ledger_records(source)
            records_by_source[source] = records
            balances = read_excel_customer_balances() if source == "excel" else None
            results[source] = source_anomalies(records, source, balances)
        except (FileNotFoundError, ValueError, OSError, sqlite3.Error) as exc:
            errors[source] = str(exc)
            results[source] = {
                "source": SOURCE_LABELS[source],
                "available": False,
                "error": str(exc),
            }
    cross_source = None
    if "sqlite" in records_by_source and "excel" in records_by_source:
        cross_source = compare_source_signatures(
            records_by_source["sqlite"], records_by_source["excel"]
        )
    return {
        "source": "sqlite.ledger_entries and excel.data/ledger.xlsx#Ledger (kept separate)",
        "sources": results,
        "cross_source_comparison": cross_source,
        "errors": errors,
        "records_merged": False,
        "records_synchronized": False,
        "automatic_corrections": False,
    }
