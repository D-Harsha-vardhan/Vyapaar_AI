"""Independent read-only adapters for SQLite and Excel ledger records."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from openpyxl import load_workbook

from data_access import ledger_workbook_path, open_readonly_database, select_rows


LedgerSource = Literal["sqlite", "excel"]
SOURCE_LABELS = {
    "sqlite": "sqlite.ledger_entries",
    "excel": "excel.data/ledger.xlsx#Ledger",
}
BALANCE_EFFECTS = {
    "credit_given": 1,
    "payment_received": -1,
    "payment_missed": 0,
}
BALANCE_TOLERANCE = 0.01


@dataclass(frozen=True)
class LedgerRecord:
    source: str
    record_id: str
    customer_name: str
    transaction_date: str | None
    transaction_type: str
    amount: float | None
    recorded_balance: float | None
    notes: str
    order_index: int

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def validate_source(source: str) -> LedgerSource:
    if source == "sqlite":
        return "sqlite"
    if source == "excel":
        return "excel"
    raise ValueError("source must be either 'sqlite' or 'excel'.")


def normalize_date(value: object) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        try:
            return date.fromisoformat(text[:10]).isoformat()
        except ValueError:
            return None


def _number(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _read_sqlite_records() -> list[LedgerRecord]:
    with open_readonly_database() as connection:
        rows = select_rows(
            connection,
            """
            SELECT id, customer_name, type, amount, balance, notes, created_at
            FROM ledger_entries
            ORDER BY id
            """,
        )
    return [
        LedgerRecord(
            source=SOURCE_LABELS["sqlite"],
            record_id=str(row["id"]),
            customer_name=_text(row["customer_name"]),
            transaction_date=normalize_date(row["created_at"]),
            transaction_type=_text(row["type"]).casefold(),
            amount=_number(row["amount"]),
            recorded_balance=_number(row["balance"]),
            notes=_text(row["notes"]),
            order_index=index,
        )
        for index, row in enumerate(rows)
    ]


def _read_excel_sheet(path: Path, sheet_name: str) -> list[tuple[int, tuple[object, ...]]]:
    if not path.is_file():
        raise FileNotFoundError(f"Ledger workbook not found: {path}")

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet_name not in workbook.sheetnames:
            raise ValueError(f"Required worksheet '{sheet_name}' is missing from {path}.")
        worksheet = workbook[sheet_name]
        rows = worksheet.iter_rows(values_only=True)
        header_row = next(rows, None)
        if header_row is None:
            raise ValueError(f"Worksheet '{sheet_name}' is empty.")
        headers = [_text(value) for value in header_row]
        if len(headers) != len(set(headers)):
            raise ValueError(f"Worksheet '{sheet_name}' contains duplicate column names.")
        result = []
        for row_number, values in enumerate(rows, start=2):
            result.append((row_number, tuple(values)))
        result.insert(0, (1, tuple(headers)))
        return result
    finally:
        workbook.close()


def read_excel_ledger_records(path: Path | None = None) -> list[LedgerRecord]:
    workbook_path = (path or ledger_workbook_path()).resolve()
    rows = _read_excel_sheet(workbook_path, "Ledger")
    headers = list(rows[0][1])
    required = {"Date", "Customer", "Type", "Amount", "Balance", "Notes"}
    missing = required.difference(headers)
    if missing:
        raise ValueError(f"Ledger worksheet is missing required columns: {sorted(missing)}")
    index = {name: headers.index(name) for name in required}

    records: list[LedgerRecord] = []
    for row_number, values in rows[1:]:
        if not any(value is not None and str(value).strip() for value in values):
            continue
        records.append(
            LedgerRecord(
                source=SOURCE_LABELS["excel"],
                record_id=f"row:{row_number}",
                customer_name=_text(values[index["Customer"]]),
                transaction_date=normalize_date(values[index["Date"]]),
                transaction_type=_text(values[index["Type"]]).casefold(),
                amount=_number(values[index["Amount"]]),
                recorded_balance=_number(values[index["Balance"]]),
                notes=_text(values[index["Notes"]]),
                order_index=len(records),
            )
        )
    return records


def read_excel_customer_balances(path: Path | None = None) -> list[dict[str, object]]:
    workbook_path = (path or ledger_workbook_path()).resolve()
    rows = _read_excel_sheet(workbook_path, "Customers")
    headers = list(rows[0][1])
    required = {"Name", "Phone", "Balance"}
    missing = required.difference(headers)
    if missing:
        raise ValueError(f"Customers worksheet is missing required columns: {sorted(missing)}")
    index = {name: headers.index(name) for name in required}

    balances: list[dict[str, object]] = []
    for row_number, values in rows[1:]:
        name = _text(values[index["Name"]])
        if not name:
            continue
        balances.append(
            {
                "source": "excel.data/ledger.xlsx#Customers",
                "record_id": f"row:{row_number}",
                "customer_name": name,
                "phone": _text(values[index["Phone"]]),
                "balance": _number(values[index["Balance"]]),
            }
        )
    return balances


def load_ledger_records(source: str) -> list[LedgerRecord]:
    selected = validate_source(source)
    if selected == "sqlite":
        return _read_sqlite_records()
    return read_excel_ledger_records()


def balance_effect(record: LedgerRecord) -> float | None:
    """Return receivable-balance movement, not an accounting debit/credit."""
    if record.transaction_type not in BALANCE_EFFECTS or record.amount is None:
        return None
    if record.amount < 0:
        return None
    if record.transaction_type != "payment_missed" and record.amount == 0:
        return None
    return record.amount * BALANCE_EFFECTS[record.transaction_type]


def source_summary(records: list[LedgerRecord], source: LedgerSource) -> dict[str, object]:
    by_type: dict[str, dict[str, float | int]] = {}
    for record in records:
        bucket = by_type.setdefault(
            record.transaction_type or "<missing>",
            {"count": 0, "amount_total": 0.0, "balance_effect_total": 0.0},
        )
        bucket["count"] += 1
        if record.amount is not None:
            bucket["amount_total"] += record.amount
        effect = balance_effect(record)
        if effect is not None:
            bucket["balance_effect_total"] += effect
    return {
        "source": SOURCE_LABELS[source],
        "record_count": len(records),
        "transaction_types": by_type,
        "absolute_balance_verified": False,
        "history_completeness": "unknown",
    }


def _signature(record: LedgerRecord, include_date: bool = True) -> tuple[object, ...]:
    base: tuple[object, ...] = (
        record.customer_name.casefold(),
        record.transaction_type,
        round(record.amount, 2) if record.amount is not None else None,
    )
    return base + ((record.transaction_date,) if include_date else ())


def _duplicate_records(records: list[LedgerRecord]) -> list[dict[str, object]]:
    seen: dict[tuple[object, ...], LedgerRecord] = {}
    duplicates: list[dict[str, object]] = []
    for record in records:
        signature = _signature(record)
        if signature in seen:
            duplicates.append(
                {
                    "source": record.source,
                    "record_ids": [seen[signature].record_id, record.record_id],
                    "customer_name": record.customer_name,
                    "transaction_type": record.transaction_type,
                    "amount": record.amount,
                    "date": record.transaction_date,
                    "type": "possible_duplicate",
                    "classification": "possible_duplicate",
                }
            )
        else:
            seen[signature] = record
    return duplicates


def source_anomalies(
    records: list[LedgerRecord],
    source: LedgerSource,
    customer_balances: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    anomalies: list[dict[str, object]] = []
    grouped: dict[str, list[LedgerRecord]] = {}
    for record in records:
        if not record.customer_name:
            anomalies.append(
                {"source": record.source, "record_id": record.record_id, "type": "missing_customer"}
            )
        if record.transaction_type not in BALANCE_EFFECTS:
            anomalies.append(
                {
                    "source": record.source,
                    "record_id": record.record_id,
                    "type": "unknown_transaction_type",
                    "transaction_type": record.transaction_type,
                }
            )
        elif record.amount is None or record.amount < 0 or (
            record.transaction_type != "payment_missed" and record.amount == 0
        ):
            anomalies.append(
                {
                    "source": record.source,
                    "record_id": record.record_id,
                    "type": "invalid_amount",
                }
            )
        if record.transaction_date is None:
            anomalies.append(
                {"source": record.source, "record_id": record.record_id, "type": "invalid_or_missing_date"}
            )
        if record.customer_name:
            grouped.setdefault(record.customer_name.casefold(), []).append(record)

    for customer_key, customer_records in grouped.items():
        previous_balance: float | None = None
        for index, record in enumerate(customer_records):
            effect = balance_effect(record)
            if effect is None:
                previous_balance = record.recorded_balance
                continue
            if index == 0:
                if record.recorded_balance is not None:
                    previous_balance = record.recorded_balance
                else:
                    previous_balance = None
                    anomalies.append(
                        {
                            "source": record.source,
                            "record_id": record.record_id,
                            "type": "missing_recorded_balance",
                            "customer_name": record.customer_name,
                        }
                    )
                continue
            expected = previous_balance + effect if previous_balance is not None else None
            if expected is not None and record.recorded_balance is not None:
                if abs(expected - record.recorded_balance) > BALANCE_TOLERANCE:
                    anomalies.append(
                        {
                            "source": record.source,
                            "record_id": record.record_id,
                            "type": "stored_balance_mismatch",
                            "customer_name": record.customer_name,
                            "expected_from_prior_record": round(expected, 2),
                            "recorded_balance": record.recorded_balance,
                            "opening_balance_verified": False,
                        }
                    )
            elif record.recorded_balance is None:
                anomalies.append(
                    {
                        "source": record.source,
                        "record_id": record.record_id,
                        "type": "missing_recorded_balance",
                        "customer_name": record.customer_name,
                    }
                )
            previous_balance = record.recorded_balance

        if customer_records:
            anomalies.append(
                {
                    "source": customer_records[0].source,
                    "record_id": customer_records[0].record_id,
                    "type": "opening_balance_unverified",
                    "customer_name": customer_records[0].customer_name,
                    "history_completeness": "unknown",
                }
            )

    duplicates = _duplicate_records(records)
    anomalies.extend(duplicates)

    if source == "excel" and customer_balances is not None:
        last_balances: dict[str, LedgerRecord] = {}
        for record in records:
            if record.customer_name:
                last_balances[record.customer_name.casefold()] = record
        customer_sheet_seen: set[str] = set()
        for customer in customer_balances:
            key = str(customer["customer_name"]).casefold()
            if key in customer_sheet_seen:
                anomalies.append(
                    {
                        "source": customer["source"],
                        "record_id": customer["record_id"],
                        "type": "duplicate_customer_balance_row",
                        "customer_name": customer["customer_name"],
                    }
                )
            customer_sheet_seen.add(key)
            last_record = last_balances.get(key)
            if last_record and customer["balance"] is not None and last_record.recorded_balance is not None:
                if abs(float(customer["balance"]) - last_record.recorded_balance) > BALANCE_TOLERANCE:
                    anomalies.append(
                        {
                            "source": customer["source"],
                            "record_id": customer["record_id"],
                            "type": "customer_sheet_balance_mismatch",
                            "customer_name": customer["customer_name"],
                            "customer_sheet_balance": customer["balance"],
                            "last_ledger_balance": last_record.recorded_balance,
                        }
                    )

    return {
        "source": SOURCE_LABELS[source],
        "anomaly_count": len(anomalies),
        "history_completeness": "unknown",
        "absolute_balances_verified": False,
        "anomalies": anomalies,
    }


def compare_source_signatures(
    sqlite_records: list[LedgerRecord],
    excel_records: list[LedgerRecord],
) -> dict[str, object]:
    """Compare signatures as candidates only; never join or merge source records."""
    from collections import Counter

    sqlite_full = Counter(_signature(record) for record in sqlite_records)
    excel_full = Counter(_signature(record) for record in excel_records)
    sqlite_without_date = Counter(_signature(record, include_date=False) for record in sqlite_records)
    excel_without_date = Counter(_signature(record, include_date=False) for record in excel_records)
    return {
        "comparison_only": True,
        "merged_records": False,
        "exact_candidate_matches_including_date": sum(
            min(count, excel_full[signature]) for signature, count in sqlite_full.items()
        ),
        "candidate_matches_excluding_date": sum(
            min(count, excel_without_date[signature])
            for signature, count in sqlite_without_date.items()
        ),
        "sqlite_only_candidate_count_excluding_date": sum(
            max(0, count - excel_without_date[signature])
            for signature, count in sqlite_without_date.items()
        ),
        "excel_only_candidate_count_excluding_date": sum(
            max(0, count - sqlite_without_date[signature])
            for signature, count in excel_without_date.items()
        ),
        "matching_rule": "case-insensitive customer, transaction type, and amount; date excluded for candidate counts",
    }
