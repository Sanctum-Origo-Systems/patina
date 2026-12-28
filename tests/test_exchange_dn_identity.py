"""Full Exchange DNs at ingest: one person per DN, whatever the case or name (#731).

All people, organisations and DNs are fictitious.
"""

from __future__ import annotations

import itertools

import pytest

from patina.beliefs.extractor import _resolve_entity_in_batch, _upsert_entity
from patina.extraction import extract_sender_entity
from patina.graph import (
    count_entities,
    dn_keys,
    get_entity,
    is_dn_label,
    normalize_name,
    resolve_entity_id,
    upsert_entity,
)
from patina.ingest import _ingest_messages
from patina.maintenance import dedup_entities, find_dedup_candidates, merge_entities
from patina.models import ChatMessage, Entity
from patina.owner import get_owner_entity_id, normalize_alias
from tests.conftest import _seed_identity_entity

CUT_OFF = "/o=ExampleOrg/ou=Exchange Administrative Group"
_RECIPIENTS = "(FYDIBOHF23SPDLT)/cn=Recipients"
DN = f"{CUT_OFF} {_RECIPIENTS}/cn={'a' * 32}-dbrook"
DN_OTHER_PERSON = f"{CUT_OFF} {_RECIPIENTS}/cn={'b' * 32}-rstone"
DN_OTHER_ORG = f"/o=OtherOrg/ou=Exchange Administrative Group {_RECIPIENTS}/cn={'a' * 32}-dbrook"
DN_NO_SHORT_NAME = f"{CUT_OFF} {_RECIPIENTS}/cn={'c' * 32}"
DN_MAIL_COM = f"{CUT_OFF} {_RECIPIENTS}/cn=dbrook@example.com"
DN_MAIL_ORG = f"{CUT_OFF} {_RECIPIENTS}/cn=dbrook@example.org"
TEXT = "The quick brown fox — über"

_clock = itertools.count(1_790_000_000)


@pytest.fixture
def ingest(db_conn, tmp_path):
    """Ingest one Outlook message; returns the id of the entity it was given to."""

    def _ingest(user_id: str, user_name: str | None = None) -> str:
        ts = float(next(_clock))
        message = ChatMessage(
            user_id=user_id,
            user_name=user_name,
            text=TEXT,
            timestamp=ts,
            channel_id=f"email:conv-{ts}",
            thread_id=f"conv-{ts}",
        )
        inserted, *_ = _ingest_messages(db_conn, [message], "outlook_mcp_email", home=tmp_path)
        assert inserted == 1
        row = db_conn.execute(
            "SELECT sender_entity_id FROM observations WHERE timestamp = ?", (ts,)
        ).fetchone()
        return row["sender_entity_id"]

    return _ingest


def _names(conn) -> list[str]:
    return sorted(r["name"] for r in conn.execute("SELECT name FROM entities"))


def _seed(conn, eid: str, name: str, aliases: list[str] | None = None) -> None:
    _seed_identity_entity(conn, eid, name, aliases)
    conn.commit()


def _grouped_ids(conn) -> list[set[str]]:
    return [
        {g["keep"]["id"], *(d["id"] for d in g["drop"])}
        for g in find_dedup_candidates(conn)["candidates"]
    ]


# --- One DN, one person ---


@pytest.mark.parametrize("user_name", [DN, CUT_OFF, None])
@pytest.mark.parametrize("spelling", [str, str.upper, str.lower])
def test_known_person_keeps_dn_messages(db_conn, ingest, spelling, user_name):
    _seed(db_conn, "known1", "Dana Brook", [DN])
    assert ingest(spelling(DN), user_name and spelling(user_name)) == "known1"
    assert _names(db_conn) == ["Dana Brook"]


@pytest.mark.parametrize("user_name", ["Dana Brook", "D. Brook (Example)", "Brook, Dana", "db"])
def test_known_person_is_found_whatever_name_arrives(db_conn, ingest, user_name):
    _seed(db_conn, "known1", "Dana Brook", [DN])
    assert ingest(DN.upper(), user_name) == "known1"
    assert count_entities(db_conn) == 1


@pytest.mark.parametrize("order", [(str, str.upper), (str.upper, str)])
def test_two_spellings_are_one_entity(db_conn, ingest, order):
    ids = {ingest(spell(DN), spell(DN)) for spell in order}
    assert len(ids) == 1
    assert _names(db_conn) == ["dbrook"]


def test_dn_outranks_another_persons_name(db_conn, ingest):
    _seed(db_conn, "known1", "Dana Brook", [DN])
    _seed(db_conn, "riley", "Riley Stone")
    assert ingest(DN.upper(), "Riley Stone") == "known1"
    assert get_entity(db_conn, "riley").aliases == []


def test_already_split_record_gains_no_third_entity(db_conn, ingest):
    _seed(db_conn, "split-a", "dbrook", [DN])
    _seed(db_conn, "split-b", "Dana Brook", [DN.upper()])
    assert {ingest(s, s) for s in (DN, DN.upper())} == {"split-b"}
    assert count_entities(db_conn) == 2


@pytest.mark.parametrize("second", [DN_OTHER_PERSON, DN_OTHER_ORG])
def test_merged_entity_keeps_both_dns(db_conn, ingest, second):
    keep, drop = ingest(DN, DN), ingest(second, second)
    assert keep != drop
    merge_entities(db_conn, keep, drop)
    before = count_entities(db_conn)
    for dn in (DN, second):
        for spelling in (dn, dn.upper(), dn.lower()):
            assert ingest(spelling, spelling) == keep
    assert count_entities(db_conn) == before == 1


def test_owner_dn_in_another_case_stays_with_the_owner(db_conn, ingest, tmp_path):
    (tmp_path / "config.yaml").write_text("owner:\n  display_names: [Sam Ortiz]\n")
    owner = ingest(DN, "Sam Ortiz")
    assert get_owner_entity_id(db_conn) == owner
    assert ingest(DN.upper(), DN.upper()) == owner
    assert ingest(DN_OTHER_PERSON, DN_OTHER_PERSON) != owner


# --- Two DNs, two people ---


@pytest.mark.parametrize(
    "first,second",
    [
        (DN, DN_OTHER_PERSON),
        (DN, DN_OTHER_ORG),
        (DN_MAIL_COM, DN_MAIL_ORG),
        (DN_NO_SHORT_NAME, DN),
    ],
    ids=["same-cut-off", "same-short-name", "same-local-part", "no-short-name"],
)
@pytest.mark.parametrize("name", ["dn", "cut-off", "none"])
def test_two_dns_stay_two_entities(db_conn, ingest, first, second, name):
    user_name = {"dn": lambda d: d, "cut-off": lambda d: CUT_OFF, "none": lambda d: None}[name]
    ids = {ingest(dn, user_name(dn)) for dn in (first, second)}
    assert len(ids) == count_entities(db_conn) == 2
    assert not any(ids <= group for group in _grouped_ids(db_conn))
    dedup_entities(db_conn, dry_run=True)
    assert count_entities(db_conn) == 2


def test_same_full_name_does_not_join_two_dns(db_conn, ingest):
    assert ingest(DN, "Dana Brook") != ingest(DN_OTHER_ORG, "Dana Brook")


def test_dn_is_normalized_whole():
    assert normalize_name(DN_MAIL_COM) != normalize_name(DN_MAIL_ORG)
    assert normalize_name(DN.upper()) == normalize_name(DN)
    colon = "/o=ExampleOrg/ou=X/cn=Recipients/cn=smtp:dbrook"
    assert normalize_alias(colon) == colon
    assert dn_keys([f"slack:{DN}", DN.upper(), CUT_OFF, "dbrook"]) == {DN.casefold()}


# --- A short name from a DN is display only ---


@pytest.mark.parametrize("name,aliases", [("dbrook", []), ("Dana Brook", ["dbrook"])])
@pytest.mark.parametrize("user_name", [DN, CUT_OFF, None])
def test_new_dn_does_not_join_an_existing_handle(db_conn, ingest, name, aliases, user_name):
    _seed(db_conn, "existing", name, aliases)
    new = ingest(DN, user_name)
    assert new != "existing"
    assert count_entities(db_conn) == 2
    existing = get_entity(db_conn, "existing")
    assert (existing.name, existing.aliases) == (name, aliases)
    assert not any({new, "existing"} <= group for group in _grouped_ids(db_conn))


@pytest.mark.parametrize(
    "user_id,user_name",
    [
        ("dbrook", "dbrook"),
        ("@dbrook", "@dbrook"),
        ("dbrook@example.com", None),
        ("dbrook@example.com", "dbrook"),
        ("U0EXAMPLE1", "dbrook"),
    ],
)
def test_later_handle_does_not_join_a_dn_label(db_conn, ingest, user_id, user_name):
    labelled = ingest(DN, DN)
    assert get_entity(db_conn, labelled).name == "dbrook"
    later = ingest(user_id, user_name)
    assert later != labelled
    assert get_entity(db_conn, labelled).aliases == [DN]
    assert not any({labelled, later} <= group for group in _grouped_ids(db_conn))
    # Each keeps receiving its own messages.
    assert ingest(user_id, user_name) == later
    assert ingest(DN.upper(), CUT_OFF) == labelled


def test_merge_does_not_turn_a_dn_label_into_an_alias(db_conn, ingest):
    _seed(db_conn, "known1", "Dana Brook")
    merge_entities(db_conn, "known1", ingest(DN, DN))
    assert get_entity(db_conn, "known1").aliases == [DN]
    assert ingest("dbrook", "dbrook") != "known1"


def test_merge_keeps_a_genuine_handle_matchable(db_conn, ingest):
    """A handle that predates the DN is not mistaken for the DN's short name."""
    _seed(db_conn, "existing", "dbrook")
    merge_entities(db_conn, "existing", ingest(DN, DN))
    assert not is_dn_label("dbrook", get_entity(db_conn, "existing").aliases)
    assert ingest("dbrook", "dbrook") == "existing"


def test_dn_label_is_only_a_review_suggestion_in_dedup(db_conn, ingest):
    _seed(db_conn, "known1", "Dana Brook", ["dbrook"])
    labelled = ingest(DN, DN)
    report = find_dedup_candidates(db_conn)
    assert report["candidates"] == []
    (item,) = [r for r in report["needs_review"] if r["id"] == labelled]
    assert item["related"] == ["Dana Brook"]


# --- Names and aliases ---


@pytest.mark.parametrize("dn,shown", [(DN, "dbrook"), (DN_NO_SHORT_NAME, DN_NO_SHORT_NAME)])
@pytest.mark.parametrize("user_name", ["dn", CUT_OFF, f"{CUT_OFF} (FYDIBOHF23SPDLT)", None])
@pytest.mark.parametrize("source_family", ["outlook", "slack"])
def test_cut_off_text_is_never_stored(db_conn, dn, shown, user_name, source_family):
    sender = extract_sender_entity(
        dn, dn if user_name == "dn" else user_name, source_family=source_family, conn=db_conn
    )
    upsert_entity(db_conn, sender)
    stored = get_entity(db_conn, sender.id)
    assert (stored.name, stored.type) == (shown, "person")
    assert {normalize_alias(a) for a in stored.aliases} == {dn}


def test_upsert_replaces_a_cut_off_name(db_conn):
    """A caller that passes a cut-off name straight to upsert_entity stores none of it."""
    upsert_entity(db_conn, Entity(id="e1", type="person", name=CUT_OFF, aliases=[CUT_OFF, DN]))
    stored = get_entity(db_conn, "e1")
    assert (stored.name, stored.aliases) == ("dbrook", [DN])


def test_known_name_survives_a_dn_only_message(db_conn, ingest):
    _seed(db_conn, "known1", "Dana Brook", [DN])
    for user_name in (DN, CUT_OFF, None):
        ingest(DN, user_name)
    known = get_entity(db_conn, "known1")
    assert (known.name, known.aliases) == ("Dana Brook", [DN])


@pytest.mark.parametrize("dn,shown", [(DN, "dbrook"), (DN_NO_SHORT_NAME, DN_NO_SHORT_NAME)])
@pytest.mark.parametrize("spelling", [str, str.upper])
def test_full_name_replaces_the_dn_display(db_conn, ingest, dn, shown, spelling):
    first = ingest(dn, dn)
    assert get_entity(db_conn, first).name == shown
    assert ingest(spelling(dn), "Dana Brook") == first
    person = get_entity(db_conn, first)
    assert person.name == "Dana Brook"
    assert "dbrook" not in person.aliases
    assert count_entities(db_conn) == 1


def test_legacy_cut_off_name_is_replaced_by_the_label(db_conn, ingest):
    _seed(db_conn, "legacy", CUT_OFF, [DN])
    assert ingest(DN.upper(), CUT_OFF) == "legacy"
    assert get_entity(db_conn, "legacy").name == "dbrook"


# --- resolve_entity_id ---


@pytest.mark.parametrize("spelling", [str, str.upper, str.lower])
def test_resolve_cut_off_name_uses_the_dn_alias(db_conn, spelling):
    _seed(db_conn, "known1", "Dana Brook", [DN])
    _seed(db_conn, "cut", CUT_OFF, [CUT_OFF])
    assert resolve_entity_id(db_conn, CUT_OFF, [spelling(DN)]) == "known1"


def test_resolve_cut_off_name_still_runs_slack_and_alias_phases(db_conn):
    _seed(db_conn, "slack", "Dana Brook", ["U0EXAMPLE1"])
    _seed(db_conn, "mail", "Riley Stone", ["riley.stone@example.com"])
    assert resolve_entity_id(db_conn, CUT_OFF, ["slack:U0EXAMPLE1"]) == "slack"
    assert resolve_entity_id(db_conn, CUT_OFF, ["riley.stone@example.com"]) == "mail"


@pytest.mark.parametrize("aliases", [None, [], [CUT_OFF], [DN_OTHER_PERSON], ["U0EXAMPLE9"]])
def test_resolve_cut_off_name_never_matches_by_name(db_conn, aliases):
    _seed(db_conn, "cut", CUT_OFF, [CUT_OFF, DN])
    assert resolve_entity_id(db_conn, CUT_OFF, aliases) is None


# --- Belief extraction ---


@pytest.mark.parametrize("name", [CUT_OFF, DN])
def test_extractor_finds_the_dn_holder(db_conn, name):
    _seed(db_conn, "known1", "Dana Brook", [DN])
    assert _upsert_entity(db_conn, name, [DN.upper()]) == ("known1", 0)
    known = get_entity(db_conn, "known1")
    assert (known.name, known.aliases) == ("Dana Brook", [DN])


@pytest.mark.parametrize("name,aliases", [(CUT_OFF, [DN]), (CUT_OFF, None), (DN, [DN])])
def test_extractor_creates_nothing_for_an_unknown_dn(db_conn, name, aliases):
    assert _upsert_entity(db_conn, name, aliases) == ("", 0)
    assert count_entities(db_conn) == 0


def test_extractor_drops_a_cut_off_alias(db_conn):
    entity_id, _ = _upsert_entity(db_conn, "Dana Brook", [CUT_OFF, "Brook, Dana"])
    assert get_entity(db_conn, entity_id).aliases == ["Brook, Dana"]


def test_extractor_cut_off_name_is_not_the_owner(db_conn):
    owner = {"owner_entity_id": "owner", "owner_match_names": {CUT_OFF.lower(), "sam ortiz"}}
    assert _upsert_entity(db_conn, CUT_OFF, [CUT_OFF], **owner) == ("", 0)
    assert _resolve_entity_in_batch(db_conn, CUT_OFF, set(), **owner) is None


def test_extractor_dn_label_stands_only_for_a_batch_sender(db_conn, ingest):
    labelled = ingest(DN, DN)
    assert _upsert_entity(db_conn, "Dbrook") == ("", 0)
    assert _resolve_entity_in_batch(db_conn, "dbrook", {"dbrook"}) is None
    assert (
        _resolve_entity_in_batch(db_conn, "dbrook", {"dbrook"}, batch_sender_ids={labelled})
        == labelled
    )
