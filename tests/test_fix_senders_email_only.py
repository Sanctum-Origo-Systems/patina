"""fix-senders keeps people who are known only by an email address (#764).

All people, organisations and addresses are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from patina.cli import app
from patina.graph import insert_observation
from patina.ingest import outlook_relevance
from patina.maintenance import fix_junk_senders, is_automated_address
from patina.models import Observation
from patina.store import connect

CUT_OFF = "/o=ExampleOrg/ou=Exchange Administrative Group"
FULL_DN = f"{CUT_OFF} (FYDIBOHF23SPDLT)/cn=Recipients/cn=0a1b2c3d4e5f60718293a4b5c6d7e8f9-jexample"
SINK = "/O=SINK/0a1b2c3d"

PERSONAL = [
    "jordan.example@example.com",
    "jexample@example.com",
    "j.example-smith@example.co.uk",
    "JORDAN@EXAMPLE.COM",
    # Real words of automated senders, but only as a part of the name.
    "newson@example.com",
    "alertson@example.com",
    "listerman@example.com",
    "newsletterman@example.com",
    "bottomley@example.com",
]
AUTOMATED = [
    "no-reply@example.com",
    "noreply@example.com",
    "notifications@example.com",
    "mailer-daemon@example.com",
    "alerts@example.com",
    "team-updates@example.com",
]
# Recognized since #764, in ingest too.
ADDED = [
    "NoReply@example.com",
    "NO-REPLY@EXAMPLE.COM",
    "no_reply@example.com",
    "tool-noreply@example.com",
    "newsletter@example.com",
    "weekly.newsletters@example.com",
]
UNCLEAR = ["platform-team@example.com", "info@example.com", "reply@example.com"]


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
        r["id"]: (r["type"], r["name"], sorted(json.loads(r["aliases"])))
        for r in conn.execute("SELECT id, type, name, aliases FROM entities")
    }


def _senders(conn):
    return {r["id"]: r["sender_entity_id"] for r in conn.execute("SELECT * FROM observations")}


def _fix(conn):
    """Preview, apply, and preview again. The first two agree and the last proposes nothing."""
    before, senders = _state(conn), _senders(conn)
    preview = fix_junk_senders(conn, dry_run=True)
    assert (_state(conn), _senders(conn)) == (before, senders)
    result = fix_junk_senders(conn)
    assert result == preview
    assert _senders(conn).keys() == senders.keys()
    assert set(_senders(conn).values()) <= _state(conn).keys()
    again = fix_junk_senders(conn, dry_run=True)
    assert again["merged"] == again["retyped"] == []
    return result


def _ids(entries):
    return [e["id"] for e in entries]


@pytest.mark.parametrize("address", PERSONAL + UNCLEAR)
def test_person_known_only_by_an_address_stays(db_conn, address):
    _add(db_conn, "a", address, [address])
    before = _state(db_conn)
    result = _fix(db_conn)
    assert _state(db_conn) == before
    assert result["email_only"] == [{"id": "a", "name": address}]


@pytest.mark.parametrize("address", AUTOMATED + ADDED)
def test_automated_address_is_retyped(db_conn, address):
    _add(db_conn, "a", address, [address])
    result = _fix(db_conn)
    assert _ids(result["retyped"]) == ["a"]
    assert result["email_only"] == []
    assert _state(db_conn)["a"][0] == "reference"


@pytest.mark.parametrize("address", ["dana@example.com", "no-reply@example.com"])
def test_address_that_leads_to_one_other_person_is_still_merged(db_conn, address):
    _add(db_conn, "a", address, [address])
    _add(db_conn, "b", "Dana Brook", [address], sender=False)
    result = _fix(db_conn)
    assert [(m["junk_id"], m["target_id"]) for m in result["merged"]] == [("a", "b")]
    assert result["email_only"] == result["retyped"] == []
    assert _senders(db_conn) == {"obs-a": "b"}


@pytest.mark.parametrize(
    "aliases",
    [[], ["dana@example.com"], [CUT_OFF], [FULL_DN], ["slack:U0EXAMPLE1", "slack:U0EXAMPLE2"]],
    ids=["none", "address", "cut-off DN", "full DN", "two Slack IDs"],
)
@pytest.mark.parametrize("name", [SINK, SINK.lower()])
def test_sink_label_is_left_alone_and_counted(db_conn, name, aliases):
    _add(db_conn, "sink", name, aliases)
    _add(db_conn, "b", "Dana Brook", ["dana@example.com", FULL_DN], sender=False)
    before = _state(db_conn)
    result = _fix(db_conn)
    assert _state(db_conn) == before
    assert _ids(result["split_needed"]) == ["sink"]
    assert result["cut_off"] == result["possibly_same"] == []


@pytest.mark.parametrize("sink_sends", [True, False])
@pytest.mark.parametrize("name", ["dana@example.com", FULL_DN])
def test_nobody_is_merged_into_a_sink_label(db_conn, name, sink_sends):
    _add(db_conn, "a", name, [name])
    _add(db_conn, "sink", SINK, [name], sender=sink_sends)
    before = _state(db_conn)
    result = _fix(db_conn)
    assert _state(db_conn) == before
    assert result["merged"] == result["retyped"] == []


@pytest.mark.parametrize("junk", ["alerts@example.com", CUT_OFF])
def test_person_is_not_merged_into_a_junk_record(db_conn, junk):
    """The merged record would be a sender with a junk name, and the next run would retype it."""
    _add(db_conn, "a", "dana@example.com")
    _add(db_conn, "junk", junk, ["dana@example.com"], sender=False)
    before = _state(db_conn)
    result = _fix(db_conn)
    assert _state(db_conn) == before
    assert _ids(result["email_only"]) == ["a"]


def test_cut_off_name_without_a_full_dn_is_still_retyped(db_conn):
    _add(db_conn, "a", CUT_OFF)
    assert _ids(_fix(db_conn)["retyped"]) == ["a"]


def test_address_next_to_a_full_dn_follows_the_dn_rules(db_conn):
    _add(db_conn, "a", "no-reply@example.com", [FULL_DN])
    result = _fix(db_conn)
    assert result["retyped"] == result["email_only"] == []


@pytest.mark.parametrize("address", PERSONAL + UNCLEAR)
def test_ingest_still_keeps_direct_mail_from_people(address):
    assert not is_automated_address(address)
    assert _relevance(address).reason == "direct"


@pytest.mark.parametrize("address", AUTOMATED + ADDED)
def test_ingest_drops_automated_mail(address):
    assert _relevance(address).reason == "bot_or_list"


def _relevance(sender):
    owner = {"name": "Owner, Jane", "email": "jane.owner@example.com"}
    facts = {"to": [owner], "sender_key": sender}
    return outlook_relevance(facts, owner_identifiers={"jane.owner@example.com", "owner, jane"})


def test_cli_lists_the_addresses(db_path):
    conn = connect(db_path)
    _add(conn, "a", "jordan.example@example.com")
    _add(conn, "b", "platform-team@example.com")
    _add(conn, "c", "no-reply@example.com")
    _add(conn, "d", SINK)
    conn.close()
    for args, mode in ([], "Would apply"), (["--confirm"], "Applied"):
        result = CliRunner().invoke(
            app, ["entity", "fix-senders", *args, "--home", str(db_path.parent)]
        )
        assert result.exit_code == 0, result.output
        assert (
            "Known only by an email address, left unchanged: 2 person(s):\n"
            "  jordan.example@example.com\n"
            "  platform-team@example.com\n"
        ) in result.output
        assert "Several people in one record, left unchanged: 1 entity(ies)." in result.output
        assert f"{mode} 1 retype(s):\n  no-reply@example.com → reference" in result.output
