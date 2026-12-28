"""``patina entity repair-dn-names``: cut-off DNs stored before #731 (#734).

All people, organisations and DNs are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing

import pytest
from typer.testing import CliRunner

import patina.maintenance as maintenance
from patina.cli import app
from patina.graph import _is_multi_identity, get_entity, insert_observation
from patina.ingest import _ingest_messages
from patina.maintenance import (
    _is_cut_off_dn,
    _known_full_name,
    find_dedup_candidates,
    plan_dn_name_repairs,
    repair_dn_names,
)
from patina.models import ChatMessage, Observation
from patina.store import connect, record_alias_provenance
from tests.conftest import _seed_identity_entity

CUT_OFF = "/o=ExampleOrg/ou=Exchange Administrative Group"
_RECIPIENTS = f"{CUT_OFF} (FYDIBOHF23SPDLT)/cn=Recipients"
DN = f"{_RECIPIENTS}/cn={'a' * 32}-dbrook"
DN_OTHER_PERSON = f"{_RECIPIENTS}/cn={'b' * 32}-rstone"
DN_SAME_SHORT_NAME = f"{_RECIPIENTS}/cn={'b' * 32}-dbrook"
DN_NO_SHORT_NAME = f"{_RECIPIENTS}/cn={'c' * 32}"
TEXT = "The quick brown fox — über"


@pytest.fixture
def run(db_path):
    """Run the command on the test store."""

    def _run(*args: str):
        return CliRunner().invoke(
            app, ["entity", "repair-dn-names", "--home", str(db_path.parent), *args]
        )

    return _run


def _seed(conn, eid, name, aliases):
    _seed_identity_entity(conn, eid, name, aliases)
    for alias in aliases:
        record_alias_provenance(conn, eid, alias, adapter="outlook", action="added")
    conn.commit()


def _seed_observation(conn, oid, sender_id):
    insert_observation(
        conn,
        Observation(
            id=oid,
            source="outlook_mcp_email",
            channel_id="email:conv-1",
            thread_id="conv-1",
            timestamp=1000.0,
            sender_entity_id=sender_id,
            text=TEXT,
            metadata={"sender_dn": DN},
        ),
    )


def _stored(conn, eid):
    entity = get_entity(conn, eid)
    return entity.name, entity.aliases


def _rows(conn):
    """Every row of every table."""
    tables = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {
        t["name"]: sorted(repr(tuple(r)) for r in conn.execute(f'SELECT * FROM "{t["name"]}"'))
        for t in tables
    }


def _backups(db_path):
    return list(db_path.parent.glob("*.bak*"))


def _backup_path(output):
    (line,) = [ln for ln in output.splitlines() if ln.startswith("Backup: ")]
    return line.removeprefix("Backup: ")


# --- The live shape, through the CLI ---


def test_confirm_repairs_the_live_shape(db_conn, run):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    _seed_observation(db_conn, "o1", "e1")
    before = _rows(db_conn)

    result = run("--confirm")

    assert result.exit_code == 0, result.output
    assert _stored(db_conn, "e1") == ("dbrook", [DN])
    after = _rows(db_conn)
    assert TEXT in after["observations"][0]
    changed = {t for t in before if before[t] != after[t]}
    assert changed == {"entities", "entity_alias_provenance"}
    added = set(after["entity_alias_provenance"]) - set(before["entity_alias_provenance"])
    (removal,) = added
    assert "'removed'" in removal and repr(CUT_OFF) in removal


def test_dry_run_prints_the_plan_and_writes_nothing(db_conn, db_path, run):
    _seed(db_conn, "entity-id-0001", CUT_OFF, [CUT_OFF, DN])
    _seed_observation(db_conn, "o1", "entity-id-0001")
    before = _rows(db_conn)

    result = run()

    assert result.exit_code == 0
    lines = [ln.strip() for ln in result.output.splitlines()]
    assert "entity-id-0001" in lines
    assert f"old name: {CUT_OFF}" in lines
    assert "new name: dbrook" in lines
    assert f"remove alias: {CUT_OFF}" in lines
    assert "--confirm" in lines[-1]
    assert _rows(db_conn) == before
    assert _backups(db_path) == []


def test_dry_run_leaves_a_pending_wal_alone(db_conn, db_path, run):
    """Committed rows left in the -wal by a crash must not be folded into the store file."""
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    db_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db_conn.execute("PRAGMA wal_autocheckpoint=0")
    _seed(db_conn, "e2", CUT_OFF, [CUT_OFF, DN_OTHER_PERSON])
    # Copying the open files gives the state a killed writer leaves behind.
    crashed = db_path.parent / "crashed"
    crashed.mkdir()
    for suffix in ("", "-wal"):
        shutil.copy(f"{db_path}{suffix}", crashed / f"store.db{suffix}")
    files = [crashed / "store.db", crashed / "store.db-wal"]
    before = [f.read_bytes() for f in files]
    assert before[1]

    result = run("--home", str(crashed))

    assert "Would repair 2 entity(ies)" in result.output
    assert [f.read_bytes() for f in files] == before


def test_confirm_on_a_locked_store_fails_cleanly(db_conn, db_path, run, monkeypatch):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    before = _rows(db_conn)
    db_conn.execute("BEGIN IMMEDIATE")

    def _connect_without_waiting(path):
        conn = connect(path)
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    monkeypatch.setattr("patina.cli.connect", _connect_without_waiting)
    result = run("--confirm")
    db_conn.rollback()

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Repair failed, store unchanged: database is locked" in result.output
    assert _rows(db_conn) == before
    assert _backups(db_path) == []


# --- Choosing the new name ---


@pytest.mark.parametrize(
    "aliases,expected",
    [
        ([CUT_OFF, DN, "Dana Brook"], "Dana Brook"),
        ([DN, "dbrook", "Brook, Dana (Example)"], "Dana Brook"),
        ([DN, "Brook, Dana Q.", "Dana Brook"], "Dana Brook"),
        ([DN, "BROOK, DANA"], "DANA BROOK"),
        ([DN, "Zoë O'Example"], "Zoë O'Example"),
        (["Dana Brook"], "Dana Brook"),
        ([DN, "dbrook@example.com", "db"], "dbrook"),
        ([DN.upper()], "dbrook"),
        ([DN_NO_SHORT_NAME], DN_NO_SHORT_NAME),
        ([f"slack:{CUT_OFF}", f"slack:{DN}"], "dbrook"),
    ],
)
def test_new_name_for_a_cut_off_name(db_conn, aliases, expected):
    _seed(db_conn, "e1", CUT_OFF, aliases)
    repair_dn_names(db_conn, confirm=True)
    kept = [a for a in aliases if a not in (CUT_OFF, f"slack:{CUT_OFF}")]
    assert _stored(db_conn, "e1") == (expected, kept)


def test_known_full_name_ignores_other_tokens():
    assert _known_full_name([DN, CUT_OFF, "dbrook", "dbrook@example.com", "U0EXAMPLE1"]) is None
    assert _known_full_name(["Head of the Example Department", "dbrook (Example)"]) is None


@pytest.mark.parametrize("name", ["Dana Brook", "dbrook", "dbrook@example.com", DN])
def test_ordinary_name_is_kept_and_only_the_cut_off_alias_goes(db_conn, name):
    _seed(db_conn, "e1", name, ["db", CUT_OFF, DN])
    repair_dn_names(db_conn, confirm=True)
    assert _stored(db_conn, "e1") == (name, ["db", DN])


@pytest.mark.parametrize(
    "token",
    ["Dana Brook", "dbrook", "@dbrook", "dbrook@example.com", "slack:U0EXAMPLE1", DN, "", "o=x"],
)
def test_ordinary_tokens_are_not_cut_off_dns(token):
    assert not _is_cut_off_dn(token)


@pytest.mark.parametrize("token", [CUT_OFF, CUT_OFF.upper(), f"slack:{CUT_OFF}", "/O=EXAMPLEORG"])
def test_cut_off_dns_are_recognized(token):
    assert _is_cut_off_dn(token)


def test_entities_without_cut_off_text_are_untouched(db_conn, db_path, run):
    _seed(db_conn, "e1", "Dana Brook", ["dbrook", DN])
    _seed(db_conn, "e2", "dbrook", [DN_OTHER_PERSON])
    _seed(db_conn, "e3", DN_NO_SHORT_NAME, [])
    before = _rows(db_conn)
    result = run("--confirm")
    assert result.output.splitlines() == ["Nothing to repair."]
    assert _rows(db_conn) == before
    assert _backups(db_path) == []


# --- Manual review ---


@pytest.mark.parametrize("aliases", [[], [CUT_OFF], [CUT_OFF, "dbrook", "dbrook@example.com"]])
def test_no_usable_name_goes_to_review(db_conn, run, aliases):
    _seed(db_conn, "e1", CUT_OFF, aliases)
    before = _rows(db_conn)
    for args in ([], ["--confirm"]):
        result = run(*args)
        assert result.exit_code == 0
        assert "Nothing to repair." in result.output
        review = result.output.split("Manual review", 1)[1]
        assert "e1" in review and CUT_OFF in review
    assert _rows(db_conn) == before


@pytest.mark.parametrize("name", [CUT_OFF, "Dana Brook"])
def test_two_full_dns_go_to_review_and_stay_a_sink(db_conn, run, name):
    aliases = [CUT_OFF, DN, DN_OTHER_PERSON]
    _seed(db_conn, "sink", name, aliases)
    _seed(db_conn, "e1", CUT_OFF, [DN_NO_SHORT_NAME])

    result = run("--confirm")

    review = result.output.split("Manual review", 1)[1]
    assert "sink" in review and DN in review and DN_OTHER_PERSON in review
    assert _stored(db_conn, "sink") == (name, aliases)
    assert _is_multi_identity(*_stored(db_conn, "sink"))
    assert [r["id"] for r in db_conn.execute("SELECT id FROM entities ORDER BY id")] == [
        "e1",
        "sink",
    ]


def test_slack_sink_keeps_its_neutral_name(db_conn):
    """repair-multi-identity names a sink with a cut-off DN on purpose."""
    aliases = ["U0EXAMPLE1", "U0EXAMPLE2", DN, "Dana Brook"]
    _seed(db_conn, "sink", "/O=SINK/abcd1234", aliases)
    result = repair_dn_names(db_conn, confirm=True)
    assert [r["reason"] for r in result["review"]] == ["several Slack IDs"]
    assert _stored(db_conn, "sink") == ("/O=SINK/abcd1234", aliases)


def test_dns_that_differ_only_in_case_are_one_person(db_conn):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN, DN.upper()])
    result = repair_dn_names(db_conn, confirm=True)
    assert result["review"] == []
    assert _stored(db_conn, "e1") == ("dbrook", [DN, DN.upper()])


def test_same_cut_off_name_stays_two_people(db_conn):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    _seed(db_conn, "e2", CUT_OFF, [CUT_OFF, DN_SAME_SHORT_NAME])
    for eid in ("e1", "e2"):
        _seed_observation(db_conn, f"o-{eid}", eid)
    repair_dn_names(db_conn, confirm=True)
    assert _stored(db_conn, "e1") == ("dbrook", [DN])
    assert _stored(db_conn, "e2") == ("dbrook", [DN_SAME_SHORT_NAME])
    assert find_dedup_candidates(db_conn)["candidates"] == []


# --- Backup, restore and repeat runs ---


def test_backup_is_made_before_any_write_and_includes_the_wal(db_conn, db_path, run, monkeypatch):
    db_conn.execute("PRAGMA wal_autocheckpoint=0")
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    before = _rows(db_conn)
    assert db_path.with_name("store.db-wal").stat().st_size > 0
    real_backup = maintenance.backup_store
    calls = []

    def _backup(path):
        # The second connection sees the store as committed at this point.
        assert _rows(db_conn) == before
        calls.append(real_backup(path))
        return calls[-1]

    monkeypatch.setattr(maintenance, "backup_store", _backup)
    result = run("--confirm")

    assert result.exit_code == 0, result.output
    assert [str(c) for c in calls] == [_backup_path(result.output)]
    with closing(connect(calls[0])) as backup:
        assert _rows(backup) == before
    assert _rows(db_conn) != before


@pytest.mark.parametrize("failing", ["backup_store", "_record_alias_changes"])
def test_failed_repair_changes_nothing(db_conn, monkeypatch, failing):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    before = _rows(db_conn)

    def _fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(maintenance, failing, _fail)
    with pytest.raises(OSError, match="disk full"):
        repair_dn_names(db_conn, confirm=True)
    assert not db_conn.in_transaction
    assert _rows(db_conn) == before


def test_restore_undoes_a_confirmed_repair(db_conn, db_path, run):
    # The open connection keeps the -wal and -shm files beside the store.
    db_conn.execute("PRAGMA wal_autocheckpoint=0")
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    _seed(db_conn, "e2", "Dana Brook", [CUT_OFF, DN_OTHER_PERSON])
    before = _rows(db_conn)
    backup = _backup_path(run("--confirm").output)
    assert _rows(db_conn) != before
    assert db_path.with_name("store.db-wal").exists()
    assert db_path.with_name("store.db-shm").exists()

    result = run("--restore", backup)

    assert result.exit_code == 0, result.output
    with closing(connect(db_path)) as conn:
        assert _rows(conn) == before
        assert _stored(conn, "e1") == (CUT_OFF, [CUT_OFF, DN])


@pytest.mark.parametrize("kind", ["missing", "not-sqlite", "foreign"])
def test_restore_rejects_a_bad_backup(db_conn, tmp_path, run, kind):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    before = _rows(db_conn)
    bad = tmp_path / "bad.db"
    if kind == "not-sqlite":
        bad.write_text("The quick brown fox " * 500)
    elif kind == "foreign":
        with closing(sqlite3.connect(bad)) as conn:
            conn.execute("CREATE TABLE notes (body TEXT)")

    result = run("--restore", str(bad))

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Restore failed" in result.output
    assert _rows(db_conn) == before


def test_restore_and_confirm_are_exclusive(db_conn, db_path, run):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    before = _rows(db_conn)
    assert run("--confirm", "--restore", str(db_path)).exit_code == 1
    assert _rows(db_conn) == before


def test_second_confirmed_run_has_nothing_to_repair(db_conn, db_path, run):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    _seed(db_conn, "unknown", CUT_OFF, [])
    assert "Repaired 1 entity(ies)" in run("--confirm").output
    before = _rows(db_conn)

    result = run("--confirm")

    assert "Nothing to repair." in result.output
    assert "unknown" in result.output.split("Manual review", 1)[1]
    assert _rows(db_conn) == before
    assert len(_backups(db_path)) == 1


# --- Ingest after the repair ---


@pytest.mark.parametrize(
    "dn,extra,shown",
    [
        (DN, [], "dbrook"),
        (DN, ["Dana Brook"], "Dana Brook"),
        (DN_NO_SHORT_NAME, [], DN_NO_SHORT_NAME),
    ],
)
def test_ingest_after_repair_keeps_the_entity(db_conn, tmp_path, dn, extra, shown):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, dn, *extra])
    repair_dn_names(db_conn, confirm=True)
    messages = [
        ChatMessage(
            user_id=user_id,
            user_name=user_name,
            text=TEXT,
            timestamp=2000.0 + i,
            channel_id=f"email:conv-{i}",
            thread_id=f"conv-{i}",
        )
        for i, (user_id, user_name) in enumerate(
            (spelling, name)
            for spelling in (dn, dn.upper(), dn.lower())
            for name in (spelling, CUT_OFF, None)
        )
    ]

    inserted, *_ = _ingest_messages(db_conn, messages, "outlook_mcp_email", home=tmp_path)

    assert inserted == len(messages)
    senders = db_conn.execute("SELECT DISTINCT sender_entity_id AS s FROM observations").fetchall()
    assert [r["s"] for r in senders] == ["e1"]
    (row,) = db_conn.execute("SELECT id, name, aliases FROM entities").fetchall()
    assert (row["id"], row["name"]) == ("e1", shown)
    assert not any(_is_cut_off_dn(a) for a in json.loads(row["aliases"]))
    assert plan_dn_name_repairs(db_conn) == {"repairs": [], "review": []}
