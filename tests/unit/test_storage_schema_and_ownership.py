"""Tests for exact 16-table STRICT Core schema, write-ownership audit, and WriterLease."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from sourdough.errors import LeaseLost
from sourdough.external.domains.trading.schema import (
    TRADING_SCHEMA_PACK,
    TRADING_TABLE_OWNERS,
)
from sourdough.foundation.storage import (
    CORE_TABLES,
    audit_table_write_ownership,
    configure_writer_connection,
    connect_sqlite,
    hold_company_writer,
    initialize_core_schema,
    install_domain_schema_pack,
    scoped_reader,
    verify_all_tables_strict,
    verify_core_schema,
)

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "sourdough"


class TestStorageSchemaAndOwnership(unittest.TestCase):
    def test_exact_16_strict_core_tables_and_trading_pack(self) -> None:
        self.assertEqual(len(CORE_TABLES), 16)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "company.sqlite"
            conn = connect_sqlite(db_path)
            configure_writer_connection(conn)
            try:
                initialize_core_schema(conn)
                verify_core_schema(conn)
                present = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    ).fetchall()
                }
                self.assertEqual(present, CORE_TABLES)
                verify_all_tables_strict(conn)

                install_domain_schema_pack(
                    conn, domain_name="trading", statements=TRADING_SCHEMA_PACK
                )
                verify_all_tables_strict(conn)

                fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
                self.assertEqual(fk_issues, [])
                integrity = conn.execute("PRAGMA integrity_check").fetchall()
                self.assertEqual([tuple(r) for r in integrity], [("ok",)])
            finally:
                conn.close()

    def test_table_write_ownership_audit_is_clean(self) -> None:
        violations = audit_table_write_ownership(
            SRC_ROOT,
            extra_table_owners=(TRADING_TABLE_OWNERS,),
        )
        self.assertEqual(violations, [], f"Ownership violations: {violations}")

    def test_writer_lease_exclusivity_and_readonly_reader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "company.sqlite"
            lease_dir = root / "leases"
            with hold_company_writer(db_path, "co-1", lease_directory=lease_dir):
                conn = connect_sqlite(db_path)
                configure_writer_connection(conn)
                initialize_core_schema(conn)
                conn.close()

                with self.assertRaises(LeaseLost):
                    with hold_company_writer(
                        db_path, "co-1", lease_directory=lease_dir
                    ):
                        pass

                with scoped_reader(db_path) as rconn:
                    with self.assertRaises(sqlite3.OperationalError):
                        rconn.execute("DELETE FROM principal")


if __name__ == "__main__":
    unittest.main()
