"""Unit tests for pure stateless L4 cron & DST-safe IANA timezone evaluator."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from sourdough.company.cron import (
    compute_next_cron_fire,
    compute_next_cron_from_spec,
    compute_next_cron_on_or_after_utc_day,
    next_cron_utc,
    parse_cron_expression,
    validate_cron_spec,
)
from sourdough.foundation.errors import ValidationError


def test_cron_parser_validates_fields_steps_ranges_sunday_and_rejects_bad_inputs() -> None:
    """Verify standard 5-field parsing, Sunday 0/7 normalization, and strict ASCII validation."""
    sched = parse_cron_expression("*/15 9-17 * * 1-5,7")
    assert sched.minutes == (0, 15, 30, 45)
    assert sched.hours == (9, 10, 11, 12, 13, 14, 15, 16, 17)
    assert 0 in sched.dows
    assert 7 not in sched.dows

    for bad in (
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "*/0 * * * *",
        "5-2 * * * *",
        "\u0660 * * * *",
        "9" * 5000 + " * * * *",
    ):
        with pytest.raises(ValidationError) as err:
            parse_cron_expression(bad)
        assert err.value.code == "invalid_cron_expression"

    # Stepped numeric base expands through field maximum (5/15 -> 5, 20, 35, 50).
    assert next_cron_utc(
        "5/15 * * * *", "UTC", after_utc=datetime(2026, 12, 1, 8, 5, tzinfo=UTC)
    ) == datetime(2026, 12, 1, 8, 20, tzinfo=UTC)

    # Stepped day wildcard preserves wildcard-origin AND semantics with dow restriction.
    # 2026-12-01 is Tuesday -> next Monday is 2026-12-07.
    assert next_cron_utc(
        "0 9 */1 * 1", "UTC", after_utc=datetime(2026, 12, 1, 8, 5, tzinfo=UTC)
    ) == datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    # Stepped dom with dow=* still restricts dom to odd days (1, 3, 5, ...).
    assert next_cron_utc(
        "0 9 */2 * *", "UTC", after_utc=datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    ) == datetime(2026, 12, 3, 9, 0, tzinfo=UTC)

    # Midnight DST rollback: Nov 2 00:00 (03:00Z) precedes Nov 1 23:30 (03:30Z after rollback).
    assert next_cron_utc(
        "0,30 0,23 * * *",
        "America/Goose_Bay",
        after_utc=datetime(2008, 11, 2, 2, 45, tzinfo=UTC),
    ) == datetime(2008, 11, 2, 3, 0, tzinfo=UTC)

    with pytest.raises(ValidationError) as tz_err:
        validate_cron_spec({"cron": "0 9 * * *", "timezone": "Mars/Olympus"})
    assert tz_err.value.code == "invalid_timezone"


def test_cron_dst_spring_forward_fall_back_and_non_integer_hour_offsets() -> None:
    """Verify nonexistent spring-forward wall times skip, fall-back fold=0/1, & +05:30/+12:45."""
    # 1. Spring forward in America/New_York: 2026-03-08 02:30 does NOT exist -> skips to 2026-03-09.
    before_gap = datetime(2026, 3, 8, 6, 0, tzinfo=UTC)  # 01:00 EST
    nxt_gap = next_cron_utc("30 2 * * *", "America/New_York", after_utc=before_gap)
    assert nxt_gap == datetime(2026, 3, 9, 6, 30, tzinfo=UTC)  # 02:30 EDT next day

    # 2. Fall back in America/New_York: 2026-11-01 01:30 occurs TWICE (05:30Z EDT & 06:30Z EST).
    before_fold = datetime(2026, 11, 1, 5, 0, tzinfo=UTC)  # 01:00 EDT
    first_fold = next_cron_utc("30 1 * * *", "America/New_York", after_utc=before_fold)
    assert first_fold == datetime(2026, 11, 1, 5, 30, tzinfo=UTC)
    second_fold = next_cron_utc("30 1 * * *", "America/New_York", after_utc=first_fold)
    assert second_fold == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)

    # 3. Half-hour (+05:30 Asia/Kolkata) and 45-min (+12:45 Pacific/Chatham) offsets work cleanly.
    india_next = next_cron_utc(
        "0 9 * * *",
        "Asia/Kolkata",
        after_utc=datetime(2026, 6, 1, 3, 0, tzinfo=UTC),
    )
    assert india_next == datetime(2026, 6, 1, 3, 30, tzinfo=UTC)

    chatham_next = next_cron_utc(
        "0 1 * * *",
        "Pacific/Chatham",
        after_utc=datetime(2026, 6, 1, 12, 0, tzinfo=UTC),
    )
    # June is CHAST (+12:45): 01:00 CHAST on June 2 == 12:15 UTC on June 1.
    assert chatham_next == datetime(2026, 6, 1, 12, 15, tzinfo=UTC)

    # 4. Unreachable calendar date (Feb 31) raises cron_unreachable within bounded 5-year scan.
    with pytest.raises(ValidationError) as unreach:
        next_cron_utc("0 0 31 2 *", "UTC", after_utc=datetime(2026, 1, 1, 0, 0, tzinfo=UTC))
    assert unreach.value.code == "cron_unreachable"


def test_cron_spec_helpers_respect_pace_learning_floor_and_utc_midnight() -> None:
    """Verify pace_limits floor, learning 1h default floor, and UTC-midnight deferral helper."""
    now = datetime(2026, 12, 1, 23, 30, 0, tzinfo=UTC)
    assert (
        compute_next_cron_from_spec(
            spec={"cron": "0 * * * *", "timezone": "UTC"},
            pace_limits={},
            is_learning=True,
            now=now,
        )
        == "2026-12-02T01:00:00.000000Z"
    )
    assert (
        compute_next_cron_on_or_after_utc_day(
            spec={"cron": "0 * * * *", "timezone": "UTC"},
            pace_limits={"min_interval_seconds": 3600},
            is_learning=False,
            now=now,
        )
        == "2026-12-02T01:00:00.000000Z"
    )
    assert (
        compute_next_cron_from_spec(
            spec={"interval_seconds": 120},
            pace_limits={"min_interval_seconds": 300},
            is_learning=False,
            now=now,
        )
        == "2026-12-01T23:35:00.000000Z"
    )
    assert compute_next_cron_fire(now, 10) == "2026-12-01T23:31:00.000000Z"

    # DST fold=1 local datetime normalizes to UTC before adding interval (never jumps backwards!).
    ny_fold1 = datetime(2026, 11, 1, 1, 30, tzinfo=ZoneInfo("America/New_York"), fold=1)
    assert compute_next_cron_fire(ny_fold1, 60) == "2026-11-01T06:31:00.000000Z"
    assert (
        compute_next_cron_from_spec(
            spec={"interval_seconds": 60},
            pace_limits={},
            is_learning=False,
            now=ny_fold1,
        )
        == "2026-11-01T06:31:00.000000Z"
    )
    with pytest.raises(ValidationError) as naive_err:
        compute_next_cron_fire(datetime(2026, 12, 1, 12, 0), 60)  # noqa: DTZ001
    assert naive_err.value.code == "naive_datetime"


def test_export_bundle_declarative_and_snapshot_quiescence(tmp_path: object) -> None:
    """Verify portable v1 bundle schema, triggers export, and snapshot quiescence enforcement."""
    import io
    import json
    import pathlib
    import tarfile

    from sourdough.adapters.git_dulwich import DulwichGitProvider
    from sourdough.company.export_bundle import export_company_bundle
    from sourdough.foundation.clock import FixedClock
    from sourdough.foundation.errors import ConflictError
    from sourdough.foundation.ids import new_id
    from sourdough.foundation.types import CompanyPolicy
    from sourdough.platform.db.runtime import CompanyDatabase
    from sourdough.platform.sovereignty import insert_company_bootstrap

    root = pathlib.Path(str(tmp_path))
    clock = FixedClock(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    cid = new_id("company")
    db = CompanyDatabase(root / "companies" / cid)
    git = DulwichGitProvider(root / "git")
    git.init_company_repo(cid)
    with db.write_tx() as tx:
        insert_company_bootstrap(
            tx,
            company_id=cid,
            slug="acme",
            name="Acme",
            policy=CompanyPolicy(),
            node_public_key_ed25519="a" * 64,
            owner_public_key_ed25519="b" * 64,
            owner_display_name="Owner",
            owner_device_name="Mac",
            owner_device_kind="desktop",
            owner_recovery_key_sha256="c" * 64,
            relay_url=None,
            clock=clock,
        )

    # 1. Declarative export emits company.json (v1, with triggers) + artifacts_manifest.json.
    decl_bytes = export_company_bundle(
        company_id=cid, db=db, git=git, mode="declarative", tmp_dir=root / "tmp", clock=clock
    )
    with tarfile.open(fileobj=io.BytesIO(decl_bytes), mode="r:gz") as tar:
        names = set(tar.getnames())
        assert {"company.json", "artifacts_manifest.json", "workspace.tar.gz"} <= names
        assert "state.db" not in names
        member = tar.extractfile("company.json")
        assert member is not None
        company_doc = json.loads(member.read())
        assert company_doc["bundle_schema_version"] == 1
        assert company_doc["triggers"] == []

    # 2. Snapshot export fails closed while company is unpaused, and succeeds once paused!
    with pytest.raises(ConflictError) as unpaused_err:
        export_company_bundle(
            company_id=cid, db=db, git=git, mode="snapshot", tmp_dir=root / "tmp", clock=clock
        )
    assert unpaused_err.value.code == "snapshot_requires_paused_company"

    with db.write_tx() as tx:
        tx.execute("UPDATE company SET paused = 1 WHERE singleton = 1;")
    snap_bytes = export_company_bundle(
        company_id=cid, db=db, git=git, mode="snapshot", tmp_dir=root / "tmp", clock=clock
    )
    with tarfile.open(fileobj=io.BytesIO(snap_bytes), mode="r:gz") as tar:
        assert {"company.json", "artifacts_manifest.json", "workspace.tar.gz", "state.db"} <= set(
            tar.getnames()
        )
    db.close()
