"""entity prune keeps people who are known by an email address or a Slack ID (#767).

All people, organisations and identifiers are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from patina.cli import app
from patina.maintenance import prune_non_person_entities, store_snapshot_token

CUT_OFF = "/o=ExampleOrg/ou=Exchange Administrative Group"
SHORT_DN = f"{CUT_OFF} (FYDIBOHF23SPDLT)/cn=Recipients/cn={'b' * 32}-jexample"
SLACK_ID = "U0EXAMPLE1"


def _add(conn, eid, name, aliases=(), *, kind="person"):
    conn.execute(
        "INSERT INTO entities"
        " (id, type, name, aliases, metadata, first_seen, last_seen, decay_rate, is_owner)"
        " VALUES (?, ?, ?, ?, '{}', '2026-01-01', '2026-01-01', 0.02, 0)",
        (eid, kind, name, json.dumps(list(aliases))),
    )
    conn.commit()


def _insert(conn, table, **values):
    """Insert a row, filling the required columns that don't matter here."""
    for col in conn.execute(f"PRAGMA table_info({table})").fetchall():
        if col["notnull"] and col["dflt_value"] is None:
            values.setdefault(col["name"], 1 if col["type"] in ("REAL", "INTEGER") else "x")
    conn.execute(
        f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
        list(values.values()),
    )
    conn.commit()


def _ids(conn):
    return {r["id"] for r in conn.execute("SELECT id FROM entities")}


def _prune(conn):
    """Preview, apply, and run again. Returns the pruned IDs, and what each kept one is known by."""
    before = _ids(conn)
    preview = prune_non_person_entities(conn, dry_run=True)
    assert _ids(conn) == before
    result = prune_non_person_entities(conn, snapshot_token=store_snapshot_token(conn))
    assert result["entities"] == preview["entities"]
    assert result["kept"] == preview["kept"]
    pruned = {e["id"] for e in result["entities"]}
    assert _ids(conn) == before - pruned
    again = prune_non_person_entities(conn, dry_run=True)
    assert again["entities"] == []
    assert again["kept"] == result["kept"]
    return pruned, {e["id"]: e["known_by"] for e in result["kept"]}


@pytest.mark.parametrize(
    "address",
    [
        "jordan.example@example.com",
        "jexample@example.com",
        "JORDAN@EXAMPLE.COM",
        "j.example-smith@example.co.uk",
        "newson@example.com",
    ],
)
@pytest.mark.parametrize("extra", [[], ["Brook, Dana (Example)"]])
def test_person_named_by_a_personal_address_is_kept(db_conn, address, extra):
    _add(db_conn, "p1", address, [address, *extra])
    assert _prune(db_conn) == (set(), {"p1": "email"})


def test_person_named_by_an_address_without_aliases_is_kept(db_conn):
    _add(db_conn, "p1", "jexample@example.com")
    assert _prune(db_conn) == (set(), {"p1": "email"})


@pytest.mark.parametrize("alias", [SLACK_ID, f"slack:{SLACK_ID}"])
@pytest.mark.parametrize("name", ["jexample", "JEXAMPLE", "dana (contractor)"])
def test_person_with_a_slack_id_is_kept(db_conn, name, alias):
    _add(db_conn, "p1", name, [alias])
    assert _prune(db_conn) == (set(), {"p1": "slack_id"})


@pytest.mark.parametrize("dn", [SHORT_DN, SHORT_DN.upper()])
@pytest.mark.parametrize(
    ("name", "known_by"),
    [("jexample", "dn"), ("dbrook", "dn"), ("dana (contractor)", "dn"), (SHORT_DN, "dn_only")],
)
def test_person_with_a_full_dn_is_kept(db_conn, name, known_by, dn):
    _add(db_conn, "p1", name, [name, dn, SLACK_ID])
    assert _prune(db_conn) == (set(), {"p1": known_by})


def test_handle_with_a_personal_address_is_kept(db_conn):
    _add(db_conn, "p1", "jexample", ["jexample@example.com"])
    assert _prune(db_conn) == (set(), {"p1": "email"})


@pytest.mark.parametrize(
    ("alias", "known_by"), [(SLACK_ID, "slack_id"), ("jexample@example.com", "email")]
)
def test_cut_off_name_next_to_an_identifier_is_kept(db_conn, alias, known_by):
    """A cut-off DN says nothing about whether this is a person, but the identifier does."""
    _add(db_conn, "p1", CUT_OFF, [CUT_OFF, alias])
    assert _prune(db_conn) == (set(), {"p1": known_by})


@pytest.mark.parametrize("kind", ["person", "reference"])
@pytest.mark.parametrize("name", ["/O=SINK/0a1b2c3d", "/o=sink/0a1b2c3d"])
def test_record_named_by_a_repair_is_kept(db_conn, name, kind):
    _add(db_conn, "p1", name, kind=kind)
    assert _prune(db_conn) == (set(), {"p1": "sink"})


@pytest.mark.parametrize(
    "name",
    [
        "no-reply@example.com",
        "NoReply@example.com",
        "notifications@example.com",
        "newsletter@example.com",
        "Build Bot",
        "deploy-bot",
        "Example Team list",
    ],
)
@pytest.mark.parametrize("aliases", [[], [SLACK_ID], ["jexample@example.com"], [SHORT_DN]])
def test_a_name_that_is_clearly_no_person_is_pruned(db_conn, name, aliases):
    _add(db_conn, "e1", name, aliases)
    assert _prune(db_conn) == ({"e1"}, {})


@pytest.mark.parametrize(
    "name",
    ["the project team", "they mentioned", "Head of Engineering at Example Corp", "jexample"],
)
@pytest.mark.parametrize("aliases", [[], ["jexample"], ["alerts@example.com"], ["@example"]])
def test_leftovers_without_an_identifier_are_pruned(db_conn, name, aliases):
    _add(db_conn, "e1", name, aliases)
    assert _prune(db_conn) == ({"e1"}, {})


def test_other_types_are_pruned_as_before(db_conn):
    _add(db_conn, "e1", "deploy-bot", [SLACK_ID], kind="topic")
    assert _prune(db_conn) == ({"e1"}, {})


def test_a_real_name_and_a_sender_are_not_counted_as_kept(db_conn):
    _add(db_conn, "p1", "Dana Brook", ["dana@example.com"])
    _add(db_conn, "p2", "jexample@example.com", ["jexample@example.com"])
    _insert(
        db_conn,
        "observations",
        id="o1",
        sender_entity_id="p2",
        text="The quick brown fox — über",
        outcome="RETAIN_AND_EXTRACT",
    )
    assert _prune(db_conn) == (set(), {})


def test_claims_and_relationships_of_a_kept_person_stay(db_conn):
    _add(db_conn, "p1", "jordan.example@example.com", ["jordan.example@example.com"])
    _add(db_conn, "p2", "jexample", [SLACK_ID])
    _add(db_conn, "e1", "Build Bot")
    db_conn.execute("PRAGMA foreign_keys = OFF")
    for n, eid in enumerate(["p1", "p2", "e1"]):
        _insert(db_conn, "claims", id=f"c{n}", subject_id=eid)
    _insert(db_conn, "relationships", id="r1", subject_id="p1", object_id="p2")
    _insert(db_conn, "relationships", id="r2", subject_id="p1", object_id="e1")
    assert _prune(db_conn) == ({"e1"}, {"p1": "email", "p2": "slack_id"})
    claims = {r["subject_id"] for r in db_conn.execute("SELECT subject_id FROM claims")}
    assert claims == {"p1", "p2"}
    assert [r["id"] for r in db_conn.execute("SELECT id FROM relationships")] == ["r1"]


@pytest.mark.parametrize("confirm", [[], ["--confirm"]])
@pytest.mark.parametrize("with_junk", [True, False])
def test_command_prints_who_was_kept_and_why(db_conn, db_path, confirm, with_junk):
    _add(db_conn, "p1", "jordan.example@example.com")
    _add(db_conn, "p2", "jexample@example.com")
    _add(db_conn, "p3", "jexample", [SLACK_ID])
    _add(db_conn, "p4", SHORT_DN)
    _add(db_conn, "p5", "/O=SINK/0a1b2c3d")
    _add(db_conn, "p6", "jexample", ["jexample", SHORT_DN])
    if with_junk:
        _add(db_conn, "e1", "Build Bot")
    args = ["entity", "prune", "--non-person", *confirm, "--home", str(db_path.parent)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Kept 2 person(s) known by an email address." in result.output
    assert "Kept 1 person(s) known by a Slack ID." in result.output
    assert "Kept 1 person(s) known only by an Exchange directory name." in result.output
    assert "Kept 1 person(s) who hold an Exchange directory name." in result.output
    assert "Kept 1 record(s) named by a repair (/O=SINK/...)." in result.output
    # The preview and the output name who goes, not who stays.
    assert "jordan.example" not in result.output
