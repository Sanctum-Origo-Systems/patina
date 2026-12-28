"""An ID fragment at the end of an Exchange DN is never shown as a person's name (#747).

All people, organisations and DNs are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from patina.adapters.outlook_mcp import OutlookMcpAdapter
from patina.cli import app
from patina.graph import (
    dn_display_label,
    get_entity,
    is_dn_label,
    is_id_fragment,
    resolve_entity_id,
    upsert_entity,
)
from patina.ingest import ingest_live
from patina.maintenance import find_dedup_candidates, merge_entities, repair_dn_names
from patina.models import Entity
from tests.conftest import _seed_identity_entity

CUT_OFF = "/o=ExampleOrg/ou=Exchange Administrative Group"
_RECIPIENTS = f"{CUT_OFF} (FYDIBOHF23SPDLT)/cn=Recipients"
_GUID = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
FRAGMENT = "1a2b3c4d-5e"
DN = f"{_RECIPIENTS}/cn={_GUID}-{FRAGMENT}"
DN_READABLE = f"{_RECIPIENTS}/cn={_GUID}-jexample"
DN_OTHER_PERSON = f"{_RECIPIENTS}/cn={'b' * 32}-rstone"
TEXT = "The quick brown fox — über"

FRAGMENTS = [
    "1a2b3c4d-5e",
    "1A2B3C4D-5E",
    "1a2b3c4d-5",
    "1a2b3c4d-",
    "1a2b3c4d-5e6f-7a",
    "1a2b3c4d-5e6f-7a8b-9c0d-1e2f3a4b5c6d",
    "1a2b3c4d5e6",
    _GUID,
]
NAMES = [
    "jexample",
    "d-brook",
    "facade-bee",
    "deedee-abe",
    "beefcafe-ab",
    "dade2024",
    "abbe85",
    "1a2b3c4d-5g",
    "1a2b3c4d-5e6f7",
    "1a2b3c4d-5e6f-7a8b-9c0d-1e2f3a4b5c6d7",
    f"{_GUID}0",
    "",
]


@pytest.fixture
def run(db_path):
    """Run the repair command on the test store."""

    def _run(*args: str):
        return CliRunner().invoke(
            app, ["entity", "repair-dn-names", "--home", str(db_path.parent), *args]
        )

    return _run


@pytest.fixture
def ingest_outlook(db_path):
    """Ingest one Outlook inbox item through the adapter and ``ingest_live``."""
    count = 0

    def _ingest(email: str, name: str) -> None:
        nonlocal count
        count += 1
        inbox = [
            {
                "id": f"AAMkEXAMPLE{count}",
                "subject": "The quick brown fox",
                "from": {"name": name, "email": email},
                "receivedDateTime": datetime.now(UTC).isoformat(),
                "bodyPreview": f"{TEXT} {count}",
                "conversationId": f"conv-{count}",
                "toRecipients": [{"name": "Ortiz, Sam", "email": "sam.ortiz@example.com"}],
            }
        ]

        def call_tool(tool, arguments=None, **kwargs):
            text = json.dumps(inbox) if tool == "email_inbox" else "[]"
            return SimpleNamespace(isError=False, content=[SimpleNamespace(text=text)])

        port = OutlookMcpAdapter(SimpleNamespace(call_tool=call_tool))
        stats = ingest_live(port=port, source="outlook_mcp_email", home=db_path.parent)
        assert stats["messages_inserted"] == 1

    return _ingest


def _seed(conn, eid, name, aliases):
    _seed_identity_entity(conn, eid, name, aliases)
    conn.commit()


def _stored(conn, eid):
    entity = get_entity(conn, eid)
    return entity.name, sorted(entity.aliases)


def _only_name(conn):
    (row,) = conn.execute("SELECT name FROM entities WHERE type = 'person'").fetchall()
    return row["name"]


def _all_entities(conn):
    return [tuple(r) for r in conn.execute("SELECT * FROM entities ORDER BY id")]


# --- What an ID fragment is ---


@pytest.mark.parametrize("short_name", FRAGMENTS)
def test_fragment_is_not_shown(short_name):
    dn = f"{_RECIPIENTS}/cn={_GUID}-{short_name}"
    assert is_id_fragment(short_name)
    assert dn_display_label(dn) == dn


@pytest.mark.parametrize("short_name", NAMES)
def test_short_name_is_not_a_fragment(short_name):
    assert not is_id_fragment(short_name)


@pytest.mark.parametrize("short_name", [n for n in NAMES if n])
def test_readable_short_name_is_shown(short_name):
    assert dn_display_label(f"{_RECIPIENTS}/cn={_GUID}-{short_name}") == short_name


# --- Ingest ---


@pytest.mark.parametrize("name", [DN, CUT_OFF, ""])
@pytest.mark.parametrize("stored", [None, CUT_OFF, DN])
def test_ingest_never_stores_a_fragment(db_conn, ingest_outlook, stored, name):
    if stored:
        _seed(db_conn, "e1", stored, [CUT_OFF, DN])
    for spelling in (DN, DN.upper(), DN.lower()):
        ingest_outlook(spelling, name)
        assert _only_name(db_conn).casefold() == DN.casefold()

    ingest_outlook(DN, "Dana Brook")

    assert _only_name(db_conn) == "Dana Brook"


def test_ingest_still_shows_a_readable_short_name(db_conn, ingest_outlook):
    ingest_outlook(DN_READABLE, CUT_OFF)
    assert _only_name(db_conn) == "jexample"


def test_known_name_survives_a_message_with_only_the_dn(db_conn, ingest_outlook):
    _seed(db_conn, "e1", "Dana Brook", [DN])
    ingest_outlook(DN, CUT_OFF)
    assert _only_name(db_conn) == "Dana Brook"


# --- A fragment that is already stored as a name ---


def test_stored_fragment_matches_nobody(db_conn, ingest_outlook):
    _seed(db_conn, "e1", FRAGMENT, [DN])
    _seed(db_conn, "e2", "Riley Stone", [FRAGMENT])
    assert is_dn_label(FRAGMENT, [DN])
    assert resolve_entity_id(db_conn, FRAGMENT) == "e2"
    assert find_dedup_candidates(db_conn)["candidates"] == []

    upsert_entity(db_conn, Entity(id="e3", type="person", name="Kai Example", aliases=[FRAGMENT]))
    ingest_outlook(DN, CUT_OFF)

    assert get_entity(db_conn, "e1").aliases == [DN]
    assert db_conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1
    (sender,) = db_conn.execute("SELECT sender_entity_id FROM observations").fetchone()
    assert sender == "e1"


def test_merge_does_not_keep_a_fragment_as_an_alias(db_conn):
    _seed(db_conn, "keep", "Dana Brook", [])
    _seed(db_conn, "drop", FRAGMENT, [DN])
    merge_entities(db_conn, "keep", "drop")
    assert _stored(db_conn, "keep") == ("Dana Brook", [DN])


# --- Repair ---


@pytest.mark.parametrize(
    "name,aliases,expected",
    [
        (CUT_OFF, [CUT_OFF, DN], (DN, [DN])),
        (CUT_OFF, [CUT_OFF, DN, "Brook, Dana (Example)"], ("Dana Brook", None)),
        (CUT_OFF, [CUT_OFF, DN_READABLE], ("jexample", [DN_READABLE])),
        (FRAGMENT, [DN], (DN, [DN])),
        (FRAGMENT.upper(), [DN], (DN, [DN])),
        (FRAGMENT, [CUT_OFF, DN], (DN, [DN])),
        (FRAGMENT, [DN, "Brook, Dana (Example)"], ("Dana Brook", None)),
        (FRAGMENT, [f"slack:{DN}"], (DN, [f"slack:{DN}"])),
    ],
)
def test_confirm_repairs_the_name(db_conn, run, name, aliases, expected):
    _seed(db_conn, "e1", name, aliases)

    first = run("--confirm")

    assert "Repaired 1 entity(ies)" in first.output
    new_name, new_aliases = _stored(db_conn, "e1")
    assert new_name == expected[0]
    assert new_aliases == (expected[1] or sorted(a for a in aliases if a != CUT_OFF))
    before = _all_entities(db_conn)
    second = run("--confirm")
    assert second.output.splitlines() == ["Nothing to repair."]
    assert _all_entities(db_conn) == before


@pytest.mark.parametrize(
    "name,aliases",
    [
        # A handle that a source really sent, not a label from the DN.
        (FRAGMENT, [DN, FRAGMENT]),
        (FRAGMENT, ["dana.brook@example.com"]),
        ("jexample", [DN_READABLE]),
        (DN, [DN]),
    ],
)
def test_other_names_are_not_repaired(db_conn, name, aliases):
    _seed(db_conn, "e1", name, aliases)
    assert repair_dn_names(db_conn) == {"repairs": [], "review": [], "backup": None}


@pytest.mark.parametrize(
    "extra,reason",
    [
        ([DN_OTHER_PERSON], "different full DNs"),
        (["U0EXAMPLE1", "U0EXAMPLE2"], "several Slack IDs"),
    ],
)
@pytest.mark.parametrize("name", [CUT_OFF, FRAGMENT])
def test_mixed_records_stay_in_review(db_conn, run, name, extra, reason):
    _seed(db_conn, "e1", name, [DN, *extra])
    before = _all_entities(db_conn)
    result = run("--confirm")
    assert "Nothing to repair." in result.output
    assert f"e1 ({reason})" in result.output
    assert _all_entities(db_conn) == before


def test_command_counts_the_names_that_end_as_a_full_dn(db_conn, run):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN])
    _seed(db_conn, "e2", CUT_OFF, [CUT_OFF, DN_READABLE])
    _seed(db_conn, "e3", CUT_OFF, [CUT_OFF, DN_OTHER_PERSON])
    for args in ([], ["--confirm"]):
        assert "Full DN as the name: 1 of 3" in run(*args).output.splitlines()


# --- Possibly the same person ---


def _same_person_section(output):
    return output.split("Possibly the same person", 1)[1].splitlines()


def test_short_name_held_by_another_record_is_listed_not_merged(db_conn, run):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN_READABLE])
    _seed(db_conn, "e2", "Robin Sample", ["jexample"])
    for args in ([], ["--confirm"]):
        result = run(*args)
        header, line = _same_person_section(result.output)[:2]
        assert "1 repaired entity(ies)" in header
        assert line.split() == ["e1", "and", "e2", "(no", "shared", "full", "DN)"]
        assert "Manual review" not in result.output
    assert _stored(db_conn, "e1") == ("jexample", [DN_READABLE])
    assert _stored(db_conn, "e2") == ("Robin Sample", ["jexample"])
    assert resolve_entity_id(db_conn, "jexample") == "e2"


@pytest.mark.parametrize(
    "name,aliases,shared",
    [
        ("Robin Sample", ["@JExample", DN_READABLE.upper()], True),
        ("Robin Sample", ["slack:jexample"], False),
        ("jexample", [DN_READABLE], True),
        ("JEXAMPLE", [], False),
    ],
)
def test_how_another_record_can_hold_the_name(db_conn, name, aliases, shared):
    _seed(db_conn, "e1", CUT_OFF, [CUT_OFF, DN_READABLE])
    _seed(db_conn, "e2", name, aliases)
    (repair,) = repair_dn_names(db_conn)["repairs"]
    assert repair["also_held_by"] == [{"id": "e2", "shares_full_dn": shared}]


def test_only_the_new_short_name_is_looked_up(db_conn, run):
    """A kept name, a full name or a full DN suggests nothing."""
    _seed(db_conn, "kept", "jexample", [CUT_OFF, DN_READABLE])
    _seed(db_conn, "full-name", CUT_OFF, [CUT_OFF, DN_OTHER_PERSON, "Dana Brook"])
    _seed(db_conn, "full-dn", CUT_OFF, [CUT_OFF, DN])
    _seed(db_conn, "e2", "Robin Sample", ["jexample", "Dana Brook", FRAGMENT])
    result = run()
    assert "Would repair 3 entity(ies)" in result.output
    assert "Possibly the same person" not in result.output
