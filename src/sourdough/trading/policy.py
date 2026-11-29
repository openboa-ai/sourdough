"""Pure Trading domain scope constants and committed-result predicates."""

from __future__ import annotations

import sqlite3

PAPER_EXECUTION = "paper_execution"
POSITION_REVIEW = "position_review"
FIRST_DUTY_SCOPE = "paper"


def has_trading_committed_result(
    connection: sqlite3.Connection, tables: set[str], duty_id: str
) -> bool:
    if "trading_book_order" in tables and "work_runs" in tables:
        row = connection.execute(
            """SELECT 1 FROM trading_book_order o
               JOIN work_runs wr ON wr.run_id = o.run_id
               WHERE wr.work_item_id = ? LIMIT 1""",
            (duty_id,),
        ).fetchone()
        if row is not None:
            return True
    return False
