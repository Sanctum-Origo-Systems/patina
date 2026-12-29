"""People with surnames like Head or Press are not turned into organizations (#769).

All people, organisations and identifiers are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from patina.adapters.outlook_mcp import OutlookMcpAdapter
from patina.cli import app
from patina.extraction import extract_sender_entity
from patina.ingest import ingest_live
from patina.maintenance import (
    _ORG_SUFFIX_WORDS,
    _ROLE_NOUNS,
    _SURNAME_WORDS,
    is_organization,
    retype_organization_entities,
    store_snapshot_token,
)
from patina.models import CalendarEvent, ChatMessage

CUT_OFF = "/o=ExampleOrg/ou=Exchange Administrative Group"
DN = f"{CUT_OFF} (FYDIBOHF23SPDLT)/cn=Recipients/cn={'b' * 32}-1a2b3c4d-5e"
SLACK_ID = "U0EXAMPLE1"
TEXT = "The quick brown fox — über"


def _add(conn, eid, name, aliases=(), *, kind="person", is_owner=0):
    conn.execute(
        "INSERT INTO entities"
        " (id, type, name, aliases, metadata, first_seen, last_seen, decay_rate, is_owner)"
        " VALUES (?, ?, ?, ?, '{}', '2026-01-01', '2026-01-01', 0.02, ?)",
        (eid, kind, name, json.dumps(list(aliases)), is_owner),
    )
    conn.commit()


def _add_message(conn, eid, metadata):
    conn.execute(
        "INSERT INTO observations"
        " (id, source, channel_id, timestamp, ingested_at, sender_entity_id, text, metadata,"
        "  outcome) VALUES"
        " (?, 'outlook_mcp_email', 'email:conv-1', 1.0, '', ?, ?, ?, 'RETAIN_AND_EXTRACT')",
        (f"obs-{eid}", eid, TEXT, json.dumps(metadata)),
    )
    conn.commit()


def _types(conn):
    return {r["id"]: r["type"] for r in conn.execute("SELECT id, type FROM entities")}


def _retype(conn):
    """Preview and real run must agree. Returns the retyped and the kept IDs."""
    before = _types(conn)
    preview = retype_organization_entities(conn, dry_run=True)
    assert _types(conn) == before
    real = retype_organization_entities(conn, snapshot_token=store_snapshot_token(conn))
    assert real == preview
    retyped = {e["id"] for e in real["entities"]}
    after = _types(conn)
    assert {eid for eid in after if after[eid] != before[eid]} == retyped
    assert real["retyped"] == len(retyped)
    assert retype_organization_entities(conn)["retyped"] == 0
    return retyped, {e["id"] for e in real["kept"]}


# --- retype ---


@pytest.mark.parametrize(
    ("name", "aliases"),
    [
        ("Robin Head", [SLACK_ID, f"slack:{SLACK_ID}"]),
        ("Kim Press", ["kim.press@example.com"]),
        ("Dana Chief", [DN]),
        ("Dana Chief", [DN.upper()]),
        ("ROBIN HEAD", ["robin.head@example.com"]),
        ("Dana Maria Council", [SLACK_ID]),
        ("Kim Press.", ["kim.press@example.com"]),
    ],
)
def test_retype_keeps_a_person_with_a_surname_word(db_conn, name, aliases):
    _add(db_conn, "p1", name, aliases)
    assert _retype(db_conn) == (set(), {"p1"})


@pytest.mark.parametrize(
    ("name", "aliases"),
    [
        # Nothing identifies a person.
        ("Example Press", []),
        ("Example Press", ["Example Press", CUT_OFF]),
        ("Example Press", ["newsletter@example.com"]),
        ("Example Press", ["no-reply@example.com"]),
        # A clear word decides, whatever the record holds.
        ("Example Foundation", ["contact@example.com"]),
        ("Example Services LLC", [SLACK_ID]),
        ("Weekly Newsletter", [DN]),
        ("Sales Director", ["sales.director@example.com"]),
        # The word before it is one of an organization, too.
        ("Example Research Council", ["research.council@example.com"]),
        ("Department Head", [SLACK_ID]),
        ("Support Center", ["support.center@example.com"]),
        # Longer than a person's name.
        ("The Example Valley Press", ["contact@example.com"]),
    ],
)
def test_retype_still_retypes_organizations(db_conn, name, aliases):
    _add(db_conn, "o1", name, aliases)
    assert _retype(db_conn) == ({"o1"}, set())


def test_retype_uses_the_directory_name_in_the_messages(db_conn):
    """Outlook sends the DN next to the name, so it is stored with the message only."""
    _add(db_conn, "p1", "Robin Head", ["Robin Head"])
    _add_message(db_conn, "p1", {"sender_dn": DN})
    _add(db_conn, "o1", "Example Press", ["Example Press"])
    _add_message(db_conn, "o1", {"sender_dn": CUT_OFF})
    assert _retype(db_conn) == ({"o1"}, {"p1"})


def test_retype_leaves_everyone_else_alone(db_conn):
    _add(db_conn, "p1", "Dana Brook", [SLACK_ID])
    _add(db_conn, "me", "Robin Head", ["U0EXAMPLE2"], is_owner=1)
    _add(db_conn, "o1", "Kim Press", ["kim.press@example.com"], kind="organization")
    assert _retype(db_conn) == (set(), set())


def test_retype_command_lists_who_it_kept(db_conn, db_path):
    _add(db_conn, "p1", "Robin Head", [SLACK_ID])
    _add(db_conn, "p2", "Kim Press", ["kim.press@example.com"])

    def run(*args):
        result = CliRunner().invoke(app, ["entity", "retype", "--home", str(db_path.parent), *args])
        assert result.exit_code == 0, result.output
        return result.output

    listed = "Could be a surname, left unchanged: 2 person(s):\n  Kim Press\n  Robin Head\n"
    output = run()
    assert listed in output
    assert "No person entities to retype as organization." in output

    _add(db_conn, "o1", "Example Press")
    assert "Would retype 1 entity(ies) to organization:\n  Example Press\n" in run()
    output = run("--confirm")
    assert listed in output
    assert "Retyped 1 entity(ies) to organization:\n  Example Press\n" in output
    assert _types(db_conn) == {"p1": "person", "p2": "person", "o1": "organization"}


# --- The word lists ---


def test_surname_words_are_part_of_the_existing_lists():
    assert _SURNAME_WORDS <= _ORG_SUFFIX_WORDS | _ROLE_NOUNS


@pytest.mark.parametrize("word", sorted(_ORG_SUFFIX_WORDS | _ROLE_NOUNS))
def test_every_word_without_an_identifier_is_as_before(word):
    name = f"Example {word.capitalize()}"
    assert is_organization(name) is True
    assert extract_sender_entity(name, name, source_family="outlook").type == "organization"


# --- Ingest ---


class SlackPort:
    platform = "slack_mcp"

    def __init__(self, name):
        self.name = name

    def list_dm_messages(self, since):
        return [
            ChatMessage(
                user_id=SLACK_ID,
                text=TEXT,
                timestamp=1781651078.0,
                channel_id="D00000DM001",
                user_name=self.name,
                sender_slack_id=SLACK_ID,
            )
        ]

    def list_mentions(self, since):
        return []

    def list_channel_messages(self, channel_id, since):
        return []

    def get_thread(self, channel_id, thread_id):
        return []


class CalendarPort:
    platform = "outlook_mcp"

    def __init__(self, organizer):
        self.organizer = organizer

    def list_events(self, start, end):
        return [
            CalendarEvent(
                id="AAMkCAL001",
                subject="The quick brown fox",
                start=1781600000.0,
                end=1781601800.0,
                organizer=self.organizer,
            )
        ]


def _outlook_port(**item):
    """An Outlook inbox with one item, read through the real adapter."""
    inbox = [
        {
            "id": "AAMkEXAMPLE1",
            "subject": "The quick brown fox",
            "receivedDateTime": datetime.now(UTC).isoformat(),
            "bodyPreview": TEXT,
            "conversationId": "conv-1",
            "toRecipients": [{"name": "Ortiz, Sam", "email": "sam.ortiz@example.com"}],
            **item,
        }
    ]

    def call_tool(tool, arguments=None, **kwargs):
        text = json.dumps(inbox) if tool == "email_inbox" else "[]"
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])

    return OutlookMcpAdapter(SimpleNamespace(call_tool=call_tool))


def _ingest(db_path, port, source):
    stats = ingest_live(port=port, source=source, home=db_path.parent)
    assert stats["messages_inserted"] == 1


def _sender(conn):
    (row,) = conn.execute(
        "SELECT e.id, e.type, e.name, e.aliases FROM observations o"
        " JOIN entities e ON e.id = o.sender_entity_id"
    ).fetchall()
    return row


@pytest.mark.parametrize("name", ["Robin Head", "Head, Robin", "Head, Robin (Example)"])
def test_slack_sender_with_a_surname_word_is_a_person(db_conn, db_path, name):
    _ingest(db_path, SlackPort(name), "slack_mcp")
    sender = _sender(db_conn)
    assert (sender["type"], sender["name"]) == ("person", "Robin Head")


@pytest.mark.parametrize(
    "item",
    [
        {"from": {"name": "Head, Robin (Example)", "email": "robin.head@example.com"}},
        {"from": {"name": "Robin Head", "email": DN}},
        # The live shape: a display name, with the DN next to it.
        {"senders": ["Head, Robin (Example)", DN]},
    ],
)
def test_outlook_sender_with_a_surname_word_is_a_person(db_conn, db_path, item):
    _ingest(db_path, _outlook_port(**item), "outlook_mcp_email")
    sender = _sender(db_conn)
    assert (sender["type"], sender["name"]) == ("person", "Robin Head")
    # What ingest stored as a person stays one.
    assert _retype(db_conn) == (set(), {sender["id"]})


def test_the_directory_name_next_to_the_sender_is_not_stored_as_an_alias(db_conn, db_path):
    """It only tells a person from an organization. Matching doesn't change (#769)."""
    _ingest(db_path, _outlook_port(senders=["Head, Robin", DN]), "outlook_mcp_email")
    assert DN not in json.loads(_sender(db_conn)["aliases"])


@pytest.mark.parametrize(
    "item",
    [
        {"senders": ["Example Press"]},
        {"senders": ["Example Press", CUT_OFF]},
        {"from": {"name": "Example Foundation", "email": "contact@example.com"}},
        {"from": {"name": "Example Services LLC", "email": "contact@example.com"}},
        {"from": {"name": "Example Press", "email": "newsletter@example.com"}},
        {"from": {"name": "Example Research Council", "email": "contact@example.com"}},
    ],
)
def test_outlook_organizations_are_as_before(db_conn, db_path, item):
    _ingest(db_path, _outlook_port(**item), "outlook_mcp_email")
    assert _sender(db_conn)["type"] == "organization"


def test_calendar_organizer_known_by_name_only_is_as_before(db_conn, db_path):
    _ingest(db_path, CalendarPort("Robin Head"), "outlook_mcp_calendar")
    assert _sender(db_conn)["type"] == "organization"


def test_a_later_message_does_not_change_a_stored_type(db_conn, db_path):
    _ingest(db_path, _outlook_port(senders=["Robin Head", DN]), "outlook_mcp_email")
    ingest_live(port=CalendarPort("Robin Head"), source="outlook_mcp_calendar", home=db_path.parent)
    rows = db_conn.execute("SELECT type FROM entities WHERE name = 'Robin Head'").fetchall()
    assert [r["type"] for r in rows] == ["person"]
