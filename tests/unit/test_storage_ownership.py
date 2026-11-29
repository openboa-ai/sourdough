import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from sourdough.storage.ownership import (
    CORE_SEPARATE_DB_MODULES,
    CORE_TABLE_OWNERS,
    audit_domain_write_ownership,
)
from sourdough.trading.schema import (
    TRADING_SEPARATE_DB_MODULES,
    TRADING_TABLE_OWNERS,
)
from sourdough.trials.registry import (
    TRIALS_SEPARATE_DB_MODULES,
    TRIALS_TABLE_OWNERS,
)


class StorageDomainOwnership(unittest.TestCase):
    def test_all_product_sql_mutations_respect_domain_table_ownership(self):
        src_root = Path(__file__).resolve().parents[2] / "src" / "sourdough"
        violations = audit_domain_write_ownership(
            src_root,
            extra_table_owners=(TRADING_TABLE_OWNERS, TRIALS_TABLE_OWNERS),
            extra_separate_db_modules=(
                TRADING_SEPARATE_DB_MODULES,
                TRIALS_SEPARATE_DB_MODULES,
            ),
        )
        self.assertEqual(violations, [])

    def test_core_ownership_registry_has_zero_workload_references(self):
        for table, owners in CORE_TABLE_OWNERS.items():
            self.assertNotIn("trading", table)
            self.assertNotIn("trial", table)
            for owner in owners:
                self.assertFalse(owner.startswith("trading/"))
                self.assertFalse(owner.startswith("trials/"))
        for mod in CORE_SEPARATE_DB_MODULES:
            self.assertFalse(mod.startswith("trading/"))
            self.assertFalse(mod.startswith("trials/"))

    def test_checker_flags_duplicate_table_ownership_between_core_and_workload(self):
        with TemporaryDirectory() as directory:
            fake_root = Path(directory)
            violations = audit_domain_write_ownership(
                fake_root,
                extra_table_owners=({"company": frozenset({"trading/rogue.py"})},),
            )
            self.assertEqual(len(violations), 1)
            self.assertIn("duplicate table ownership claim", violations[0])
            self.assertIn("company", violations[0])

    def test_checker_flags_unauthorized_cross_domain_write(self):
        with TemporaryDirectory() as directory:
            fake_root = Path(directory)
            (fake_root / "paper_order.py").write_text(
                "def bad(conn):\n    conn.execute(\"UPDATE company SET charter_revision = 'x'\")\n",
                encoding="utf-8",
            )
            violations = audit_domain_write_ownership(fake_root)
            self.assertEqual(len(violations), 1)
            self.assertIn("paper_order.py", violations[0])
            self.assertIn("company", violations[0])

    def test_checker_flags_inline_ddl_in_company_store_module(self):
        with TemporaryDirectory() as directory:
            fake_root = Path(directory)
            ledger_dir = fake_root / "trading"
            ledger_dir.mkdir(parents=True, exist_ok=True)
            (ledger_dir / "ledger.py").write_text(
                'def bad(conn):\n    conn.execute("CREATE TABLE IF NOT EXISTS trading_book_order (order_id TEXT)")\n',
                encoding="utf-8",
            )
            violations = audit_domain_write_ownership(
                fake_root,
                extra_table_owners=(TRADING_TABLE_OWNERS,),
                extra_separate_db_modules=(TRADING_SEPARATE_DB_MODULES,),
            )
            self.assertEqual(len(violations), 1)
            self.assertIn("inline company-store DDL", violations[0])
