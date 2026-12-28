"""fix-senders never drops or mixes up people known by a full Exchange DN (#751).

All people, organisations and DNs are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from patina.cli import app
from patina.graph import insert_observation
from patina.maintenance import fix_junk_senders
from patina.models import Observation
from patina.store import connect

CUT_OFF = "/o=ExampleOrg/ou=Exchange Administrative Group"
R = f"{CUT_OFF} (FYDIBOHF23SPDLT)/cn=Recipients"
G1 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
G2 = "b" * 32
FRAGMENT_DN = f"{R}/cn={G1}-1a2b3c4d-5e"
SHORT_DN = f"{R}/cn={G1}-jexample"
OTHER_DN = f"{R}/cn={G2}-jexample"
EMAIL = "jordan@example.com"
NOTHING = {
    "merged": [],
    "retyped": [],
    "split_needed": [],
    "possibly_same": [],
    "cut_off": [],
    "email_only": [],
}


def _add(conn, eid, name, aliases=(), *, sender=True, kind="person", owner=0, seen="2026-01-01"):
    conn.execute(
        "INSERT INTO entities"
        " (id, type, name, aliases, metadata, first_seen, last_seen, decay_rate, is_owner)"
        " VALUES (?, ?, ?, ?, '{}', ?, ?, 0.02, ?)",
        (eid, kind, name, json.dumps(list(aliases)), seen, seen, owner),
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
        r["id"]: (r["type"], r["name"], sorted(json.loads(r["aliases"])))
        for r in conn.execute("SELECT id, type, name, aliases FROM entities")
    }


def _fix(conn):
    """Preview, apply, and apply again. The first two agree and the last does nothing."""
    before = _state(conn)
    preview = fix_junk_senders(conn, dry_run=True)
    assert _state(conn) == before
    result = fix_junk_senders(conn)
    assert result == preview
    after = _state(conn)
    again = fix_junk_senders(conn)
    assert again["merged"] == again["retyped"] == []
    assert _state(conn) == after
    return result


def _merges(result):
    return {m["junk_id"]: m["target_id"] for m in result["merged"]}


@pytest.mark.parametrize("aliases", [[FRAGMENT_DN], [FRAGMENT_DN, "Brook, Dana (Example)"]])
def test_person_known_by_full_dn_is_left_alone(db_conn, aliases):
    _add(db_conn, "a", FRAGMENT_DN, aliases)
    before = _state(db_conn)
    assert _fix(db_conn) == NOTHING
    assert _state(db_conn) == before


@pytest.mark.parametrize("held", [["jexample"], ["jexample", OTHER_DN]])
def test_short_name_alone_is_only_a_suggestion(db_conn, held):
    _add(db_conn, "a", SHORT_DN, [SHORT_DN])
    _add(db_conn, "b", "Robin Sample", held, sender=False)
    before = _state(db_conn)
    result = _fix(db_conn)
    assert _state(db_conn) == before
    assert result["possibly_same"] == [
        {"id": "a", "name": SHORT_DN, "others": [{"id": "b", "shares_full_dn": False}]}
    ]


def test_full_name_alone_is_only_a_suggestion(db_conn):
    _add(db_conn, "a", FRAGMENT_DN, [FRAGMENT_DN, "Brook, Dana"])
    _add(db_conn, "b", "Dana Brook", sender=False)
    result = _fix(db_conn)
    assert result["merged"] == []
    assert [p["others"] for p in result["possibly_same"]] == [
        [{"id": "b", "shares_full_dn": False}]
    ]


@pytest.mark.parametrize("name", ["Robin Sample", SHORT_DN.upper()])
def test_same_full_dn_in_another_case_is_merged(db_conn, name):
    _add(db_conn, "a", SHORT_DN, [SHORT_DN], seen="2026-01-02")
    _add(db_conn, "b", name, [SHORT_DN.upper()])
    assert _merges(_fix(db_conn)) == {"a": "b"}
    row = db_conn.execute("SELECT sender_entity_id FROM observations WHERE id = 'obs-a'")
    assert row.fetchone()[0] == "b"


def test_same_email_address_is_merged(db_conn):
    _add(db_conn, "a", FRAGMENT_DN, ["Jordan@Example.com"])
    _add(db_conn, "b", "Jordan Example", [EMAIL], sender=False)
    assert _merges(_fix(db_conn)) == {"a": "b"}


def test_email_address_at_the_end_of_the_dn_is_merged(db_conn):
    _add(db_conn, "a", f"{R}/cn={EMAIL}")
    _add(db_conn, "b", "Jordan Example", [EMAIL], sender=False)
    assert _merges(_fix(db_conn)) == {"a": "b"}


def test_same_mailbox_name_in_another_domain_is_not_merged(db_conn):
    _add(db_conn, "a", f"{R}/cn={EMAIL}")
    _add(db_conn, "b", "Jordan Example", ["jordan@example.org", "jordan"], sender=False)
    assert _fix(db_conn)["merged"] == []


@pytest.mark.parametrize(
    "held",
    [[EMAIL, OTHER_DN], [EMAIL, "slack:W0EXAMPLE2"]],
    ids=["another full DN", "another Slack ID"],
)
def test_same_email_with_a_conflicting_id_is_not_merged(db_conn, held):
    _add(db_conn, "a", SHORT_DN, [EMAIL, "slack:W0EXAMPLE1"])
    _add(db_conn, "b", "Robin Sample", held, sender=False)
    result = _fix(db_conn)
    assert result["merged"] == []
    assert [o["id"] for o in result["possibly_same"][0]["others"]] == ["b"]


def test_two_dns_behind_one_shared_address_are_not_merged(db_conn):
    """Merging both would put two people on the holder of the shared address."""
    _add(db_conn, "a", SHORT_DN, [EMAIL])
    _add(db_conn, "b", OTHER_DN, [EMAIL])
    _add(db_conn, "c", "Front Desk", [EMAIL], sender=False)
    result = _fix(db_conn)
    assert result["merged"] == result["retyped"] == []


def test_address_held_by_two_people_is_not_merged(db_conn):
    _add(db_conn, "a", SHORT_DN, [EMAIL])
    _add(db_conn, "b", "Robin Sample", [EMAIL], sender=False)
    _add(db_conn, "c", "Jordan Example", [EMAIL], sender=False)
    result = _fix(db_conn)
    assert result["merged"] == []
    assert [o["id"] for o in result["possibly_same"][0]["others"]] == ["b", "c"]


def test_records_with_one_dn_follow_each_other_to_the_address_holder(db_conn):
    _add(db_conn, "a", SHORT_DN)
    _add(db_conn, "b", SHORT_DN.upper(), [EMAIL], seen="2026-01-02")
    _add(db_conn, "c", "Jordan Example", [EMAIL], sender=False)
    assert _merges(_fix(db_conn)) == {"a": "c", "b": "c"}


def test_cut_off_name_with_a_full_dn_is_left_for_the_repair(db_conn):
    _add(db_conn, "a", CUT_OFF, [CUT_OFF, FRAGMENT_DN])
    result = _fix(db_conn)
    assert result == {**NOTHING, "cut_off": [{"id": "a", "name": CUT_OFF}]}


@pytest.mark.parametrize("matches", [0, 1, 2])
def test_a_record_of_several_people_is_never_merged_or_retyped(db_conn, matches):
    _add(db_conn, "sink", CUT_OFF, [SHORT_DN, f"{R}/cn={G2}-rstone", EMAIL])
    for i, handle in enumerate(["jexample", "rstone"][:matches]):
        _add(db_conn, f"p{i}", ["Jordan Example", "Riley Stone"][i], [handle], sender=False)
    before = _state(db_conn)
    result = _fix(db_conn)
    assert _state(db_conn) == before
    assert result["split_needed"] == [{"id": "sink", "name": CUT_OFF, "target_count": matches}]


def test_nobody_is_merged_into_a_record_of_several_people(db_conn):
    _add(db_conn, "a", SHORT_DN, [EMAIL])
    _add(db_conn, "sink", CUT_OFF, [SHORT_DN, OTHER_DN, EMAIL], sender=False)
    result = _fix(db_conn)
    assert result["merged"] == []
    assert result["possibly_same"][0]["others"] == [{"id": "sink", "shares_full_dn": True}]


def test_bare_email_and_cut_off_names_without_a_full_dn(db_conn):
    _add(db_conn, "a", EMAIL)
    _add(db_conn, "b", "Jordan", sender=False)
    _add(db_conn, "c", "nobody@example.com")
    _add(db_conn, "d", CUT_OFF)
    result = _fix(db_conn)
    assert _merges(result) == {"a": "b"}
    assert [r["id"] for r in result["email_only"]] == ["c"]
    assert [r["id"] for r in result["retyped"]] == ["d"]


def test_cli_lists_the_pair_and_changes_nothing(db_path):
    conn = connect(db_path)
    _add(conn, "a", SHORT_DN, [SHORT_DN])
    _add(conn, "b", "Robin Sample", ["jexample"], sender=False)
    _add(conn, "c", CUT_OFF, [FRAGMENT_DN])
    before = _state(conn)
    conn.close()
    for args in ([], ["--confirm"]):
        result = CliRunner().invoke(
            app, ["entity", "fix-senders", *args, "--home", str(db_path.parent)]
        )
        assert result.exit_code == 0, result.output
        assert "Possibly the same person, not merged: 1" in result.output
        assert "  a and b (no shared full DN)" in result.output
        assert "repair-dn-names" in result.output
        assert "No junk sender entities found." in result.output
    conn = connect(db_path)
    assert _state(conn) == before
    conn.close()
