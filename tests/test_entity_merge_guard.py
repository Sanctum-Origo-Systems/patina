"""entity merge refuses two different people and shows what the records share (#756).

All people, organisations and DNs are fictitious, and every store is under tmp_path.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from patina.cli import app
from patina.graph import insert_observation
from patina.maintenance import check_merge
from patina.models import Observation
from patina.store import connect

R = "/o=ExampleOrg/ou=Exchange Administrative Group (FYDIBOHF23SPDLT)/cn=Recipients"
G1 = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
G2 = "b" * 32
DN1 = f"{R}/cn={G1}-dbrook"
DN2 = f"{R}/cn={G2}-dbrook2"
FRAGMENT_DN = f"{R}/cn={G1}-1a2b3c4d-5e"
S1, S2 = "slack:U0EXAMPLE1", "slack:U0EXAMPLE2"
EMAIL = "dana@example.com"


@pytest.fixture
def conn(db_path):
    conn = connect(db_path)
    yield conn
    conn.close()


def _add(conn, eid, name, aliases=()):
    conn.execute(
        "INSERT INTO entities"
        " (id, type, name, aliases, metadata, first_seen, last_seen, decay_rate, is_owner)"
        " VALUES (?, 'person', ?, ?, '{}', '2026-01-01', '2026-01-01', 0.02, 0)",
        (eid, name, json.dumps(list(aliases))),
    )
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
    return (
        [tuple(r) for r in conn.execute("SELECT * FROM entities ORDER BY id")],
        [tuple(r) for r in conn.execute("SELECT id, sender_entity_id FROM observations")],
    )


def _backups(db_path):
    return list(db_path.parent.glob(f"{db_path.name}.bak*"))


def _merge(db_path, *args):
    args = ["entity", "merge", *args, "--home", str(db_path.parent)]
    return CliRunner().invoke(app, args)


def _assert_refused(conn, db_path, keep="keep1", drop="drop1"):
    before = _state(conn)
    for extra in ([], ["--dry-run"], ["--unproven"], ["--unproven", "--dry-run"]):
        result = _merge(db_path, keep, drop, *extra)
        assert result.exit_code == 1, result.output
        assert "Refused" in result.output
        assert "Merged" not in result.output and "Would merge" not in result.output
    assert _state(conn) == before
    assert _backups(db_path) == []
    return result.output


def test_different_full_dns_are_refused(conn, db_path):
    _add(conn, "keep1", "Dana Brook", [DN1])
    _add(conn, "drop1", "Dana Brook", [DN2])
    assert "full directory name" in _assert_refused(conn, db_path)


def test_different_full_dns_are_refused_even_with_a_shared_email(conn, db_path):
    _add(conn, "keep1", "Dana Brook", [DN1, EMAIL])
    _add(conn, "drop1", "Dana Brook", [DN2, EMAIL])
    _assert_refused(conn, db_path)


def test_a_dn_used_as_the_name_counts(conn, db_path):
    _add(conn, "keep1", DN1)
    _add(conn, "drop1", DN2)
    _assert_refused(conn, db_path)


def test_different_slack_ids_are_refused(conn, db_path):
    _add(conn, "keep1", "Dana Brook", [S1])
    _add(conn, "drop1", "Dana Brook", [S2])
    assert "Slack ID" in _assert_refused(conn, db_path)


@pytest.mark.parametrize("mixed", ["keep1", "drop1"])
@pytest.mark.parametrize("ids", [[DN1, DN2], [S1, S2]])
def test_a_record_that_mixes_people_is_refused_on_either_side(conn, db_path, mixed, ids):
    other = "drop1" if mixed == "keep1" else "keep1"
    _add(conn, mixed, "/o=ExampleOrg/ou=Exchange Administrative Group", ids)
    _add(conn, other, "Dana Brook", [ids[0]])
    assert mixed in _assert_refused(conn, db_path)


def test_a_record_is_not_merged_into_itself(conn, db_path):
    _add(conn, "keep1", "Dana Brook", [DN1])
    _assert_refused(conn, db_path, "keep1", "keep")


def test_live_shape_same_dn_in_other_case_is_merged(conn, db_path):
    _add(conn, "keep1", "Dana Brook", [FRAGMENT_DN.upper()])
    _add(conn, "drop1", FRAGMENT_DN, [FRAGMENT_DN])
    preview = _merge(db_path, "keep1", "drop1", "--dry-run")
    assert preview.exit_code == 0
    assert "Shared: full directory name" in preview.output
    result = _merge(db_path, "keep1", "drop1")
    assert result.exit_code == 0, result.output
    assert "Shared: full directory name" in result.output
    assert len(_backups(db_path)) == 1
    assert [r["id"] for r in conn.execute("SELECT id FROM entities")] == ["keep1"]
    senders = {r[0] for r in conn.execute("SELECT sender_entity_id FROM observations")}
    assert senders == {"keep1"}


@pytest.mark.parametrize(
    ("keep_alias", "drop_alias", "kind"),
    [
        (EMAIL, EMAIL.upper(), "email address"),
        (S1, "U0EXAMPLE1", "Slack ID"),
    ],
)
def test_other_shared_identifiers_are_named_without_their_value(
    conn, db_path, keep_alias, drop_alias, kind
):
    _add(conn, "keep1", "Dana Brook", [keep_alias])
    _add(conn, "drop1", "dbrook", [drop_alias])
    result = _merge(db_path, "keep1", "drop1")
    assert result.exit_code == 0, result.output
    assert f"Shared: {kind}" in result.output
    # Paths can hold the test's name, so look at the line itself.
    line = next(x for x in result.output.splitlines() if "Shared:" in x)
    assert keep_alias.casefold() not in line.casefold()


def test_all_shared_kinds_are_named(conn):
    _add(conn, "keep1", "Dana Brook", [DN1, EMAIL, S1])
    _add(conn, "drop1", "dbrook", [DN1, EMAIL, S1])
    assert check_merge(conn, "keep1", "drop1") == {
        "refused": None,
        "shared": ["full directory name", "email address", "Slack ID"],
    }


def test_without_a_shared_identifier_a_person_must_say_so(conn, db_path):
    _add(conn, "keep1", "Dana Brook", [DN1])
    _add(conn, "drop1", "Brook, Dana (Example)", [EMAIL])
    before = _state(conn)

    preview = _merge(db_path, "keep1", "drop1", "--dry-run")
    assert preview.exit_code == 0
    assert "No shared identifier" in preview.output
    assert "Would merge, only with --unproven," in preview.output
    preview = _merge(db_path, "keep1", "drop1", "--dry-run", "--unproven")
    assert "Would merge 'Brook, Dana (Example)'" in preview.output

    result = _merge(db_path, "keep1", "drop1")
    assert result.exit_code == 1
    assert "No shared identifier" in result.output
    assert "--unproven" in result.output
    assert _state(conn) == before
    assert _backups(db_path) == []

    result = _merge(db_path, "keep1", "drop1", "--unproven")
    assert result.exit_code == 0, result.output
    assert "Merged" in result.output
    assert "No shared identifier" in result.output
    assert len(_backups(db_path)) == 1
    assert [r["id"] for r in conn.execute("SELECT id FROM entities")] == ["keep1"]


@pytest.mark.parametrize("weak", ["dbrook", "/o=ExampleOrg/ou=Exchange Administrative Group"])
def test_a_handle_or_cut_off_dn_is_not_proof(conn, weak):
    _add(conn, "keep1", "Dana Brook", [weak])
    _add(conn, "drop1", "Robin Sample", [weak])
    assert check_merge(conn, "keep1", "drop1") == {"refused": None, "shared": []}


def test_check_merge_of_a_missing_record(conn):
    _add(conn, "keep1", "Dana Brook")
    with pytest.raises(ValueError, match="'gone' not found"):
        check_merge(conn, "keep1", "gone")
