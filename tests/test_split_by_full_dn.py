"""Splitting a record that mixes several people, by full DN and never by short name (#755).

All people, IDs, DNs and message text are fictitious.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

import patina.maintenance as maintenance
from patina.cli import app
from patina.extraction import extractable_observations
from patina.graph import _is_multi_identity, dn_keys, resolve_entity_id, upsert_entity
from patina.maintenance import split_dn_sink
from patina.models import Entity, IngestionOutcome
from patina.store import connect, get_db_path, init_db

CUT = "/o=ExampleOrg/ou=Exchange Administrative Group"
R = f"{CUT} (FYDIBOHF23SPDLT)/cn=Recipients"
G1 = "0a1b2c3d4e5f60718293a4b5c6d7e8f1"
G2 = "0a1b2c3d4e5f60718293a4b5c6d7e8f2"
G9 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
DN1 = f"{R}/cn={G1}-jexample"
DN2 = f"{R}/cn={G2}-1a2b3c4d-5e"
DN9 = f"{R}/cn={G9}-jexample"
DN_MAIL = f"{R}/cn=dana.brook@example.com"
TEXT = "The quick brown fox — über"
MAIL = "outlook_mcp_email"


class Store:
    def __init__(self, home):
        self.home, self.path = home, get_db_path(home)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        init_db(self.path)
        self.conn = connect(self.path)
        self.count = 0

    def person(self, eid, name, *aliases, type="person", owner=0):
        self.conn.execute(
            "INSERT INTO entities"
            " (id, type, name, aliases, metadata, first_seen, last_seen, is_owner)"
            " VALUES (?, ?, ?, ?, '{}', '2026-01-01', '2026-01-01', ?)",
            (eid, type, name, json.dumps(list(aliases)), owner),
        )
        self.conn.commit()

    def message(
        self,
        meta,
        *,
        sender="mixed",
        source=MAIL,
        channel=None,
        text=TEXT,
        outcome=IngestionOutcome.RETAIN_AND_EXTRACT,
    ):
        self.count += 1
        oid = f"o{self.count}"
        channel = channel or f"email:{oid}"
        self.conn.execute(
            "INSERT INTO observations (id, source, channel_id, timestamp, sender_entity_id, text,"
            " metadata, ingested_at, processed, outcome)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, '2026-01-01', 1, ?)",
            (oid, source, channel, self.count, sender, text, json.dumps(meta), outcome),
        )
        self.conn.commit()
        return oid

    def mixed(self, *aliases, name=CUT):
        """The mixed record, with one message per full DN; returns their IDs."""
        aliases = aliases or (CUT, DN1, DN2)
        self.person("mixed", name, *aliases)
        return [self.message({"sender_dn": a}) for a in aliases if dn_keys([a])]

    def sender(self, oid):
        return self.conn.execute(
            "SELECT sender_entity_id FROM observations WHERE id = ?", (oid,)
        ).fetchone()[0]

    def aliases(self, eid):
        row = self.conn.execute("SELECT aliases FROM entities WHERE id = ?", (eid,)).fetchone()
        return json.loads(row[0])

    def dump(self):
        return [line for line in self.conn.iterdump()]

    def split(self, **kwargs):
        """Preview, then the real run; both must report the same and the preview writes nothing."""
        before = self.dump()
        preview = split_dn_sink(self.conn, "mixed", dry_run=True, **kwargs)
        assert self.dump() == before
        result = split_dn_sink(self.conn, "mixed", dry_run=False, **kwargs)
        assert {k: result[k] for k in preview} == preview
        assert result["observations_routed"] == preview["routable_observations"]
        return result

    def backups(self):
        return list(self.path.parent.glob("*.bak.*"))


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path)
    yield s
    s.conn.close()


# --- Proof ---


def test_short_name_alone_moves_nothing_and_is_listed(store):
    messages = store.mixed()
    store.person("robin", "Robin Sample", "jexample")
    before = store.dump()

    result = store.split()

    assert store.dump() == before
    assert {store.sender(m) for m in messages} == {"mixed"}
    assert store.aliases("robin") == ["jexample"]
    assert result["possibly_same"] == [
        {"name": DN1, "others": [{"id": "robin", "name": "Robin Sample"}]}
    ]
    assert result["backup"] is None and store.backups() == []


def test_holder_of_the_short_name_with_another_dn_gets_nothing(store):
    messages = store.mixed()
    store.person("robin", "Robin Sample", "jexample", DN9)

    store.split()

    assert {store.sender(m) for m in messages} == {"mixed"}
    assert dn_keys(store.aliases("robin")) == {DN9.casefold()}


def test_holder_of_the_dn_wins_over_holder_of_the_short_name(store):
    first, second = store.mixed()
    store.person("jordan", "Jordan Example", DN1)
    store.person("robin", "Robin Sample", "jexample")

    result = store.split()

    assert store.sender(first) == "jordan"
    assert store.sender(second) == "mixed"
    assert result["by_proof"] == {"slack_id": 0, "dn": 1, "email": 0}
    assert dn_keys(store.aliases("robin")) == set()


def test_person_known_only_by_the_dn_gets_the_messages(store):
    """Live trigger shape: the owner is shown by the full DN with an ID fragment (#747)."""
    first, second = store.mixed()
    store.person("known-by-dn", DN2, DN2)

    store.split()

    assert store.sender(second) == "known-by-dn"
    assert store.sender(first) == "mixed"
    assert resolve_entity_id(store.conn, DN2) == "known-by-dn"


def test_letter_case_does_not_matter(store):
    store.person("mixed", CUT, CUT, DN1.upper(), DN1, DN2)
    message = store.message({"sender_dn": DN1.upper()})
    store.person("jordan", "Jordan Example", DN1)

    store.split()

    assert store.sender(message) == "jordan"
    assert store.aliases("mixed") == [CUT, DN2]
    assert store.aliases("jordan") == [DN1]


def test_dn_without_an_owner_stays_and_no_reference_is_created(store):
    first, second = store.mixed()
    store.person("jordan", "Jordan Example", DN1)

    store.split()

    assert store.aliases("mixed") == [CUT, DN2]
    assert store.sender(second) == "mixed"
    count = store.conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
    assert count == 2
    assert resolve_entity_id(store.conn, DN1) == "jordan"
    assert resolve_entity_id(store.conn, DN2) == "mixed"


def test_email_at_the_end_of_a_dn_finds_its_only_holder(store):
    store.person("mixed", CUT, CUT, DN_MAIL, DN2)
    message = store.message({"sender_dn": DN_MAIL})
    store.person("dana", "Dana Brook", "Dana.Brook@example.com")

    result = store.split()

    assert store.sender(message) == "dana"
    assert DN_MAIL in store.aliases("dana")
    assert result["by_proof"] == {"slack_id": 0, "dn": 0, "email": 1}
    assert resolve_entity_id(store.conn, DN_MAIL) == "dana"


@pytest.mark.parametrize(
    "holders",
    [
        [("dana", ["dana.brook@example.com", DN9])],  # would hold two full DNs
        [("dana", ["dana.brook@example.com"]), ("drew", ["dana.brook@example.com"])],
    ],
    ids=["second-dn", "two-holders"],
)
def test_refused_email_matches_stay_and_are_listed(store, holders):
    store.person("mixed", CUT, CUT, DN_MAIL, DN2)
    message = store.message({"sender_dn": DN_MAIL})
    for eid, aliases in holders:
        store.person(eid, f"{eid.title()} Example", *aliases)

    result = store.split()

    assert store.sender(message) == "mixed"
    assert DN_MAIL in store.aliases("mixed")
    assert [o["id"] for o in result["possibly_same"][0]["others"]] == [e for e, _ in holders]


def test_email_match_is_refused_when_own_messages_name_another_dn(store):
    store.person("mixed", CUT, CUT, DN_MAIL, DN2)
    message = store.message({"sender_dn": DN_MAIL})
    store.person("dana", "Dana Brook", "dana.brook@example.com")
    store.message({"sender_dn": DN9}, sender="dana")

    result = store.split()

    assert store.sender(message) == "mixed"
    assert result["possibly_same"][0]["others"] == [{"id": "dana", "name": "Dana Brook"}]


def test_one_person_never_gains_two_dns_by_email(store):
    other = f"{CUT} (OTHER)/cn=Recipients/cn=dana.brook@example.com"
    store.person("mixed", CUT, CUT, DN_MAIL, other)
    messages = [store.message({"sender_dn": d}) for d in (DN_MAIL, other)]
    store.person("dana", "Dana Brook", "dana.brook@example.com")

    store.split()

    assert {store.sender(m) for m in messages} == {"mixed"}
    assert dn_keys(store.aliases("dana")) == set()


def test_slack_message_moves_by_its_slack_id(store):
    store.mixed()
    store.person("robin", "Robin Sample", "slack:U0EXAMPLE1")
    store.person("other-mix", "/o=SINK/x", "slack:U0EXAMPLE2", "slack:U0EXAMPLE3")
    mine = store.message({"sender_slack_id": "U0EXAMPLE1"}, source="slack_live", channel="C1")
    unclear = store.message({"sender_slack_id": "U0EXAMPLE2"}, source="slack_live", channel="C1")

    result = store.split()

    assert store.sender(mine) == "robin"
    assert store.sender(unclear) == "mixed"
    assert result["by_proof"]["slack_id"] == 1


def test_proof_that_points_at_two_people_moves_nothing(store):
    store.mixed()
    store.person("robin", "Robin Sample", "slack:U0EXAMPLE1")
    store.person("jordan", "Jordan Example", DN1)
    message = store.message(
        {"sender_slack_id": "U0EXAMPLE1", "sender_dn": DN1}, source="slack_live", channel="C1"
    )

    store.split()

    assert store.sender(message) == "mixed"


@pytest.mark.parametrize("in_text", [True, False])
@pytest.mark.parametrize(
    "organizer,moves", [("Dana Brook", False), ("dana@example.com", True), (DN1, True)]
)
def test_calendar_organizer_needs_more_than_a_plain_name(store, organizer, moves, in_text):
    store.person("mixed", CUT, CUT, DN1, DN2)
    store.person("dana", "Dana Brook", "Brook, Dana", "dana@example.com", DN1)
    text = f"[Meeting: Sync] Organizer: {organizer}, Attendees: x@example.com" if in_text else TEXT
    meta = {} if in_text else {"organizer_dn": organizer}
    message = store.message(meta, channel="calendar:M1", text=text)

    result = store.split()

    assert store.sender(message) == ("dana" if moves else "mixed")
    listed = [p["name"] for p in result["possibly_same"]]
    assert listed == ([] if moves else [organizer])


def test_messages_of_the_owner_and_of_a_mixed_holder_stay(store):
    first, second = store.mixed()
    store.person("me", "Sam Ortiz", DN1, owner=1)
    store.person("other-mix", CUT, DN2, DN9)

    store.split()

    assert (store.sender(first), store.sender(second)) == ("mixed", "mixed")


# --- Guesses ---


def test_guessed_messages_are_counted_and_move_only_when_asked(store):
    store.person("mixed", CUT, CUT, DN1, DN2)
    store.person("jordan", "Jordan Example", DN1)
    known = store.message({"sender_dn": DN1}, channel="email:c1")
    guessed = store.message({}, channel="email:c1")
    named = store.message({"sender_dn": CUT}, channel="email:c1")
    alone = store.message({}, channel="email:c2")

    # A sender_dn that identifies nobody is not "no sender", and makes the channel mixed.
    assert store.split()["guessed_observations"] == 0
    store.conn.execute("DELETE FROM observations WHERE id = ?", (named,))
    store.conn.execute("UPDATE observations SET sender_entity_id = 'mixed'")
    store.conn.commit()

    result = store.split()
    assert (result["routable_observations"], result["guessed_observations"]) == (1, 1)
    assert (store.sender(known), store.sender(guessed)) == ("jordan", "mixed")

    store.conn.execute("UPDATE observations SET sender_entity_id = 'mixed'")
    store.conn.commit()
    result = store.split(include_guessed=True)
    assert result["routable_observations"] == 2
    assert store.sender(guessed) == "jordan"
    assert store.sender(alone) == "mixed"


# --- What moves along ---


def test_what_moves_with_a_message_and_what_stays(store):
    first, second = store.mixed()
    store.person("jordan", "Jordan Example", DN1)
    old = store.message({}, sender="jordan")
    conn = store.conn
    conn.execute(
        "INSERT INTO claims (id, subject_id, predicate, object, first_asserted, last_confirmed,"
        " source_ids) VALUES ('c1', 'mixed', 'works_on', 'x', '2026', '2026', ?)",
        (json.dumps([first, second]),),
    )
    conn.execute(
        "INSERT INTO style_exemplars (id, sender_entity_id, text, source, timestamp)"
        " VALUES ('s1', 'mixed', 'hi', 'x', 1)"
    )
    for action, message in (("a1", first), ("a2", second)):
        conn.execute(
            "INSERT INTO action_queue (id, action_type, target_observation_id, target_entity_id,"
            " confidence, autonomy_level, created_at) VALUES (?, 'x', ?, 'mixed', 1, 0, '2026')",
            (action, message),
        )
    conn.execute(
        "INSERT INTO decisions (id, observation_id, action, acted_at)"
        " VALUES ('d1', ?, 'x', '2026')",
        (first,),
    )
    conn.commit()

    store.split()

    targets = dict(conn.execute("SELECT id, target_entity_id FROM action_queue"))
    assert targets == {"a1": "jordan", "a2": "mixed"}
    assert conn.execute("SELECT observation_id FROM decisions").fetchone()[0] == first
    assert conn.execute("SELECT subject_id FROM claims").fetchone()[0] == "mixed"
    assert conn.execute("SELECT sender_entity_id FROM style_exemplars").fetchone()[0] == "mixed"
    processed = dict(conn.execute("SELECT id, processed FROM observations"))
    assert processed == {first: 0, old: 0, second: 1}
    rows = conn.execute(
        "SELECT entity_id, alias, action FROM entity_alias_provenance WHERE adapter='maintenance'"
    )
    assert [tuple(r) for r in rows] == [("mixed", DN1, "removed")]


def test_split_leaves_calendar_entries_processed(store):
    """Live trigger shape: extract never reads RETAIN_ONLY rows, so none is reset (#776)."""
    email = "jordan.example@example.com"
    calendar = {
        "source": "outlook_mcp_calendar",
        "channel": f"calendar:{email}",
        "text": "The quick brown fox – weekly (Müller, Jordan)",
        "outcome": IngestionOutcome.RETAIN_ONLY,
    }
    moved_mail, other_mail = store.mixed()
    store.person("jordan", "Example, Jordan", DN1, email)
    old_mail = store.message({}, sender="jordan")
    moved_entry = store.message({"organizer_dn": email}, **calendar)
    old_entry = store.message({"organizer_dn": email}, sender="jordan", **calendar)

    store.split()

    assert store.sender(moved_entry) == store.sender(moved_mail) == "jordan"
    processed = dict(store.conn.execute("SELECT id, processed FROM observations"))
    assert processed == {moved_mail: 0, old_mail: 0, moved_entry: 1, old_entry: 1, other_mail: 1}
    readable = [r["id"] for r in extractable_observations(store.conn, limit=10)]
    assert readable == [moved_mail, old_mail]


# --- Running it again, failing halfway ---


def test_a_second_run_routes_only_what_became_provable(store):
    first, second = store.mixed()
    store.person("jordan", "Jordan Example", DN1)
    store.split()
    before = store.dump()

    again = store.split()
    assert again["backup"] is None and store.dump() == before

    store.person("later", "Kim Example", DN2)
    store.split()
    assert store.sender(second) == "later"
    assert store.aliases("mixed") == [CUT]


def test_a_failure_halfway_changes_nothing(store, monkeypatch):
    store.mixed()
    store.person("jordan", "Jordan Example", DN1)
    store.person("known-by-dn", DN2, DN2)
    before = store.dump()
    calls = []

    def fail_late(*args, **kwargs):
        calls.append(args)
        raise RuntimeError("disk full")

    monkeypatch.setattr(maintenance, "_record_alias_changes", fail_late)
    with pytest.raises(RuntimeError):
        split_dn_sink(store.conn, "mixed", dry_run=False)
    assert calls and store.dump() == before


def test_live_shape_with_fifteen_dns_and_550_messages(store):
    dns = [f"{R}/cn=0a1b2c3d4e5f60718293a4b5c6d7e{i:03x}-1a2b3c4d-{i:02x}" for i in range(15)]
    store.person("mixed", CUT, CUT, *dns)
    for i, dn in enumerate(dns[:10]):
        store.person(f"p{i}", dn, dn.upper())
    expected = {}
    for n in range(550):
        i = n % 16  # every 16th message says nothing about its sender
        oid = store.message({"sender_dn": dns[i]} if i < 15 else {})
        expected[oid] = f"p{i}" if i < 10 else "mixed"

    result = store.split()

    assert dict(store.conn.execute("SELECT id, sender_entity_id FROM observations")) == expected
    assert result["routable_observations"] == sum(v != "mixed" for v in expected.values())
    assert store.aliases("mixed") == [CUT, *dns[10:]]
    for i in range(10):
        assert resolve_entity_id(store.conn, dns[i]) == f"p{i}"


# --- What is left of the record ---


def test_record_left_without_dns_does_not_compete_for_what_others_hold(store):
    store.mixed(CUT, DN1, DN2, "jordan@example.com", "jordy", "Old Nickname")
    unknown = store.message({})
    store.person("jordan", "Jordan Example", DN1, "jordan@example.com", "@jordy")
    store.person("known-by-dn", DN2, DN2)

    result = store.split()

    assert store.aliases("mixed") == [CUT, "Old Nickname"]
    assert result["kept_as_markers"] == [] and result["unidentified_observations"] == 1
    assert store.sender(unknown) == "mixed"
    for token in ("jordy", "jordan@example.com", DN1):
        assert resolve_entity_id(store.conn, token, [token]) == "jordan"


@pytest.mark.parametrize("left_id", ["dn", "slack", "dn and slack"])
def test_one_person_left_never_claims_the_unknown_messages(store, left_id):
    """With one identity left, that person's next mail would take over the whole record."""
    held = {
        "dn": [DN1, DN2],
        "slack": [DN1, DN9, "slack:U0EXAMPLE1"],
        "dn and slack": [DN1, DN2, "slack:U0EXAMPLE1"],
    }[left_id]
    store.mixed(CUT, *held)
    unknown = store.message({})
    store.person("jordan", "Jordan Example", DN1)
    if left_id == "slack":
        store.person("robin", "Robin Sample", DN9)

    result = store.split()

    assert result["kept_as_markers"] == ([DN1, DN9] if left_id == "slack" else [DN1])
    assert resolve_entity_id(store.conn, DN1) == "jordan"
    mail = Entity(id="new", type="person", name="Kim Example", aliases=held[-1:])
    upsert_entity(store.conn, mail, adapter="outlook")
    row = store.conn.execute("SELECT name FROM entities WHERE id = 'mixed'").fetchone()
    assert (row["name"], store.sender(unknown)) == (CUT, "mixed")

    before = store.dump()
    assert not store.split()["changed"] and store.dump() == before


def test_last_identity_stays_alone_when_every_message_left_is_its_own(store):
    first, second = store.mixed()
    store.person("jordan", "Jordan Example", DN1)

    assert store.split()["kept_as_markers"] == []
    assert store.aliases("mixed") == [CUT, DN2]
    assert store.sender(second) == "mixed"


@pytest.mark.parametrize("name", [DN1, "jexample"])
def test_name_taken_from_a_dn_that_leaves_becomes_neutral(store, name):
    store.person("mixed", name, DN1, DN2)
    store.person("jordan", "Jordan Example", DN1)

    store.split()

    row = store.conn.execute("SELECT name FROM entities WHERE id = 'mixed'").fetchone()
    assert row["name"] == "/O=SINK/mixed"
    assert resolve_entity_id(store.conn, DN1) == "jordan"
    assert resolve_entity_id(store.conn, "jexample", ["jexample"]) is None


# --- Command ---


def _run(store, *args):
    return CliRunner().invoke(app, ["entity", "split", *args, "--home", str(store.home)])


def test_cli_previews_then_applies_with_a_backup(store):
    first, second = store.mixed()
    store.person("jordan", "Jordan Example", DN1)
    before = store.dump()

    preview = _run(store, "mix")
    assert preview.exit_code == 0, preview.output
    assert "Would move 1 message(s):" in preview.output
    assert "same full directory name: 1" in preview.output
    assert "Directory names with a proven owner: 1 of 2" in preview.output
    assert store.dump() == before and store.backups() == []

    done = _run(store, "mixed", "--confirm")
    assert done.exit_code == 0, done.output
    assert "Backup: " in done.output and "Moved 1 message(s):" in done.output
    assert len(store.backups()) == 1
    backup = connect(store.backups()[0])
    assert [line for line in backup.iterdump()] == before
    backup.close()

    again = _run(store, "mixed", "--confirm")
    assert "Nothing to split." in again.output
    assert len(store.backups()) == 1


def test_cli_says_when_a_dn_stays_as_marker(store):
    store.mixed()
    store.message({})
    store.person("jordan", "Jordan Example", DN1)

    output = _run(store, "mixed").output
    assert "of unknown senders: 1" in output
    assert "still counts as several people" in output


@pytest.mark.parametrize("target", ["jordan", "missing", "p"])
def test_cli_refuses_one_person_and_unclear_ids(store, target):
    store.mixed()
    store.person("jordan", "Jordan Example", DN1)
    store.person("p1", "Robin Sample")
    store.person("p2", "Kim Example")
    before = store.dump()

    result = _run(store, target, "--confirm")

    assert result.exit_code == 1
    assert store.dump() == before and store.backups() == []


def test_split_never_leaves_a_person_with_two_identities(store):
    store.mixed()
    store.person("jordan", "Jordan Example", DN1, "slack:U0EXAMPLE1")
    store.split()
    assert not _is_multi_identity("Jordan Example", store.aliases("jordan"))
