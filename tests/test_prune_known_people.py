"""entity prune keeps people who are known only by a full Exchange DN (#758).

All people, organisations and DNs are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from patina.cli import app
from patina.maintenance import prune_non_person_entities, store_snapshot_token

CUT_OFF = "/o=ExampleOrg/ou=Exchange Administrative Group"
R = f"{CUT_OFF} (FYDIBOHF23SPDLT)/cn=Recipients"
G1 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
G2 = "b" * 32
FRAGMENT_DN = f"{R}/cn={G1}-1a2b3c4d-5e"
SHORT_DN = f"{R}/cn={G2}-jexample"


def _add(conn, eid, name, aliases=(), *, kind="person"):
    conn.execute(
        "INSERT INTO entities"
        " (id, type, name, aliases, metadata, first_seen, last_seen, decay_rate, is_owner)"
        " VALUES (?, ?, ?, ?, '{}', '2026-01-01', '2026-01-01', 0.02, 0)",
        (eid, kind, name, json.dumps(list(aliases))),
    )
    conn.commit()


def _ids(conn):
    return {r["id"] for r in conn.execute("SELECT id FROM entities")}


def _prune(conn):
    """Preview, then apply. Both agree on what is pruned and what is kept."""
    before = _ids(conn)
    preview = prune_non_person_entities(conn, dry_run=True)
    assert _ids(conn) == before
    result = prune_non_person_entities(conn, snapshot_token=store_snapshot_token(conn))
    assert result["entities"] == preview["entities"]
    assert result["kept"] == preview["kept"]
    pruned = {e["id"] for e in result["entities"]}
    assert _ids(conn) == before - pruned
    return pruned, {e["id"] for e in result["kept"]}


@pytest.mark.parametrize("aliases", [[FRAGMENT_DN], []])
@pytest.mark.parametrize("name", [FRAGMENT_DN, FRAGMENT_DN.upper()])
def test_person_named_by_a_full_dn_is_kept(db_conn, name, aliases):
    _add(db_conn, "p1", name, aliases)
    assert _prune(db_conn) == (set(), {"p1"})


@pytest.mark.parametrize("name", ["jexample", "JExample"])
def test_person_named_by_a_short_name_from_their_dn_is_kept(db_conn, name):
    _add(db_conn, "p1", name, [SHORT_DN])
    pruned, _ = _prune(db_conn)
    assert pruned == set()


def test_person_named_by_an_id_fragment_of_their_dn_is_kept(db_conn):
    _add(db_conn, "p1", "1a2b3c4d-5e", [FRAGMENT_DN])
    assert _prune(db_conn) == (set(), {"p1"})


@pytest.mark.parametrize("name", [CUT_OFF, "/O=SINK/mixed"])
@pytest.mark.parametrize("dns", [[SHORT_DN], [SHORT_DN, FRAGMENT_DN]])
def test_cut_off_name_next_to_a_full_dn_is_kept(db_conn, name, dns):
    """repair-dn-names can name this person; a record of several people is no junk either."""
    _add(db_conn, "p1", name, dns)
    assert _prune(db_conn) == (set(), {"p1"})


def test_person_with_a_handle_and_a_full_dn_is_kept(db_conn):
    """A source really sent this handle, so it is no label, but the DN identifies them (#767)."""
    _add(db_conn, "p1", "jexample", ["jexample", SHORT_DN])
    assert _prune(db_conn) == (set(), {"p1"})


def test_claims_and_relationships_of_a_kept_person_stay(db_conn):
    _add(db_conn, "p1", FRAGMENT_DN, [FRAGMENT_DN])
    _add(db_conn, "p2", "Dana Brook")
    db_conn.execute("PRAGMA foreign_keys = OFF")
    for table, values in (
        ("claims", {"id": "c1", "subject_id": "p1"}),
        ("relationships", {"id": "r1", "subject_id": "p2", "object_id": "p1"}),
    ):
        for col in db_conn.execute(f"PRAGMA table_info({table})").fetchall():
            if col["notnull"] and col["dflt_value"] is None:
                values.setdefault(col["name"], 1 if col["type"] in ("REAL", "INTEGER") else "x")
        db_conn.execute(
            f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
            list(values.values()),
        )
    db_conn.commit()
    _prune(db_conn)
    assert db_conn.execute("SELECT subject_id FROM claims").fetchall()[0][0] == "p1"
    assert db_conn.execute("SELECT object_id FROM relationships").fetchall()[0][0] == "p1"


@pytest.mark.parametrize(
    ("name", "aliases"),
    [
        ("jexample", []),
        ("jexample", ["jexample"]),
        (CUT_OFF, [CUT_OFF]),
        ("Build Bot", [SHORT_DN]),
        ("noreply@example.com", [SHORT_DN]),
    ],
)
def test_everything_else_is_pruned_as_before(db_conn, name, aliases):
    _add(db_conn, "e1", name, aliases)
    assert _prune(db_conn) == ({"e1"}, set())


def test_other_types_are_pruned_as_before(db_conn):
    _add(db_conn, "e1", FRAGMENT_DN, [FRAGMENT_DN], kind="reference")
    assert _prune(db_conn) == ({"e1"}, set())


def test_a_real_name_is_not_counted_as_kept(db_conn):
    _add(db_conn, "p1", "Dana Brook", [SHORT_DN])
    assert _prune(db_conn) == (set(), set())


@pytest.mark.parametrize("confirm", [[], ["--confirm"]])
@pytest.mark.parametrize("with_junk", [True, False])
def test_command_prints_the_number_of_kept_people(db_conn, db_path, confirm, with_junk):
    _add(db_conn, "p1", FRAGMENT_DN, [FRAGMENT_DN])
    _add(db_conn, "p2", "jexample", [SHORT_DN])
    if with_junk:
        _add(db_conn, "e1", "Build Bot")
    args = ["entity", "prune", "--non-person", *confirm, "--home", str(db_path.parent)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Kept 2 person(s) known only by an Exchange directory name." in result.output
    assert _ids(db_conn) == {"p1", "p2"} | ({"e1"} if with_junk and not confirm else set())
