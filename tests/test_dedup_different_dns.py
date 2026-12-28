"""dedup never puts two full Exchange DNs on one person (#757).

All people, organisations and DNs are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import itertools
import json

import pytest
from typer.testing import CliRunner

from patina.cli import app
from patina.graph import dn_keys, insert_observation
from patina.maintenance import dedup_entities, find_dedup_candidates, store_snapshot_token
from patina.models import Observation

R = "/o=ExampleOrg/ou=Exchange Administrative Group (FYDIBOHF23SPDLT)/cn=Recipients"
G1 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
G2 = "b" * 32
DN1 = f"{R}/cn={G1}-dbrook"
DN2 = f"{R}/cn={G2}-1a2b3c4d-5e"
S1 = "slack:U0EXAMPLE1"
EMAIL = "dana@example.com"
REASON = "different full DNs"


def _add(conn, eid, name, aliases=(), *, sender=True):
    conn.execute(
        "INSERT INTO entities"
        " (id, type, name, aliases, metadata, first_seen, last_seen, decay_rate, is_owner)"
        " VALUES (?, 'person', ?, ?, '{}', '2026-01-01', '2026-01-01', 0.02, 0)",
        (eid, name, json.dumps(list(aliases))),
    )
    if sender:
        insert_observation(
            conn,
            Observation(
                id=f"obs-{eid}",
                source="outlook_mcp_email",
                channel_id="C001",
                timestamp=1000.0,
                sender_entity_id=eid,
                thread_id=None,
                text="The quick brown fox — über",
            ),
        )
    conn.commit()


def _state(conn):
    return {
        r["id"]: (r["name"], sorted(json.loads(r["aliases"])))
        for r in conn.execute("SELECT id, name, aliases FROM entities")
    }


def _pairs(result):
    return {frozenset((m["keep_id"], m["drop_id"])) for m in result["merges"]}


def _dedup(conn):
    """Preview, apply, and apply again. The first two agree and the last does nothing."""
    before = _state(conn)
    dns_before = {eid: dn_keys([n, *a]) for eid, (n, a) in before.items()}
    preview = dedup_entities(conn, dry_run=True)
    assert _state(conn) == before
    result = dedup_entities(conn, snapshot_token=store_snapshot_token(conn))
    assert _pairs(result) == _pairs(preview)
    after = _state(conn)
    for eid, (name, aliases) in after.items():
        assert len(dn_keys([name, *aliases])) <= max(1, len(dns_before[eid]))
    again = dedup_entities(conn, snapshot_token=store_snapshot_token(conn))
    assert again["merges"] == []
    assert _state(conn) == after
    return result


def _reviewed(result, reason=REASON):
    return {r["id"] for r in result["needs_review"] if r.get("reason") == reason}


def test_same_name_with_different_dns_goes_to_review(db_conn):
    _add(db_conn, "p1", "Dana Brook", [DN1])
    _add(db_conn, "p2", "Dana Brook", [DN2])
    result = _dedup(db_conn)
    assert result["merges"] == []
    assert _reviewed(result) == {"p1", "p2"}


@pytest.mark.parametrize("order", list(itertools.permutations(["p1", "p2", "p3"])))
def test_a_third_record_without_a_dn_never_joins_them(db_conn, order):
    aliases = {"p1": [DN1], "p2": [DN2], "p3": []}
    for eid in order:
        _add(db_conn, eid, "Dana Brook", aliases[eid])
    result = _dedup(db_conn)
    # Nothing says which of the two the third one is, so it is not merged by chance.
    assert result["merges"] == []
    assert _reviewed(result) == {"p1", "p2", "p3"}


@pytest.mark.parametrize("order", list(itertools.permutations(["p1", "p2", "p3"])))
def test_a_third_record_does_not_bridge_two_different_matches(db_conn, order):
    records = {
        "p1": ("Dana Brook", [DN1]),
        "p2": ("Dana Example", [DN2, EMAIL]),
        "p3": ("Dana Brook", [EMAIL]),
    }
    for eid in order:
        _add(db_conn, eid, *records[eid])
    result = _dedup(db_conn)
    assert frozenset(("p1", "p2")) not in _pairs(result)
    assert _reviewed(result)


def test_one_dn_and_no_dn_are_still_merged(db_conn):
    _add(db_conn, "p1", "Dana Brook", [DN1])
    _add(db_conn, "p2", "Dana Brook")
    result = _dedup(db_conn)
    assert _pairs(result) == {frozenset(("p1", "p2"))}
    assert _reviewed(result) == set()


def test_same_dn_in_other_case_is_no_conflict(db_conn):
    _add(db_conn, "p1", "Dana Brook", [DN1])
    _add(db_conn, "p2", "Dana Brook", [DN1.upper()])
    result = _dedup(db_conn)
    assert _pairs(result) == {frozenset(("p1", "p2"))}
    assert _reviewed(result) == set()


def test_same_dn_still_joins_next_to_a_namesake(db_conn):
    _add(db_conn, "p1", "Dana Brook", [DN1])
    _add(db_conn, "p2", "Dana Brook", [DN2])
    _add(db_conn, "p3", "Dana Brook", [DN1.upper()])
    result = _dedup(db_conn)
    assert _pairs(result) == {frozenset(("p1", "p3"))}


def test_handle_shape_with_different_dns_goes_to_review(db_conn):
    _add(db_conn, "p1", "dbrook", [DN1, "dbrook"])
    _add(db_conn, "p2", "Dana Brook", [DN2, "dbrook"])
    result = _dedup(db_conn)
    assert result["merges"] == []
    assert "p1" in _reviewed(result)


def test_handle_shape_with_one_dn_is_still_merged(db_conn):
    _add(db_conn, "p1", "dbrook", ["dbrook"])
    _add(db_conn, "p2", "Dana Brook", [DN2, "dbrook"])
    assert _pairs(_dedup(db_conn)) == {frozenset(("p1", "p2"))}


@pytest.mark.parametrize("shared", [EMAIL, S1])
def test_first_name_shape_with_different_dns_goes_to_review(db_conn, shared):
    _add(db_conn, "p1", "Dana", [DN1, shared])
    _add(db_conn, "p2", "Dana Brook", [DN2, shared])
    result = _dedup(db_conn)
    assert result["merges"] == []
    assert "p1" in _reviewed(result)


def test_shared_slack_id_among_drops_with_different_dns(db_conn):
    """_pre_merge_slack_drops folds drops that share a Slack ID."""
    _add(db_conn, "p1", "Dana Brook", [S1])
    _add(db_conn, "p2", "dbrook", [S1, DN1])
    _add(db_conn, "p3", "U0EXAMPLE1", [S1, DN2])
    result = _dedup(db_conn)
    assert frozenset(("p2", "p3")) not in _pairs(result)


@pytest.mark.parametrize("name", ["Dana Brook", "/O=SINK/mixed"])
def test_a_record_with_two_dns_is_never_part_of_a_merge(db_conn, name):
    _add(db_conn, "mixed", name, [DN1, DN2, S1])
    _add(db_conn, "p2", "Dana Brook", [DN1])
    _add(db_conn, "p3", "Dana Brook", [S1])
    result = _dedup(db_conn)
    assert not any("mixed" in pair for pair in _pairs(result))
    assert _reviewed(result, "multiple full DNs") == {"mixed"}


def test_records_are_checked_again_right_before_each_merge(db_conn, monkeypatch):
    """A plan made from older records must not put a second DN on anyone."""
    from patina import maintenance

    for i, (name, aliases) in enumerate(
        [("Dana Brook", []), ("Dana Brook", [DN1]), ("Dana Brook", [DN2])]
    ):
        _add(db_conn, f"p{i}", name, aliases)
    rows = [
        {"id": f"p{i}", "name": "Dana Brook", "aliases": a} for i, a in enumerate([[], [DN1], []])
    ]
    plan = {
        "candidates": [{"keep": rows[0], "drop": rows[1:], "match_identifier": "dana brook"}],
        "needs_review": [],
    }
    for dry_run in (True, False):
        monkeypatch.setattr(
            maintenance, "find_dedup_candidates", lambda conn: json.loads(json.dumps(plan))
        )
        result = dedup_entities(
            db_conn, dry_run=dry_run, snapshot_token=store_snapshot_token(db_conn)
        )
        assert _pairs(result) == {frozenset(("p0", "p1"))}
        assert _reviewed(result) == {"p2"}


def test_command_lists_the_reason(db_conn, db_path):
    _add(db_conn, "p1", "Dana Brook", [DN1])
    _add(db_conn, "p2", "Dana Brook", [DN2])
    result = CliRunner().invoke(app, ["entity", "dedup", "--home", str(db_path.parent)])
    assert result.exit_code == 0
    assert result.output.count(f"needs review: {REASON}") == 2


def test_each_record_is_listed_once(db_conn):
    for i, dn in enumerate([DN1, DN2, f"{R}/cn={'c' * 32}-dana"]):
        _add(db_conn, f"p{i}", "Dana Brook", [dn, "dana.brook"])
    review = find_dedup_candidates(db_conn)["needs_review"]
    assert sorted(r["id"] for r in review) == ["p0", "p1", "p2"]
