"""Primitive 6: Ledger (double-entry balanced journal with per-leg idempotency)."""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from time import time_ns
from typing import Any
from uuid import uuid4

from ..errors import ConflictRefused, DomainRefused
from ..foundation.contracts import JournalIntent


def post_balanced_journal(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    idempotency_key: str,
    legs: Sequence[JournalIntent],
    tx_id: str | None = None,
    actor_id: str | None = None,
    run_id: str | None = None,
    occurred_at_ns: int | None = None,
    posted_at_ns: int | None = None,
) -> dict[str, Any]:
    """Post an atomic double-entry journal transaction where SUM(amount_minor) == 0 per currency."""
    clean_key = (idempotency_key or "").strip()
    if not clean_key:
        raise DomainRefused("Journal posting requires a non-empty idempotency_key")
    if len(legs) < 2:
        raise DomainRefused("Double-entry journal requires at least 2 legs")

    totals_by_currency: dict[str, int] = defaultdict(int)
    for leg in legs:
        if type(leg.amount_minor) is not int or leg.amount_minor == 0:
            raise DomainRefused(
                "Each journal leg must have a non-zero integer amount_minor"
            )
        if not leg.account or not leg.account.strip():
            raise DomainRefused("Each journal leg must specify a non-empty account")
        currency = (leg.currency or "USD").strip().upper()
        totals_by_currency[currency] += leg.amount_minor

    for currency, total in totals_by_currency.items():
        if total != 0:
            raise DomainRefused(
                f"Unbalanced journal transaction for {currency}: sum={total} != 0"
            )

    existing = conn.execute(
        """SELECT tx_id, leg_index, entry_kind, account, currency, amount_minor
             FROM journal
            WHERE company_id = ? AND idempotency_key = ?
            ORDER BY leg_index ASC""",
        (company_id, clean_key),
    ).fetchall()
    if existing:
        if len(existing) != len(legs):
            raise ConflictRefused(
                f"Journal idempotency_key conflict (leg count mismatch): {clean_key}"
            )
        for idx, (row, leg) in enumerate(zip(existing, legs, strict=True)):
            if (
                int(row["leg_index"]) != idx
                or str(row["entry_kind"]) != leg.entry_kind
                or str(row["account"]) != leg.account.strip()
                or str(row["currency"]) != (leg.currency or "USD").strip().upper()
                or int(row["amount_minor"]) != leg.amount_minor
            ):
                raise ConflictRefused(
                    f"Journal idempotency_key conflict (payload mismatch): {clean_key}"
                )
        return {
            "tx_id": str(existing[0]["tx_id"]),
            "idempotency_key": clean_key,
            "leg_count": len(existing),
            "replayed": True,
        }

    resolved_tx_id = (tx_id or f"tx-{uuid4().hex[:12]}").strip()
    now = posted_at_ns if posted_at_ns is not None else time_ns()
    occ = occurred_at_ns if occurred_at_ns is not None else now
    for idx, leg in enumerate(legs):
        conn.execute(
            """INSERT INTO journal (
                   entry_id, company_id, tx_id, entry_kind, actor_id, run_id,
                   account, currency, amount_minor, idempotency_key, leg_index,
                   reference_id, metadata_json, occurred_at_ns, posted_at_ns
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                f"je-{uuid4().hex[:12]}",
                company_id,
                resolved_tx_id,
                leg.entry_kind,
                actor_id,
                run_id,
                leg.account.strip(),
                (leg.currency or "USD").strip().upper(),
                leg.amount_minor,
                clean_key,
                idx,
                leg.reference_id,
                json.dumps(
                    dict(leg.metadata or {}), sort_keys=True, separators=(",", ":")
                ),
                occ,
                now,
            ),
        )
    return {
        "tx_id": resolved_tx_id,
        "idempotency_key": clean_key,
        "leg_count": len(legs),
        "replayed": False,
    }


def settle_provider_cost(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    actor_id: str,
    run_id: str,
    cost_minor: int,
    currency: str = "USD",
    input_tokens: int = 0,
    cached_input_tokens: int = 0,
    output_tokens: int = 0,
    model: str = "",
    provider: str = "",
    occurred_at_ns: int | None = None,
) -> dict[str, Any] | None:
    """Settle shift LLM spend as a balanced double-entry journal entry (try/finally safe)."""
    if cost_minor <= 0:
        return None
    meta = {
        "input_tokens": max(0, int(input_tokens)),
        "cached_input_tokens": max(0, int(cached_input_tokens)),
        "output_tokens": max(0, int(output_tokens)),
        "model": model,
        "provider": provider,
    }
    return post_balanced_journal(
        conn,
        company_id,
        idempotency_key=f"provider_cost:{run_id}",
        actor_id=actor_id,
        run_id=run_id,
        occurred_at_ns=occurred_at_ns,
        legs=(
            JournalIntent(
                entry_kind="provider_cost",
                account="expense:inference_compute",
                currency=currency,
                amount_minor=int(cost_minor),
                reference_id=run_id,
                metadata=meta,
            ),
            JournalIntent(
                entry_kind="provider_cost",
                account="cash",
                currency=currency,
                amount_minor=-int(cost_minor),
                reference_id=run_id,
                metadata=meta,
            ),
        ),
    )


def read_account_balances(
    conn: sqlite3.Connection,
    company_id: str,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT account, currency, SUM(amount_minor) AS balance_minor, COUNT(*) AS entry_count
             FROM journal
            WHERE company_id = ?
            GROUP BY account, currency
            ORDER BY account ASC, currency ASC""",
        (company_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_journal_entries(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT * FROM journal
            WHERE company_id = ?
            ORDER BY posted_at_ns DESC, entry_id DESC
            LIMIT ?""",
        (company_id, max(1, min(500, int(limit)))),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["metadata"] = json.loads(item.get("metadata_json") or "{}")
        out.append(item)
    return out


def list_journal_transactions(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    limit: int = 100,
) -> list[list[dict[str, Any]]]:
    """Return the newest `limit` complete double-entry transactions with all legs intact."""
    tx_rows = conn.execute(
        """SELECT tx_id, MAX(posted_at_ns) AS latest_posted_at_ns
             FROM journal
            WHERE company_id = ?
            GROUP BY tx_id
            ORDER BY latest_posted_at_ns DESC, tx_id DESC
            LIMIT ?""",
        (company_id, max(1, min(500, int(limit)))),
    ).fetchall()
    if not tx_rows:
        return []
    ordered_tx_ids = [str(r["tx_id"]) for r in tx_rows]
    placeholders = ", ".join("?" for _ in ordered_tx_ids)
    leg_rows = conn.execute(
        f"""SELECT * FROM journal
             WHERE company_id = ?
               AND tx_id IN ({placeholders})
             ORDER BY posted_at_ns DESC, leg_index ASC""",
        [company_id, *ordered_tx_ids],
    ).fetchall()
    by_tx: dict[str, list[dict[str, Any]]] = {tid: [] for tid in ordered_tx_ids}
    for row in leg_rows:
        item = dict(row)
        item["metadata"] = json.loads(item.get("metadata_json") or "{}")
        by_tx[str(item["tx_id"])].append(item)
    return [
        sorted(by_tx[tid], key=lambda x: int(x["leg_index"]))
        for tid in ordered_tx_ids
        if by_tx[tid]
    ]


def company_cash_balance(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    currency: str = "USD",
) -> int:
    """Return the company's current cash ledger balance in minor units."""
    row = conn.execute(
        """SELECT COALESCE(SUM(amount_minor), 0) AS bal
             FROM journal
            WHERE company_id = ?
              AND account = 'cash'
              AND currency = ?""",
        (company_id, currency.strip().upper()),
    ).fetchone()
    return int(row["bal"]) if row is not None else 0


def inference_spend_minor(
    conn: sqlite3.Connection,
    company_id: str,
    *,
    actor_id: str | None = None,
    since_ns: int | None = None,
    currency: str = "USD",
) -> int:
    """Return total settled provider inference spend (minor units) for a company or agent."""
    clauses = [
        "company_id = ?",
        "entry_kind = 'provider_cost'",
        "account = 'expense:inference_compute'",
        "currency = ?",
    ]
    params: list[Any] = [company_id, currency.strip().upper()]
    if actor_id is not None:
        clauses.append("actor_id = ?")
        params.append(actor_id)
    if since_ns is not None:
        clauses.append("occurred_at_ns >= ?")
        params.append(int(since_ns))
    row = conn.execute(
        f"SELECT COALESCE(SUM(amount_minor), 0) AS total FROM journal WHERE {' AND '.join(clauses)}",
        params,
    ).fetchone()
    return int(row["total"]) if row is not None else 0


__all__ = [
    "company_cash_balance",
    "inference_spend_minor",
    "list_journal_entries",
    "list_journal_transactions",
    "post_balanced_journal",
    "read_account_balances",
    "settle_provider_cost",
]
