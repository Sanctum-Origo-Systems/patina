"""Entity and data maintenance: merge, dedup, prune, reprocess."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from collections import Counter
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from patina.graph import _SLACK_ID_PAT as _SLACK_ID_RE
from patina.graph import (
    _dn_trailing_handle,
    _is_multi_identity,
    _pick_dn_holder,
    dn_display_label,
    dn_key,
    dn_keys,
    identifier_type,
    is_dn_label,
    is_id_fragment,
    normalize_name,
    pin_genuine_name,
    resolve_entity_id,
)
from patina.graph import _name_type_rank as _graph_name_type_rank
from patina.graph import normalize_name as _graph_normalize
from patina.models import IngestionOutcome
from patina.owner import normalize_alias
from patina.store import (
    ensure_entity_alias_provenance_table,
    promote_retain_only,
    record_alias_provenance,
)

_PROVENANCE_ADAPTER = "maintenance"


class StaleSnapshotError(Exception):
    """The store was modified between preview and confirm runs."""


class InvalidBackupError(Exception):
    """The file is not a backup that the store can be restored from."""


def store_snapshot_token(conn: sqlite3.Connection) -> str:
    """Compute a fingerprint of entity-relevant tables for stale-plan detection."""
    rows = conn.execute("SELECT id, type, name, aliases FROM entities ORDER BY id").fetchall()
    h = hashlib.sha256()
    for r in rows:
        h.update(f"{r['id']}|{r['type']}|{r['name']}|{r['aliases']}".encode())
    return h.hexdigest()[:16]


def _check_snapshot_token(conn: sqlite3.Connection, token: str | None) -> None:
    if token is not None:
        current = store_snapshot_token(conn)
        if current != token:
            raise StaleSnapshotError(
                f"Store changed since preview (expected {token}, got {current})"
            )


_NON_PERSON_RE = re.compile(
    r"\b("
    r"bot|Bot|BOT"
    r"|room|Room"
    r"|calendar|Calendar"
    r"|conference|Conference"
    r"|sync|Sync"
    r"|standup|Standup"
    r"|noreply|no-reply|no\.reply"
    r"|automated|Automated"
    r"|service|Service"
    r"|system|System"
    r"|notification|Notification"
    r"|webhook|Webhook"
    r"|alert|Alert"
    r")\b"
)

_ORG_SUFFIX_WORDS = frozenset(
    {
        "newsletter",
        "events",
        "research",
        "services",
        "office",
        "department",
        "committee",
        "foundation",
        "institute",
        "association",
        "corporation",
        "corp",
        "inc",
        "llc",
        "ltd",
        "center",
        "centre",
        "bureau",
        "agency",
        "academy",
        "council",
        "society",
        "network",
        "solutions",
        "technologies",
        "labs",
        "consulting",
        "advisory",
        "media",
        "press",
        "publishing",
        "ventures",
        "capital",
        "holdings",
        "studio",
        "partners",
        "operations",
        "logistics",
        "analytics",
        "communications",
        "engagement",
        "outreach",
        "bot",
        "service",
        "notifications",
        "automation",
    }
)

_ROLE_NOUNS = frozenset(
    {
        "manager",
        "director",
        "coordinator",
        "specialist",
        "consultant",
        "advisor",
        "representative",
        "administrator",
        "supervisor",
        "officer",
        "lead",
        "head",
        "chief",
        "president",
        "executive",
        "architect",
        "planner",
        "strategist",
    }
)

# Words of the two lists above that are also surnames (#769). When in doubt, a word
# belongs here: it only matters for a record that holds an identifier of one person.
_SURNAME_WORDS = frozenset(
    {
        "bureau",
        "center",
        "chief",
        "council",
        "head",
        "lead",
        "officer",
        "planner",
        "president",
        "press",
        "service",
    }
)

_NON_PERSON_SUFFIXES = (
    " bot",
    " Bot",
    " BOT",
    " Room",
    " room",
    " Calendar",
    " calendar",
    " (bot)",
    " (Bot)",
    " Team",
    " team",
    " List",
    " list",
    " Group",
    " group",
)

_NON_PERSON_PREFIXES = (
    "Bot ",
    "bot ",
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "do_not_reply",
)

_HYPHENATED_SERVICE_SUFFIXES = (
    "-bot",
    "-ci",
    "-noreply",
    "-commenter",
    "-automation",
)


_GRAMMAR_WORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "but",
        "for",
        "nor",
        "so",
        "yet",
        "in",
        "on",
        "at",
        "to",
        "of",
        "by",
        "with",
        "from",
        "into",
        "about",
        "through",
        "during",
        "before",
        "after",
        "between",
        "under",
        "over",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "has",
        "have",
        "had",
        "do",
        "does",
        "did",
        "would",
        "could",
        "should",
        "might",
        "not",
        "no",
        "that",
        "this",
        "who",
        "whom",
        "which",
        "what",
        "offered",
        "said",
        "mentioned",
        "asked",
        "told",
        "suggested",
    }
)

_NON_NAME_NOUNS = frozenset(
    {
        "office",
        "team",
        "project",
        "employee",
        "integration",
        "support",
        "meeting",
        "review",
        "feedback",
        "department",
        "group",
    }
)


_SLACK_ID_EXTRACT_RE = re.compile(r"^(?:slack:)?([UW][A-Z0-9]{4,})$", re.IGNORECASE)
_HANDLE_RE = re.compile(r"^[a-z][a-z0-9_]{1,}$")


def _collect_slack_ids(tokens: list[str]) -> set[str]:
    ids: set[str] = set()
    for token in tokens:
        m = _SLACK_ID_EXTRACT_RE.match(token.strip())
        if m and _SLACK_ID_RE.match(m.group(1).upper()):
            ids.add(m.group(1).upper())
    return ids


def _collect_emails(tokens: list[str]) -> set[str]:
    return {t.strip().lower() for t in tokens if "@" in t.strip()}


def is_plausible_person_name(name: str) -> bool:
    if not name or len(name) < 3 or len(name) > 50:
        return False
    if _SLACK_ID_RE.match(name):
        return True
    if any(c in name for c in "()[]/@:."):
        return False
    if name.isupper():
        return False
    words = name.split()
    if len(words) > 4:
        return False
    if sum(1 for w in words if w[0].isupper()) < 1:
        return False
    lower_words = {w.lower().rstrip(".,;!?") for w in words}
    if lower_words & _GRAMMAR_WORDS:
        return False
    if lower_words & _NON_NAME_NOUNS:
        return False
    return True


def _name_type_rank(name: str) -> int:
    """Graph display-label rank; a spaced name must also look like a person."""
    return _graph_name_type_rank(name, is_display_name=is_plausible_person_name)


def is_non_person(name: str) -> bool:
    if not name or len(name) < 2:
        return False
    if name.startswith("/O=") or name.startswith("/o="):
        return True
    if any(name.endswith(s) for s in _NON_PERSON_SUFFIXES):
        return True
    if any(name.startswith(s) for s in _NON_PERSON_PREFIXES):
        return True
    if "@" in name and not any(c == " " for c in name):
        local = name.split("@")[0]
        if _NON_PERSON_RE.search(local):
            return True
    if (
        "-" in name
        and " " not in name
        and "@" not in name
        and name == name.lower()
        and any(name.endswith(s) for s in _HYPHENATED_SERVICE_SUFFIXES)
    ):
        return True
    return False


def is_organization(name: str) -> bool:
    if not name or len(name) < 2:
        return False
    words = name.split()
    if len(words) < 2:
        return False
    last = words[-1].lower().rstrip(".,;!?")
    return last in _ORG_SUFFIX_WORDS or last in _ROLE_NOUNS


def _may_be_surname(name: str) -> bool:
    """True if the organization word that ends *name* can also be a person's surname.

    Not in a longer name, or after a word that only an organization or a role
    has, such as "Example Research Council" or "Department Head".
    """
    *given, last = (w.lower().rstrip(".,;!?") for w in name.split())
    clear_words = (_ORG_SUFFIX_WORDS | _ROLE_NOUNS | _NON_NAME_NOUNS) - _SURNAME_WORDS
    return len(given) in (1, 2) and last in _SURNAME_WORDS and clear_words.isdisjoint(given)


def is_person_with_organization_word(name: str, identifiers: list[str]) -> bool:
    """True for a person whose surname makes ``is_organization(name)`` true (#769).

    ``Robin Head`` is one only if *identifiers* hold a full DN, a Slack ID or a
    personal email address. The name alone can't tell.
    """
    return _may_be_surname(name) and _known_by(name, identifiers) is not None


_LEGACY_DN_RE = re.compile(r"^/[Oo]=")
_BARE_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
# The neutral name that a repair or a split gives to a record of several people.
_SINK_LABEL_RE = re.compile(r"^/O=SINK/", re.IGNORECASE)


def _is_junk_sender_name(name: str) -> bool:
    if _LEGACY_DN_RE.match(name):
        return True
    if _BARE_EMAIL_RE.match(name):
        return True
    return False


_DN_SMTP_RE = re.compile(
    r"/cn=(?P<smtp>[^/\s]+@[^/\s]+)$",
    re.IGNORECASE,
)

# Calendar text ends at the organizer when the event has no attendees (#651).
_ORGANIZER_RE = re.compile(r"Organizer:\s*(.+?)(?:,\s*Attendees:|\s*$)")


def _dn_trailing_smtp(dn: str) -> str | None:
    """Return the SMTP address from the trailing CN of an Exchange DN."""
    m = _DN_SMTP_RE.search(dn.strip())
    return m.group("smtp") if m else None


def _normalize_for_dedup(name: str) -> str:
    norm = _graph_normalize(name)
    norm = re.sub(r"[._\-]", " ", norm)
    return " ".join(norm.split())


def _handle_fits_name(handle: str, full_name: str) -> bool:
    """Check if a handle is a plausible abbreviation of a full name."""
    parts = full_name.strip().lower().split()
    if len(parts) < 2:
        return False
    first = parts[0]
    surname = parts[-1]
    h = re.sub(r"[._\-]", "", handle.strip().lower())
    for length in range(3, len(surname) + 1):
        if h.endswith(surname[:length]):
            return True
    if h == first + surname[0]:
        return True
    return False


def _alias_provenance_is_added(conn: sqlite3.Connection, entity_id: str, alias: str) -> bool:
    """True when the latest provenance row for (entity_id, alias) is 'added'."""
    row = conn.execute(
        "SELECT action FROM entity_alias_provenance WHERE entity_id = ? AND alias = ?"
        " ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (entity_id, alias),
    ).fetchone()
    return bool(row) and row["action"] == "added"


def _record_alias_changes(
    conn: sqlite3.Connection,
    entity_id: str,
    *,
    added: Iterable[str] = (),
    removed: Iterable[str] = (),
) -> None:
    """Record maintenance provenance rows for aliases added to / removed from an entity."""
    for alias in dict.fromkeys(added):
        record_alias_provenance(conn, entity_id, alias, adapter=_PROVENANCE_ADAPTER, action="added")
    for alias in dict.fromkeys(removed):
        record_alias_provenance(
            conn, entity_id, alias, adapter=_PROVENANCE_ADAPTER, action="removed"
        )


def _copy_database(src: sqlite3.Connection, dest: sqlite3.Connection) -> None:
    """Copy all committed content of src over dest in one transaction."""

    def fail_if_locked(status: int, _remaining: int, _total: int) -> None:
        # Connection.backup() retries a locked database forever. SQLite has already
        # waited for the connection's timeout by the time it reports one here.
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise sqlite3.OperationalError("database is locked")

    src.backup(dest, progress=fail_if_locked)


def _reserve_backup_path(db_path: Path) -> Path:
    """Create an empty backup file, never reusing one made in the same second."""
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    attempt = 0
    while True:
        suffix = f".db.bak.{ts}" + (f"-{attempt}" if attempt else "")
        backup_path = db_path.with_suffix(suffix)
        try:
            backup_path.touch(exist_ok=False)
        except FileExistsError:
            attempt += 1
        else:
            return backup_path


def backup_store(db_path: Path) -> Path:
    """Write every committed row, including rows only in the -wal, to a standalone file."""
    if not db_path.is_file():
        raise FileNotFoundError(f"Store not found: {db_path}")
    # mode=rw never creates the store, should it vanish after the check above.
    uri = f"{db_path.resolve().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as src:
        backup_path = _reserve_backup_path(db_path)
        try:
            shutil.copymode(db_path, backup_path)
            with closing(sqlite3.connect(str(backup_path))) as dest:
                _copy_database(src, dest)
                # The copy inherits WAL mode, which would need -wal and -shm files to open.
                dest.execute("PRAGMA journal_mode=DELETE")
        except BaseException:
            backup_path.unlink(missing_ok=True)
            raise
    return backup_path


# Present in every store version; later tables may be missing from an older backup.
_REQUIRED_STORE_TABLES = frozenset({"entities", "relationships", "claims", "observations"})


def _validate_backup(conn: sqlite3.Connection, backup_path: Path) -> None:
    try:
        problems = [r[0] for r in conn.execute("PRAGMA integrity_check").fetchall()]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.DatabaseError as exc:
        raise InvalidBackupError(f"Not a readable SQLite database: {backup_path} ({exc})") from exc
    if problems != ["ok"]:
        raise InvalidBackupError(f"Integrity check failed for {backup_path}: {problems[0]}")
    missing = _REQUIRED_STORE_TABLES - tables
    if missing:
        raise InvalidBackupError(
            f"Not a Patina store: {backup_path} (missing tables: {', '.join(sorted(missing))})"
        )


def restore_store(db_path: Path, backup_path: Path) -> None:
    """Return the store to the backup's contents, discarding every later change.

    The backup is validated first, and a rejected one leaves the store unchanged.
    The copy is a single SQLite transaction on the store rather than a file swap,
    so an existing -wal is superseded instead of replayed, and a failure part-way
    rolls back.
    """
    if not backup_path.is_file():
        raise FileNotFoundError(f"Backup not found: {backup_path}")
    if db_path.exists() and backup_path.samefile(db_path):
        raise InvalidBackupError(f"Backup and store are the same file: {db_path}")
    # The immutable open below ignores a -wal, so its commits would be lost silently.
    backup_wal = backup_path.with_name(f"{backup_path.name}-wal")
    if backup_wal.exists() and backup_wal.stat().st_size > 0:
        raise InvalidBackupError(f"Backup is not standalone, it has a -wal file: {backup_wal}")

    # immutable=1 keeps SQLite from writing to the backup or creating files beside it.
    uri = f"{backup_path.resolve().as_uri()}?immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as src:
        _validate_backup(src, backup_path)
        with closing(sqlite3.connect(str(db_path))) as dest:
            _copy_database(src, dest)


def rewire_entity_references(
    conn: sqlite3.Connection,
    keep_id: str,
    drop_id: str,
) -> dict:
    counts = {
        "observations": 0,
        "claims": 0,
        "relationships": 0,
        "predictions": 0,
        "style_exemplars": 0,
        "action_queue": 0,
    }

    cur = conn.execute(
        "UPDATE observations SET sender_entity_id = ? WHERE sender_entity_id = ?",
        (keep_id, drop_id),
    )
    counts["observations"] = cur.rowcount

    cur = conn.execute(
        "UPDATE claims SET subject_id = ? WHERE subject_id = ?",
        (keep_id, drop_id),
    )
    counts["claims"] = cur.rowcount

    cur = conn.execute(
        "UPDATE relationships SET subject_id = ? WHERE subject_id = ?",
        (keep_id, drop_id),
    )
    r_subj = cur.rowcount
    cur = conn.execute(
        "UPDATE relationships SET object_id = ? WHERE object_id = ?",
        (keep_id, drop_id),
    )
    counts["relationships"] = r_subj + cur.rowcount

    conn.execute(
        "DELETE FROM relationships WHERE subject_id = ? AND object_id = ?",
        (keep_id, keep_id),
    )

    cur = conn.execute(
        "UPDATE predictions SET entity_id = ? WHERE entity_id = ?",
        (keep_id, drop_id),
    )
    counts["predictions"] = cur.rowcount

    cur = conn.execute(
        "UPDATE style_exemplars SET sender_entity_id = ? WHERE sender_entity_id = ?",
        (keep_id, drop_id),
    )
    se = cur.rowcount
    cur = conn.execute(
        "UPDATE style_exemplars SET recipient_entity_id = ? WHERE recipient_entity_id = ?",
        (keep_id, drop_id),
    )
    counts["style_exemplars"] = se + cur.rowcount

    existing_profile = conn.execute(
        "SELECT 1 FROM style_profiles WHERE entity_id = ?", (keep_id,)
    ).fetchone()
    if existing_profile:
        conn.execute("DELETE FROM style_profiles WHERE entity_id = ?", (drop_id,))
    else:
        conn.execute(
            "UPDATE style_profiles SET entity_id = ? WHERE entity_id = ?",
            (keep_id, drop_id),
        )

    cur = conn.execute(
        "UPDATE action_queue SET target_entity_id = ? WHERE target_entity_id = ?",
        (keep_id, drop_id),
    )
    counts["action_queue"] = cur.rowcount

    return counts


def check_merge(conn: sqlite3.Connection, keep_id: str, drop_id: str) -> dict:
    """Say whether two records may be one person, and what proves it (#756). Writes nothing.

    ``refused`` is the reason why they must not be merged, or None: together
    they hold several full DNs or several Slack IDs. ``shared`` names the kinds
    of identifier both hold. If it is empty, nothing proves that they are the
    same person, and a person has to decide.
    """
    tokens = {}
    for eid in (keep_id, drop_id):
        row = conn.execute("SELECT name, aliases FROM entities WHERE id = ?", (eid,)).fetchone()
        if not row:
            raise ValueError(f"Entity '{eid}' not found")
        tokens[eid] = [row["name"], *(a for a in json.loads(row["aliases"] or "[]") if a)]
    if keep_id == drop_id:
        return {"refused": f"{keep_id} can't be merged into itself", "shared": []}

    for eid in (keep_id, drop_id):
        if _is_multi_identity("", tokens[eid]):
            return {"refused": f"{eid} already mixes several people", "shared": []}
    keep, drop = tokens[keep_id], tokens[drop_id]
    if _is_multi_identity("", keep + drop):
        kind = "full directory names" if len(dn_keys(keep + drop)) > 1 else "Slack IDs"
        return {"refused": f"the records hold different {kind}", "shared": []}

    proofs = {
        "full directory name": dn_keys(keep) & dn_keys(drop),
        "email address": _proof_emails(keep) & _proof_emails(drop),
        "Slack ID": _collect_slack_ids(keep) & _collect_slack_ids(drop),
    }
    return {"refused": None, "shared": [kind for kind, same in proofs.items() if same]}


def merge_entities(
    conn: sqlite3.Connection,
    keep_id: str,
    drop_id: str,
    *,
    dry_run: bool = False,
) -> dict:
    keep = conn.execute("SELECT * FROM entities WHERE id = ?", (keep_id,)).fetchone()
    drop = conn.execute("SELECT * FROM entities WHERE id = ?", (drop_id,)).fetchone()

    if not keep:
        raise ValueError(f"Entity '{keep_id}' not found")
    if not drop:
        raise ValueError(f"Entity '{drop_id}' not found")

    keep_aliases = json.loads(keep["aliases"] or "[]")
    drop_aliases = json.loads(drop["aliases"] or "[]")
    # A short name taken from a DN is a display label, never an alias (#731).
    gained_tokens = list(drop_aliases)
    if not is_dn_label(drop["name"], drop_aliases):
        gained_tokens.append(drop["name"])
    gained_tokens = pin_genuine_name(keep["name"], keep_aliases, gained_tokens)
    merged_aliases = list(set(keep_aliases + gained_tokens))

    obs_count = conn.execute(
        "SELECT COUNT(*) AS c FROM observations WHERE sender_entity_id = ?",
        (drop_id,),
    ).fetchone()["c"]
    claim_count = conn.execute(
        "SELECT COUNT(*) AS c FROM claims WHERE subject_id = ?",
        (drop_id,),
    ).fetchone()["c"]
    rel_count = conn.execute(
        "SELECT COUNT(*) AS c FROM relationships WHERE subject_id = ? OR object_id = ?",
        (drop_id, drop_id),
    ).fetchone()["c"]

    result = {
        "keep_id": keep_id,
        "keep_name": keep["name"],
        "drop_id": drop_id,
        "drop_name": drop["name"],
        "observations_moved": obs_count,
        "claims_moved": claim_count,
        "relationships_moved": rel_count,
    }

    if dry_run:
        return result

    rewire_entity_references(conn, keep_id, drop_id)

    # Provenance follows the aliases to the survivor; rows are moved, not copied,
    # so the table's row count only grows for aliases with no live 'added' row.
    ensure_entity_alias_provenance_table(conn)
    conn.execute(
        "UPDATE entity_alias_provenance SET entity_id = ? WHERE entity_id = ?",
        (keep_id, drop_id),
    )
    gained = [
        a
        for a in merged_aliases
        if a not in keep_aliases and not _alias_provenance_is_added(conn, keep_id, a)
    ]
    lost = [a for a in keep_aliases + drop_aliases if a not in merged_aliases]
    _record_alias_changes(conn, keep_id, added=gained, removed=lost)

    conn.execute(
        "UPDATE entities SET aliases = ? WHERE id = ?",
        (json.dumps(merged_aliases), keep_id),
    )

    first_seen_keep = keep["first_seen"] or ""
    first_seen_drop = drop["first_seen"] or ""
    if first_seen_drop and (not first_seen_keep or first_seen_drop < first_seen_keep):
        conn.execute(
            "UPDATE entities SET first_seen = ? WHERE id = ?",
            (first_seen_drop, keep_id),
        )

    last_seen_keep = keep["last_seen"] or ""
    last_seen_drop = drop["last_seen"] or ""
    if last_seen_drop and last_seen_drop > last_seen_keep:
        conn.execute(
            "UPDATE entities SET last_seen = ? WHERE id = ?",
            (last_seen_drop, keep_id),
        )

    conn.execute("DELETE FROM entities WHERE id = ?", (drop_id,))
    conn.commit()

    return result


def _is_truncated_dn(value: str) -> bool:
    """Return True for legacy DNs that lack a CN component (never an identifier)."""
    return identifier_type(value.strip()) is None


SHAPE_HANDLE_ALIAS = "handle_alias_of_person"
SHAPE_FIRST_NAME = "first_name_only"

# Product and tool names that are never a person's first name (#542). Lowercase,
# matched case-insensitively; extending the list is a code change.
NON_PERSON_TOKENS = frozenset(
    {
        "asana",
        "confluence",
        "docker",
        "figma",
        "github",
        "gitlab",
        "jira",
        "notion",
        "outlook",
        "slack",
        "teams",
        "trello",
        "zoom",
    }
)


def _looks_like_first_name(name: str) -> bool:
    """A capitalized token that is not a known product or tool name."""
    token = name.strip()
    return token[:1].isupper() and token.lower() not in NON_PERSON_TOKENS


# Local parts that the word-bounded, case-sensitive _NON_PERSON_RE misses (#546, #764).
# Ingest drops mail from these too, so only add a word that can't be a person's name.
_AUTOMATED_LOCAL_RE = re.compile(
    r"(?:^|[._+-])("
    r"notifications|alerts|updates|digest|news"
    r"|bounces?|mailer-daemon|donotreply|do-not-reply|do_not_reply"
    r"|no[._-]?reply|newsletters?"
    r")(?:$|[._+-])",
    re.IGNORECASE,
)


def is_automated_address(address: str) -> bool:
    """An email address or mailbox handle whose local part is notification-style."""
    local = address.strip().split("@", 1)[0]
    return bool(local) and bool(_NON_PERSON_RE.search(local) or _AUTOMATED_LOCAL_RE.search(local))


# Observation sources written before the per-adapter source names (#556).
_LEGACY_SOURCES = frozenset({"email"})

# Calendar invite and notification subject prefixes (#556).
_INVITE_SUBJECT_RE = re.compile(
    r"^\s*(?:"
    r"(?:updated |new )?invitation(?: from [^:]*)?"
    r"|accepted|declined|tentative|tentatively accepted"
    r"|cancell?ed(?: event| meeting)?"
    r"|(?:new|updated|cancell?ed) event"
    r"|meeting (?:request|update|cancell?ed)"
    r")\s*:",
    re.IGNORECASE,
)
# Share and mention notification subjects: "<anyone> added you to <anything>" (#562).
_SHARE_SUBJECT_RE = re.compile(
    r"^\s*\S.*?\s(?:"
    r"(?:added|invited) you to\s+\S"
    r"|shared\s+\S.*?\swith you\b"
    r"|mentioned you in\s+\S"
    r")",
    re.IGNORECASE,
)
_REPLY_SUBJECT_RE = re.compile(r"^\s*(?:re|aw|antw)\s*:", re.IGNORECASE)
_TEXT_SUBJECT_RE = re.compile(r"^\s*\[Subject:\s*(.*?)\]")


def _observation_subject(text: str | None, meta: dict) -> str:
    """The subject from metadata, a ``[Subject: ...]`` prefix, or the first text line."""
    if meta.get("subject"):
        return str(meta["subject"])
    text = text or ""
    m = _TEXT_SUBJECT_RE.match(text)
    if m:
        return m.group(1)
    return text.strip().split("\n", 1)[0]


def _is_automated_by_structure(conn: sqlite3.Connection, ent: dict, obs_rows: list) -> bool:
    """An address-less sender whose observations all look like legacy invites (#556).

    Needs at least two observations, every one from a legacy source, with an
    invite or notification subject, and none in a reply thread: a reply
    subject, an ``in_reply_to`` header, or a thread another sender posted in.
    """
    if len(obs_rows) < 2:
        return False
    for r in obs_rows:
        if r["source"] not in _LEGACY_SOURCES:
            return False
        meta = json.loads(r["metadata"] or "{}")
        subject = _observation_subject(r["text"], meta)
        if _REPLY_SUBJECT_RE.match(subject) or meta.get("in_reply_to"):
            return False
        if not (_INVITE_SUBJECT_RE.match(subject) or _SHARE_SUBJECT_RE.match(subject)):
            return False
        if (
            r["thread_id"]
            and conn.execute(
                "SELECT 1 FROM observations WHERE thread_id = ? AND id != ?"
                " AND (sender_entity_id IS NULL OR sender_entity_id != ?) LIMIT 1",
                (r["thread_id"], r["id"], ent["id"]),
            ).fetchone()
        ):
            return False
    return True


def _is_automated_sender(conn: sqlite3.Connection, ent: dict) -> bool:
    """A sender whose every known address is an automated, notification-style one (#546).

    Addresses come from the entity's email aliases, every email alias its
    provenance ever recorded, and the sender DN on each of its observations.
    Any other alias (Slack ID, DN, handle), a Slack sender or a DN with no
    readable mailbox counts as a person signal.

    With no address anywhere, the entity is automated only on structural
    evidence from its observations (#556): at least two, every one from a
    legacy source (``email``), every one an invite or notification subject
    ("Invitation: ...", "Accepted: ...") or a share or mention notification
    ("... added you to ...", #562) and none in a reply thread. Any one
    of these signals alone is not enough, and the name is never consulted.
    """
    name_key = normalize_name(ent["name"])
    addresses: list[str] = []
    for alias in ent["aliases"]:
        if "@" in alias:
            addresses.append(alias)
        elif normalize_name(normalize_alias(alias)) != name_key:
            return False

    ensure_entity_alias_provenance_table(conn)
    rows = conn.execute(
        "SELECT DISTINCT alias FROM entity_alias_provenance WHERE entity_id = ?",
        (ent["id"],),
    ).fetchall()
    addresses.extend(r["alias"] for r in rows if "@" in r["alias"])

    obs_rows = conn.execute(
        "SELECT id, source, thread_id, text, metadata FROM observations WHERE sender_entity_id = ?",
        (ent["id"],),
    ).fetchall()
    if not obs_rows:
        return False
    for r in obs_rows:
        meta = json.loads(r["metadata"] or "{}")
        if meta.get("sender_slack_id"):
            return False
        dn = meta.get("sender_dn")
        if dn:
            mailbox = _dn_trailing_smtp(dn) or _dn_trailing_handle(dn)
            if not mailbox:
                return False
            addresses.append(mailbox)

    if not addresses:
        return _is_automated_by_structure(conn, ent, obs_rows)
    return all(is_automated_address(a) for a in addresses)


def _collect_dns(tokens: list[str]) -> set[str]:
    return {t.strip().upper() for t in tokens if identifier_type(t.strip()) == "dn"}


def _is_full_name(name: str) -> bool:
    return identifier_type(name.strip()) == "display_name"


def _is_first_name(name: str) -> bool:
    """A single capitalized word ("Dana"), unlike a lowercase handle ("dbrook")."""
    name = name.strip()
    return len(name) >= 2 and name.isalpha() and name[0].isupper() and name[1:].islower()


def _handle_alias_keys(p: dict) -> set[str]:
    keys = set()
    for alias in p["aliases"]:
        clean = normalize_alias(alias).strip().lstrip("@")
        if clean and identifier_type(clean) == "handle":
            keys.add(normalize_name(clean))
    return keys


def _find_person_shapes(
    conn: sqlite3.Connection,
    sender_ids: set[str],
    flagged_ids: set[str],
) -> tuple[list[tuple[str, str, str, str]], list[dict], set[str]]:
    """Find one person split across a handle- or first-name entity and a full-name one.

    Shape A (``handle_alias_of_person``): a handle-named person whose normalized
    name is a handle alias of exactly one full-name person merges into it; when
    the holder is a first-name-only person ("Dana" holding "dbrook") it goes to
    review instead, so the first-name entity never survives the handle.
    Shape B (``first_name_only``): a first-name-only person whose first name
    matches exactly one full-name person merges only on a shared Slack ID,
    email or full DN; otherwise it goes to review. Lowercase handles, product
    names and senders seen only from automated addresses still go to review
    but without the ``first_name_only`` label.

    Returns (merge pairs as (drop_id, keep_id, shape, match), review entries,
    entity ids to keep out of every merge group).
    """
    rows = conn.execute(
        "SELECT id, name, aliases, is_owner FROM entities WHERE type = 'person'"
    ).fetchall()
    persons = [
        {
            "id": r["id"],
            "name": r["name"],
            "aliases": json.loads(r["aliases"] or "[]"),
            "is_owner": bool(r["is_owner"]),
        }
        for r in rows
    ]
    full_names = [p for p in persons if _is_full_name(p["name"])]

    handle_holders: dict[str, list[dict]] = {}
    for p in full_names:
        for key in _handle_alias_keys(p):
            handle_holders.setdefault(key, []).append(p)

    # A first-name-only person whose only handle alias is another person's handle.
    first_name_handle_holders: dict[str, list[dict]] = {}
    for p in persons:
        if not _is_first_name(p["name"]):
            continue
        keys = _handle_alias_keys(p) - {normalize_name(p["name"])}
        if len(keys) == 1:
            first_name_handle_holders.setdefault(keys.pop(), []).append(p)

    first_name_holders: dict[str, list[dict]] = {}
    for p in full_names:
        words = normalize_name(p["name"]).split()
        if words:
            first_name_holders.setdefault(words[0], []).append(p)

    singles = [
        p
        for p in persons
        if not p["is_owner"]
        and p["id"] not in flagged_ids
        and identifier_type(p["name"].strip()) == "handle"
        and len(normalize_name(p["name"])) >= 2
    ]
    first_name_counts: dict[str, int] = {}
    for p in singles:
        key = normalize_name(p["name"])
        if key in first_name_holders:
            first_name_counts[key] = first_name_counts.get(key, 0) + 1

    pairs: list[tuple[str, str, str, str]] = []
    review: list[dict] = []
    excluded: set[str] = set()

    def _review(ent: dict, shape: str | None, reason: str, others: list[dict]) -> None:
        excluded.add(ent["id"])
        review.append(
            {
                "id": ent["id"],
                "name": ent["name"],
                "aliases": ent["aliases"],
                "reason": reason,
                **({"shape": shape} if shape else {}),
                "related": [o["name"] for o in others],
            }
        )

    def _blocker(ent: dict, other: dict) -> str | None:
        if ent["is_owner"] or other["is_owner"]:
            return "owner"
        if any(_is_multi_identity(e["name"], e["aliases"]) for e in (ent, other)):
            return "multi-identity"
        ent_tokens = [ent["name"]] + ent["aliases"]
        other_tokens = [other["name"]] + other["aliases"]
        ent_slack, other_slack = _collect_slack_ids(ent_tokens), _collect_slack_ids(other_tokens)
        if ent_slack and other_slack and ent_slack.isdisjoint(other_slack):
            return "conflicting Slack IDs"
        if len(dn_keys(ent_tokens + other_tokens)) > 1:
            return REASON_DIFFERENT_DNS
        return None

    for ent in singles:
        key = normalize_name(ent["name"])
        tokens = [ent["name"]] + ent["aliases"]

        if key in first_name_holders:
            # Shape B: a name match alone never merges.
            matches = [m for m in first_name_holders[key] if m["id"] != ent["id"]]
            if len(matches) != 1 or first_name_counts[key] != 1:
                continue
            match = matches[0]
            match_tokens = [match["name"]] + match["aliases"]
            shared = (
                (_collect_slack_ids(tokens) & _collect_slack_ids(match_tokens))
                or (_collect_emails(tokens) & _collect_emails(match_tokens))
                or (_collect_dns(tokens) & _collect_dns(match_tokens))
            )
            # Only the review label depends on the name looking like a first name.
            looks_human = _looks_like_first_name(ent["name"]) and not (
                ent["id"] in sender_ids and _is_automated_sender(conn, ent)
            )
            review_shape = SHAPE_FIRST_NAME if looks_human else None
            if not shared:
                _review(ent, review_shape, review_shape or "name match", [match])
                continue
            reason = _blocker(ent, match)
            if reason:
                _review(ent, review_shape, reason, [match])
                continue
            pairs.append((ent["id"], match["id"], SHAPE_FIRST_NAME, sorted(shared)[0].lower()))
            continue

        # Shape A: the handle is an alias of a full-name person.
        holders = [h for h in handle_holders.get(key, []) if h["id"] != ent["id"]]
        first_name_holders_of_key = [
            h for h in first_name_handle_holders.get(key, []) if h["id"] != ent["id"]
        ]
        if is_dn_label(ent["name"], ent["aliases"]):
            # A short name taken from a DN only suggests a match (#731). A shared
            # full DN is left to the identifier grouping in find_dedup_candidates.
            others = holders + first_name_holders_of_key
            own_dns = _collect_dns(tokens)
            if others and not any(own_dns & _collect_dns(o["aliases"]) for o in others):
                _review(ent, SHAPE_HANDLE_ALIAS, "short name taken from a DN", others)
            continue
        if len(holders) + len(first_name_holders_of_key) > 1:
            _review(
                ent,
                SHAPE_HANDLE_ALIAS,
                "ambiguous handle alias",
                holders + first_name_holders_of_key,
            )
            continue
        if first_name_holders_of_key:
            # The first-name holder must never survive the handle entity: review only.
            _review(ent, SHAPE_HANDLE_ALIAS, "first-name alias holder", first_name_holders_of_key)
            continue
        if not holders:
            continue
        holder = holders[0]
        reason = _blocker(ent, holder)
        if reason:
            _review(ent, SHAPE_HANDLE_ALIAS, reason, [holder])
            continue
        if ent["id"] in sender_ids:
            pairs.append((ent["id"], holder["id"], SHAPE_HANDLE_ALIAS, key))

    return pairs, review, excluded


REASON_DIFFERENT_DNS = "different full DNs"


def find_dedup_candidates(conn: sqlite3.Connection) -> dict:
    """Group records that are the same person, and list the unclear ones for review.

    A full DN identifies one person, so records with different full DNs are
    never grouped, also not through a third record (#757).
    """
    rows = conn.execute("SELECT id, name, aliases FROM entities WHERE is_owner = 0").fetchall()

    entities = []
    for r in rows:
        aliases = json.loads(r["aliases"] or "[]")
        entities.append(
            {
                "id": r["id"],
                "name": r["name"],
                "aliases": aliases,
            }
        )

    if not entities:
        return {"candidates": [], "needs_review": []}

    needs_review = []
    clean = []
    for ent in entities:
        all_tokens = [ent["name"]] + ent["aliases"]
        if len(_collect_slack_ids(all_tokens)) > 1:
            needs_review.append({**ent, "reason": "multiple Slack IDs"})
        elif len(dn_keys(all_tokens)) > 1:
            needs_review.append({**ent, "reason": "multiple full DNs"})
        else:
            clean.append(ent)

    sender_ids = {
        r["sender_entity_id"]
        for r in conn.execute(
            "SELECT DISTINCT sender_entity_id FROM observations WHERE sender_entity_id IS NOT NULL"
        ).fetchall()
    }

    shape_pairs, shape_review, shape_excluded = _find_person_shapes(
        conn, sender_ids, {r["id"] for r in needs_review}
    )
    needs_review.extend(shape_review)
    entities = [e for e in clean if e["id"] not in shape_excluded]

    if not entities:
        return {"candidates": [], "needs_review": needs_review}

    # A name that is only a short name taken from a DN never groups entities (#731).
    dn_label_ids = {e["id"] for e in entities if is_dn_label(e["name"], e["aliases"])}

    name_by_handle: dict[str, list[dict]] = {}
    for ent in entities:
        if ent["id"] in dn_label_ids:
            continue
        key = ent["name"].strip().lower()
        if _HANDLE_RE.match(key) and not _SLACK_ID_RE.match(key.upper()):
            name_by_handle.setdefault(key, []).append(ent)

    alias_holders_by_handle: dict[str, list[dict]] = {}
    for ent in entities:
        if _name_type_rank(ent["name"]) != 0:
            continue
        for alias in ent["aliases"]:
            akey = alias.strip().lower()
            if _HANDLE_RE.match(akey) and not _SLACK_ID_RE.match(akey.upper()):
                alias_holders_by_handle.setdefault(akey, []).append(ent)

    ambiguous_handle_ids: set[str] = set()
    for handle_key, holders in alias_holders_by_handle.items():
        if len(holders) > 1:
            for named_ent in name_by_handle.get(handle_key, []):
                if named_ent["id"] not in ambiguous_handle_ids:
                    ambiguous_handle_ids.add(named_ent["id"])
                    needs_review.append({**named_ent, "reason": "ambiguous handle alias"})

    if ambiguous_handle_ids:
        entities = [e for e in entities if e["id"] not in ambiguous_handle_ids]

    if not entities:
        return {"candidates": [], "needs_review": needs_review}

    entity_hard_ids = []
    for ent in entities:
        all_tokens = [ent["name"]] + ent["aliases"]
        entity_hard_ids.append(
            {
                "slack_ids": _collect_slack_ids(all_tokens),
                "emails": _collect_emails(all_tokens),
                "dns": dn_keys(all_tokens),
            }
        )

    ident_map: dict[str, list[int]] = {}
    for i, ent in enumerate(entities):
        seen: set[str] = set()
        name_tokens = [] if ent["id"] in dn_label_ids else [ent["name"]]
        for token in name_tokens + ent["aliases"]:
            if _is_truncated_dn(token):
                continue
            key = token.strip().lower()
            if key and len(key) >= 2 and key not in seen:
                seen.add(key)
                is_foreign_handle = (
                    token != ent["name"]
                    and _HANDLE_RE.match(key)
                    and not _SLACK_ID_RE.match(key.upper())
                )
                if is_foreign_handle:
                    if _name_type_rank(ent["name"]) != 0:
                        continue
                    named = [
                        n
                        for n in name_by_handle.get(key, [])
                        if n["id"] not in ambiguous_handle_ids
                    ]
                    holders = alias_holders_by_handle.get(key, [])
                    if not (len(named) == 1 and named[0]["id"] in sender_ids and len(holders) == 1):
                        continue
                ident_map.setdefault(key, []).append(i)

    parent = list(range(len(entities)))
    group_slack = [h["slack_ids"].copy() for h in entity_hard_ids]
    group_emails = [h["emails"].copy() for h in entity_hard_ids]
    group_dns = [h["dns"].copy() for h in entity_hard_ids]
    blocked_slack_conflict: set[int] = set()
    dn_conflict: set[int] = set()

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return
        sa, sb = group_slack[ra], group_slack[rb]
        if sa and sb and sa.isdisjoint(sb):
            blocked_slack_conflict.add(a)
            blocked_slack_conflict.add(b)
            return
        if len(group_dns[ra] | group_dns[rb]) > 1:
            dn_conflict.update((a, b))
            return
        ea, eb = group_emails[ra], group_emails[rb]
        if ea and eb and ea.isdisjoint(eb):
            return
        parent[ra] = rb
        group_slack[rb] |= sa
        group_emails[rb] |= ea
        group_dns[rb] |= group_dns[ra]

    pair_match: dict[tuple[int, int], str] = {}
    for ident, indices in ident_map.items():
        if len(indices) < 2:
            continue
        if len(set().union(*(entity_hard_ids[i]["dns"] for i in indices))) > 1:
            # Different people share this token, so it can't say which of them a
            # record without a DN is. Equal DNs are still grouped by the DN itself.
            dn_conflict.update(indices)
            continue
        for j in range(1, len(indices)):
            a, b = indices[0], indices[j]
            pair = (min(a, b), max(a, b))
            if pair not in pair_match:
                pair_match[pair] = ident
            _union(a, b)

    index_by_id = {e["id"]: i for i, e in enumerate(entities)}
    shape_by_pair: dict[tuple[int, int], str] = {}
    shape_keep: set[int] = set()
    for drop_id, keep_id, shape, ident in shape_pairs:
        a, b = index_by_id.get(drop_id), index_by_id.get(keep_id)
        if a is None or b is None:
            continue
        pair = (min(a, b), max(a, b))
        pair_match.setdefault(pair, ident)
        shape_by_pair[pair] = shape
        shape_keep.add(b)
        _union(a, b)

    groups_map: dict[int, list[int]] = {}
    for i in range(len(entities)):
        root = _find(i)
        groups_map.setdefault(root, []).append(i)

    for indices in groups_map.values():
        if len(indices) == 1 and indices[0] in blocked_slack_conflict:
            needs_review.append({**entities[indices[0]], "reason": "conflicting Slack IDs"})
    for i in sorted(dn_conflict):
        needs_review.append({**entities[i], "reason": REASON_DIFFERENT_DNS})

    candidates = []
    for indices in groups_map.values():
        if len(indices) < 2:
            continue

        group = [entities[i] for i in indices]
        idx_set = set(indices)
        group_shape = next(
            (s for p, s in shape_by_pair.items() if p[0] in idx_set and p[1] in idx_set), None
        )
        shape_tag = {"shape": group_shape} if group_shape else {}

        group_names_lower = {e["name"].strip().lower() for e in group}
        group_names_lower |= {normalize_name(e["name"]) for e in group}
        send_to_review = False
        for pair, ident in pair_match.items():
            if pair[0] in idx_set and pair[1] in idx_set:
                if (
                    _HANDLE_RE.match(ident)
                    and not _SLACK_ID_RE.match(ident.upper())
                    and ident not in group_names_lower
                ):
                    send_to_review = True
                    break
        if send_to_review:
            needs_review.extend(group)
            continue

        send_to_review = False
        for pair, ident in pair_match.items():
            if pair[0] not in idx_set or pair[1] not in idx_set:
                continue
            if not (_HANDLE_RE.match(ident) and not _SLACK_ID_RE.match(ident.upper())):
                continue
            for a_idx, b_idx in ((pair[0], pair[1]), (pair[1], pair[0])):
                fn_ent = entities[a_idx]
                if _name_type_rank(fn_ent["name"]) != 0 and a_idx not in shape_keep:
                    continue
                if entity_hard_ids[a_idx]["slack_ids"]:
                    continue
                if not entity_hard_ids[b_idx]["slack_ids"]:
                    continue
                if not _handle_fits_name(ident, fn_ent["name"]):
                    send_to_review = True
                    break
            if send_to_review:
                break
        if send_to_review:
            for ent in group:
                needs_review.append({**ent, "reason": "handle-name mismatch", **shape_tag})
            continue

        obs_counts = {}
        for ent in group:
            obs_counts[ent["id"]] = conn.execute(
                "SELECT COUNT(*) AS c FROM observations WHERE sender_entity_id = ?",
                (ent["id"],),
            ).fetchone()["c"]

        # The full-name side of a shape pair survives even when its name
        # does not look like a plausible display name (e.g. all lowercase).
        shape_keep_ids = {entities[i]["id"] for i in shape_keep & idx_set}
        sorted_group = sorted(
            group,
            key=lambda e: (
                0 if e["id"] in shape_keep_ids else _name_type_rank(e["name"]),
                -obs_counts[e["id"]],
            ),
        )
        keep = sorted_group[0]

        match_ident = ""
        for pair, ident in pair_match.items():
            if pair[0] in idx_set and pair[1] in idx_set:
                match_ident = ident
                break

        candidates.append(
            {
                "keep": keep,
                "drop": sorted_group[1:],
                "match_identifier": match_ident,
                "shape": group_shape,
            }
        )

    return {"candidates": candidates, "needs_review": needs_review}


def _load_records(conn: sqlite3.Connection, entity_id: str | None = None) -> dict[str, dict]:
    """ID, name and aliases of every entity, or of one."""
    where, args = ("", ()) if entity_id is None else (" WHERE id = ?", (entity_id,))
    return {
        r["id"]: {"id": r["id"], "name": r["name"], "aliases": json.loads(r["aliases"] or "[]")}
        for r in conn.execute(f"SELECT id, name, aliases FROM entities{where}", args)
    }


def _dedup_merge(
    conn: sqlite3.Connection, records: dict[str, dict], keep_id: str, drop_id: str, *, dry_run: bool
) -> dict:
    """Merge two entities, or preview it, and keep *records* in step either way."""
    merge_result = merge_entities(conn, keep_id, drop_id, dry_run=dry_run)
    keep, drop = records[keep_id], records.pop(drop_id)
    if dry_run:
        # The same aliases as merge_entities would store.
        gained = list(drop["aliases"])
        if not is_dn_label(drop["name"], drop["aliases"]):
            gained.append(drop["name"])
        gained = pin_genuine_name(keep["name"], keep["aliases"], gained)
        keep["aliases"] = list(set(keep["aliases"] + gained))
    else:
        records.update(_load_records(conn, keep_id))
    return merge_result


def _merge_aliases_collide(records: dict[str, dict], keep: dict, drop: dict) -> bool:
    """True when a third entity holds a name or alias that *keep* would gain."""
    gained = {drop["name"], *drop["aliases"]} - {keep["name"], *keep["aliases"]}
    norms = {norm for norm in map(_normalize_for_dedup, gained) if norm}
    return any(
        _normalize_for_dedup(token) in norms
        for r in records.values()
        if r["id"] not in (keep["id"], drop["id"])
        for token in (r["name"], *r["aliases"])
    )


def _holds_different_dns(*records: dict) -> bool:
    return len(dn_keys(t for r in records for t in (r["name"], *r["aliases"]))) > 1


def _pre_merge_slack_drops(
    conn: sqlite3.Connection,
    records: dict[str, dict],
    drops: list[dict],
    result: dict,
    match_id: str,
    *,
    dry_run: bool = False,
) -> list[dict]:
    """Merge drop entities that share a Slack ID with each other.

    When a dedup group has multiple drops sharing a Slack ID, merge them
    first (handle-named entity wins over ID-named one) so the subsequent
    keep-vs-drop merge sees only one drop holding that Slack ID and the
    alias collision with the now-deleted entity disappears.

    Returns the remaining drops.
    """
    if len(drops) < 2:
        return drops

    drop_slack_ids: list[set[str]] = []
    for d in drops:
        tokens = [d["name"]] + d.get("aliases", [])
        drop_slack_ids.append(_collect_slack_ids(tokens))

    n = len(drops)
    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        for j in range(i + 1, n):
            si, sj = drop_slack_ids[i], drop_slack_ids[j]
            if si and sj and not si.isdisjoint(sj):
                ri, rj = _find(i), _find(j)
                if ri != rj:
                    parent[ri] = rj

    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(_find(i), []).append(i)

    remaining: list[dict] = []
    for indices in groups.values():
        if len(indices) == 1:
            remaining.append(drops[indices[0]])
            continue

        group_drops = [drops[i] for i in indices]
        obs_counts: dict[str, int] = {}
        for d in group_drops:
            obs_counts[d["id"]] = conn.execute(
                "SELECT COUNT(*) AS c FROM observations WHERE sender_entity_id = ?",
                (d["id"],),
            ).fetchone()["c"]

        sorted_drops = sorted(
            group_drops,
            key=lambda d: (_name_type_rank(d["name"]), -obs_counts[d["id"]]),
        )
        sub_keep_id = sorted_drops[0]["id"]

        for sub_drop in sorted_drops[1:]:
            if _holds_different_dns(records[sub_keep_id], records[sub_drop["id"]]):
                result["needs_review"].append({**sub_drop, "reason": REASON_DIFFERENT_DNS})
                continue
            mr = _dedup_merge(conn, records, sub_keep_id, sub_drop["id"], dry_run=dry_run)
            mr["match_identifier"] = match_id
            result["merges"].append(mr)
            result["entities_merged"] += 1

        remaining.append(records[sub_keep_id])

    return remaining


def _collision_outcome(keep: dict, drop: dict, shape_tag: dict) -> tuple[str, dict] | None:
    """Where a pair with an alias collision is reported, or None if it may still merge."""
    keep_tokens = [keep["name"]] + keep["aliases"]
    drop_tokens = [drop["name"]] + drop["aliases"]
    keep_slacks, drop_slacks = _collect_slack_ids(keep_tokens), _collect_slack_ids(drop_tokens)
    if keep_slacks & drop_slacks:
        # One shared Slack ID proves the pair, unless either side brings something else.
        same_emails = _collect_emails(keep_tokens) == _collect_emails(drop_tokens)
        if same_emails and keep_slacks == drop_slacks:
            return None
        return "needs_review", {**drop, "reason": "alias collision", **shape_tag}
    if keep_slacks and drop_slacks:
        return "needs_review", {**drop, "reason": "conflicting Slack IDs", **shape_tag}
    return "skipped", {
        "keep_id": keep["id"],
        "keep_name": keep["name"],
        "drop_id": drop["id"],
        "drop_name": drop["name"],
        "reason": "alias collision",
    }


def dedup_entities(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
    snapshot_token: str | None = None,
) -> dict:
    """Merge the groups found by ``find_dedup_candidates``.

    A preview takes the same steps on an in-memory copy of the names and
    aliases, so it proposes what a real run does.
    """
    if not dry_run:
        _check_snapshot_token(conn, snapshot_token)
    dedup_result = find_dedup_candidates(conn)
    candidates = dedup_result["candidates"]
    records = _load_records(conn)

    result = {
        "groups": len(candidates),
        "entities_merged": 0,
        "merges": [],
        "skipped": [],
        "needs_review": dedup_result["needs_review"],
    }

    for group in candidates:
        keep_id = group["keep"]["id"]
        match_id = group.get("match_identifier", "")
        shape_tag = {"shape": group["shape"]} if group.get("shape") else {}
        drops = _pre_merge_slack_drops(
            conn, records, list(group["drop"]), result, match_id, dry_run=dry_run
        )

        pending = [d["id"] for d in drops]
        while pending:
            collisions: list[tuple[str, dict]] = []
            merged_before = result["entities_merged"]
            retry = []
            for drop_id in pending:
                keep, drop = records[keep_id], records[drop_id]
                # Earlier merges can bring in a DN, so look at the current records.
                if _holds_different_dns(keep, drop):
                    result["needs_review"].append(
                        {**drop, "reason": REASON_DIFFERENT_DNS, **shape_tag}
                    )
                    continue
                if _merge_aliases_collide(records, keep, drop):
                    outcome = _collision_outcome(keep, drop, shape_tag)
                    if outcome is not None:
                        collisions.append(outcome)
                        retry.append(drop_id)
                        continue
                merge_result = _dedup_merge(conn, records, keep_id, drop_id, dry_run=dry_run)
                merge_result["match_identifier"] = match_id
                merge_result["shape"] = group.get("shape")
                result["merges"].append(merge_result)
                result["entities_merged"] += 1

            # A collision can go away once the other holder in the group is merged.
            if result["entities_merged"] == merged_before:
                for key, entry in collisions:
                    result[key].append(entry)
                break
            pending = retry

    return result


def _is_known_by_dn_only(name: str, aliases: list[str]) -> bool:
    """True when *name* comes from a DN and the entity holds a full one.

    That is the full DN itself, a short name taken from a DN in *aliases*, or a
    cut-off DN next to a full one.
    """
    if dn_key(name) is not None or is_dn_label(name, aliases):
        return True
    return _is_cut_off_dn(name) and bool(dn_keys(aliases))


def _known_by(name: str, aliases: list[str]) -> str | None:
    """Which identifier of one person says that a record is a person, whatever its name looks like.

    "dn_only" if the name itself comes from a full DN they hold, otherwise "dn",
    "slack_id" or "email". None if there is no such identifier or the name is
    clearly not a person's (#767). An automated address identifies nobody.
    """
    if _is_known_by_dn_only(name, aliases):
        return "dn_only"
    if _BARE_EMAIL_RE.match(name):
        is_other = is_automated_address(name) or is_non_person(name)
    else:
        # A cut-off DN counts as a non-person name, but says nothing about who it is.
        is_other = is_non_person(name) and not _is_cut_off_dn(name)
    if is_other:
        return None
    tokens = [name, *aliases]
    if dn_keys(tokens):
        return "dn"
    if _collect_slack_ids(tokens):
        return "slack_id"
    if any(not (is_automated_address(e) or is_non_person(e)) for e in _proof_emails(tokens)):
        return "email"
    return None


def prune_non_person_entities(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
    snapshot_token: str | None = None,
) -> dict:
    """Delete entities that never sent anything and don't look like a person.

    A person is kept if their name only comes from a full DN they hold (#758), or
    if they hold a full DN, a Slack ID or a personal email address and their name
    isn't clearly a non-person's (#767). A record named by one of our own repairs is
    kept too. They are listed under ``kept`` when the name check alone would have
    pruned them, with ``known_by`` as the reason.
    """
    if not dry_run:
        _check_snapshot_token(conn, snapshot_token)
    rows = conn.execute(
        "SELECT id, name, type, aliases FROM entities WHERE is_owner = 0"
    ).fetchall()

    sender_ids = {
        r["sender_entity_id"]
        for r in conn.execute(
            "SELECT DISTINCT sender_entity_id FROM observations WHERE sender_entity_id IS NOT NULL"
        ).fetchall()
    }

    to_prune = []
    kept = []
    for r in rows:
        if r["id"] in sender_ids:
            continue
        is_person = r["type"] == "person"
        if not is_non_person(r["name"]) and (not is_person or is_plausible_person_name(r["name"])):
            continue
        ent = {"id": r["id"], "name": r["name"]}
        if _SINK_LABEL_RE.match(r["name"]):
            known_by = "sink"
        else:
            aliases = [a for a in json.loads(r["aliases"] or "[]") if a]
            known_by = _known_by(r["name"], aliases) if is_person else None
        if known_by:
            kept.append({**ent, "known_by": known_by})
        else:
            to_prune.append(ent)

    if dry_run and to_prune:
        eids = [ent["id"] for ent in to_prune]
        ph = ",".join("?" for _ in eids)
        claims_count = conn.execute(
            f"SELECT COUNT(*) AS c FROM claims WHERE subject_id IN ({ph})", eids
        ).fetchone()["c"]
        rels_count = conn.execute(
            f"SELECT COUNT(*) AS c FROM relationships "
            f"WHERE subject_id IN ({ph}) OR object_id IN ({ph})",
            eids + eids,
        ).fetchone()["c"]
        return {
            "pruned": len(to_prune),
            "entities": to_prune,
            "kept": kept,
            "claims_removed": claims_count,
            "relationships_removed": rels_count,
        }

    result = {
        "pruned": len(to_prune),
        "entities": to_prune,
        "kept": kept,
    }

    if not to_prune:
        return result

    for ent in to_prune:
        eid = ent["id"]
        conn.execute("DELETE FROM claims WHERE subject_id = ?", (eid,))
        conn.execute(
            "DELETE FROM relationships WHERE subject_id = ? OR object_id = ?",
            (eid, eid),
        )
        conn.execute(
            "UPDATE observations SET sender_entity_id = NULL WHERE sender_entity_id = ?",
            (eid,),
        )
        conn.execute("DELETE FROM predictions WHERE entity_id = ?", (eid,))
        conn.execute(
            "DELETE FROM style_exemplars WHERE sender_entity_id = ? OR recipient_entity_id = ?",
            (eid, eid),
        )
        conn.execute("DELETE FROM style_profiles WHERE entity_id = ?", (eid,))
        conn.execute(
            "UPDATE action_queue SET target_entity_id = NULL WHERE target_entity_id = ?",
            (eid,),
        )
        conn.execute("DELETE FROM entities WHERE id = ?", (eid,))

    conn.commit()
    return result


def prune_slack_link_entities(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
    snapshot_token: str | None = None,
) -> dict:
    if not dry_run:
        _check_snapshot_token(conn, snapshot_token)
    rows = conn.execute("SELECT id, name FROM entities WHERE type = 'reference'").fetchall()

    pipe_re = re.compile(r"\|")
    to_prune = [{"id": r["id"], "name": r["name"]} for r in rows if pipe_re.search(r["name"])]

    result = {
        "pruned": len(to_prune),
        "entities": to_prune,
    }

    if dry_run or not to_prune:
        return result

    for ent in to_prune:
        eid = ent["id"]
        conn.execute("DELETE FROM claims WHERE subject_id = ?", (eid,))
        conn.execute(
            "DELETE FROM relationships WHERE subject_id = ? OR object_id = ?",
            (eid, eid),
        )
        conn.execute("DELETE FROM predictions WHERE entity_id = ?", (eid,))
        conn.execute("DELETE FROM entities WHERE id = ?", (eid,))

    conn.commit()
    return result


def _store_file_path(conn: sqlite3.Connection) -> Path | None:
    for row in conn.execute("PRAGMA database_list").fetchall():
        if row["name"] == "main" and row["file"]:
            return Path(row["file"])
    return None


def rekey_credential_references(
    conn: sqlite3.Connection,
    *,
    confirm: bool = False,
) -> dict:
    """Re-key reference entities whose URL carries credential query parameters.

    Each affected entity is moved to the id of its sanitized URL, or merged into
    the entity already holding that id. Dry-run by default; with ``confirm`` the
    store is backed up before the first write. Results never include the
    original (credential-bearing) URL.
    """
    from patina.extraction import _make_id, sanitize_reference_url

    rows = conn.execute(
        "SELECT id, name, aliases FROM entities WHERE type = 'reference' ORDER BY id"
    ).fetchall()
    existing_ids = {r["id"] for r in conn.execute("SELECT id FROM entities").fetchall()}

    plan = []
    clean_aliases: dict[str, list[str]] = {}
    for r in rows:
        sanitized = sanitize_reference_url(r["name"])
        aliases = json.loads(r["aliases"] or "[]")
        alias_hit = any(sanitize_reference_url(a) != a for a in aliases)
        if sanitized == r["name"] and not alias_hit:
            continue
        # Credential URLs can also sit in aliases (e.g. from an earlier merge).
        clean_aliases[r["id"]] = [
            a for a in dict.fromkeys(sanitize_reference_url(a) for a in aliases) if a != sanitized
        ]
        if sanitized == r["name"]:
            new_id, action = r["id"], "aliases_sanitized"
        else:
            new_id = _make_id("reference", sanitized)
            action = "merged" if new_id in existing_ids else "renamed"
            existing_ids.add(new_id)
        plan.append(
            {
                "old_id": r["id"],
                "new_id": new_id,
                "name": sanitized,
                "action": action,
                "had_credentials": True,
            }
        )

    result = {
        "renamed": sum(1 for p in plan if p["action"] == "renamed"),
        "merged": sum(1 for p in plan if p["action"] == "merged"),
        "aliases_sanitized": sum(1 for p in plan if p["action"] == "aliases_sanitized"),
        "entities": plan,
        "backup": None,
    }

    if not confirm or not plan:
        return result

    db_path = _store_file_path(conn)
    if db_path is not None:
        result["backup"] = str(backup_store(db_path))

    ensure_entity_alias_provenance_table(conn)
    for p in plan:
        old_id, new_id = p["old_id"], p["new_id"]
        # Drop the credential URL from the name and aliases before merging so it
        # never becomes an alias. Provenance rows are rewritten too: they would
        # otherwise keep the secret.
        conn.execute(
            "UPDATE entities SET name = ?, aliases = ? WHERE id = ?",
            (p["name"], json.dumps(clean_aliases[old_id]), old_id),
        )
        for prov in conn.execute(
            "SELECT rowid, alias FROM entity_alias_provenance WHERE entity_id = ?", (old_id,)
        ).fetchall():
            clean = sanitize_reference_url(prov["alias"])
            if clean != prov["alias"]:
                conn.execute(
                    "UPDATE entity_alias_provenance SET alias = ? WHERE rowid = ?",
                    (clean, prov["rowid"]),
                )
        if p["action"] == "aliases_sanitized":
            continue
        if p["action"] == "merged":
            merge_entities(conn, new_id, old_id)
            # merge_entities keeps the dropped name as an alias; here it equals the
            # survivor's own name, so remove it again.
            keep = conn.execute("SELECT name, aliases FROM entities WHERE id = ?", (new_id,))
            keep = keep.fetchone()
            keep_aliases = json.loads(keep["aliases"] or "[]")
            if keep["name"] in keep_aliases:
                conn.execute(
                    "UPDATE entities SET aliases = ? WHERE id = ?",
                    (json.dumps([a for a in keep_aliases if a != keep["name"]]), new_id),
                )
                _record_alias_changes(conn, new_id, removed=[keep["name"]])
            continue
        conn.execute(
            "INSERT INTO entities (id, type, name, aliases, metadata, first_seen,"
            " last_seen, decay_rate, is_owner)"
            " SELECT ?, type, name, aliases, metadata, first_seen, last_seen,"
            " decay_rate, is_owner FROM entities WHERE id = ?",
            (new_id, old_id),
        )
        rewire_entity_references(conn, new_id, old_id)
        conn.execute(
            "UPDATE entity_alias_provenance SET entity_id = ? WHERE entity_id = ?",
            (new_id, old_id),
        )
        conn.execute("DELETE FROM entities WHERE id = ?", (old_id,))

    conn.commit()
    return result


def find_id_named_entities(conn: sqlite3.Connection) -> list[dict]:
    """Find person entities whose name is a raw Slack ID."""
    rows = conn.execute(
        "SELECT id, name, aliases FROM entities WHERE type = 'person' AND is_owner = 0"
    ).fetchall()
    results = []
    for r in rows:
        if _SLACK_ID_RE.match(r["name"]):
            results.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "aliases": json.loads(r["aliases"] or "[]"),
                }
            )
    return results


def retype_organization_entities(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
    snapshot_token: str | None = None,
) -> dict:
    """Retype people whose name ends like an organization's.

    A person whose last word is also a surname, and who can be identified, stays
    one and is listed under ``kept`` (#769). The DNs that their messages name
    count too: Outlook sends a DN next to the name, not as the sender.
    """
    if not dry_run:
        _check_snapshot_token(conn, snapshot_token)
    rows = conn.execute(
        "SELECT id, name, aliases FROM entities"
        " WHERE type = 'person' AND is_owner = 0 ORDER BY name, id"
    ).fetchall()

    to_retype = []
    kept = []
    for r in rows:
        if not is_organization(r["name"]):
            continue
        ent = {"id": r["id"], "name": r["name"]}
        aliases = [a for a in json.loads(r["aliases"] or "[]") if a]
        if is_person_with_organization_word(r["name"], [*aliases, *_message_dns(conn, r["id"])]):
            kept.append(ent)
        else:
            to_retype.append(ent)

    result = {
        "retyped": len(to_retype),
        "entities": to_retype,
        "kept": kept,
    }

    if dry_run or not to_retype:
        return result

    for ent in to_retype:
        conn.execute(
            "UPDATE entities SET type = 'organization' WHERE id = ?",
            (ent["id"],),
        )

    conn.commit()
    return result


def fix_junk_senders(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
) -> dict:
    """Merge or retype junk sender entities (legacy DNs and raw emails).

    See ``_plan_junk_sender_fixes`` for the rules. The whole plan is made
    before the first change, so a preview and a real run agree. Observations
    are never deleted.
    """
    plan = _plan_junk_sender_fixes(conn)
    if dry_run:
        return plan
    for m in plan["merged"]:
        merge_entities(conn, m["target_id"], m["junk_id"])
    for r in plan["retyped"]:
        conn.execute("UPDATE entities SET type = 'reference' WHERE id = ?", (r["id"],))
    conn.commit()
    return plan


def _plan_junk_sender_fixes(conn: sqlite3.Connection) -> dict:
    """Plan the cleanup of senders named by an Exchange DN or a bare email. Writes nothing.

    - One that holds exactly one full DN is a known person (#751). It is never
      retyped, and it is merged only into the person who holds the same full DN
      or, alone, the same email address. Weaker matches, such as the DN's short
      name, go to ``possibly_same``; a cut-off name goes to ``cut_off``, for
      ``repair_dn_names``.
    - A multi-identity sink, or a record with a sink's neutral name, goes to
      ``split_needed`` and is left alone. Nobody is merged into the latter.
    - Any other is merged into the one person its name or aliases resolve to.
      If there is none, an email address stays a person and goes to
      ``email_only``, unless it is clearly automated (#764). The rest is retyped
      as ``reference``.
    """
    entities = {
        r["id"]: r
        for r in conn.execute(
            "SELECT id, name, aliases, type, first_seen FROM entities WHERE is_owner = 0"
        )
    }
    tokens = {
        eid: [r["name"], *(a for a in json.loads(r["aliases"] or "[]") if a)]
        for eid, r in entities.items()
    }
    sender_ids = {
        r["sender_entity_id"]
        for r in conn.execute(
            "SELECT DISTINCT sender_entity_id FROM observations WHERE sender_entity_id IS NOT NULL"
        )
    }
    junk_ids = {
        eid
        for eid, r in entities.items()
        if r["type"] == "person" and eid in sender_ids and _is_junk_sender_name(r["name"])
    }
    plan: dict[str, list[dict]] = {
        "merged": [],
        "retyped": [],
        "split_needed": [],
        "possibly_same": [],
        "cut_off": [],
        "email_only": [],
    }
    if not junk_ids:
        return plan
    sink_labels = {eid for eid, r in entities.items() if _SINK_LABEL_RE.match(r["name"])}
    no_target = junk_ids | sink_labels

    alias_lookup: dict[str, set[str]] = {}
    norm_lookup: dict[str, str] = {}
    for eid, ent in entities.items():
        if eid in no_target:
            continue
        name, *aliases = tokens[eid]
        norm = _normalize_for_dedup(name)
        if norm and len(norm) > 2 and not is_dn_label(name, aliases):
            norm_lookup.setdefault(norm, eid)
        for alias in aliases:
            anorm = _normalize_for_dedup(alias)
            if anorm and len(anorm) > 2:
                norm_lookup.setdefault(anorm, eid)
                if ent["type"] == "person":
                    alias_lookup.setdefault(anorm, set()).add(eid)

    def loose_targets(eid: str) -> list[str]:
        """Entities that any token of *eid* points to, first match first."""
        found: list[str | None] = []
        for ident in tokens[eid]:
            if _LEGACY_DN_RE.match(ident):
                handle = _dn_trailing_handle(ident)
                hits = alias_lookup.get(_normalize_for_dedup(handle), set()) if handle else set()
                if len(hits) == 1:
                    found.append(next(iter(hits)))
                smtp = _dn_trailing_smtp(ident)
                if smtp:
                    found.append(resolve_entity_id(conn, smtp))
                continue
            if ident.startswith("slack:"):
                continue
            tid = resolve_entity_id(conn, ident)
            if not tid or tid == eid or tid in no_target:
                tid = norm_lookup.get(_normalize_for_dedup(ident))
            found.append(tid)
        return list(dict.fromkeys(t for t in found if t and t != eid and t not in no_target))

    def name_of(eid: str) -> dict:
        return {"id": eid, "name": entities[eid]["name"]}

    def is_retypable(eid: str) -> bool:
        """True when a sender with this name, and nobody to merge into, is not kept as a person."""
        name = entities[eid]["name"]
        if _BARE_EMAIL_RE.match(name):
            return is_automated_address(name) or is_non_person(name)
        return _is_junk_sender_name(name) and not dn_keys(tokens[eid])

    targets: dict[str, str] = {}
    known: dict[str, str] = {}  # person known by one full DN -> that DN's key
    for eid in sorted(junk_ids):
        name, *aliases = tokens[eid]
        dns = dn_keys(tokens[eid])
        is_sink = eid in sink_labels or _is_multi_identity(name, aliases)
        if len(dns) == 1 and not is_sink:
            known[eid] = next(iter(dns))
            continue
        loose = loose_targets(eid)
        if len(loose) > 1 or is_sink:
            plan["split_needed"].append({**name_of(eid), "target_count": len(loose)})
        elif is_retypable(eid):
            if loose:
                targets[eid] = loose[0]
            else:
                plan["retyped"].append(name_of(eid))
        elif loose and not is_retypable(loose[0]):
            targets[eid] = loose[0]
        else:
            # Also if the only match is junk itself: the next run would retype them both.
            plan["email_only"].append(name_of(eid))

    candidates = {eid: r for eid, r in entities.items() if eid not in sink_labels}
    proven, unclear = _match_known_people(candidates, tokens, junk_ids, known)
    targets.update(proven)

    holders = _holders_by_token((eid, t[0], t[1:]) for eid, t in tokens.items())
    for eid, key in known.items():
        if eid in proven:
            continue
        handle = _dn_trailing_handle(key)
        others = set(loose_targets(eid)) | unclear.get(eid, set()) | holders.get(key, set())
        if handle:
            others |= holders.get(_holder_key(handle), set())
        others.discard(eid)
        if others:
            plan["possibly_same"].append(
                {
                    **name_of(eid),
                    "others": [
                        {"id": other, "shares_full_dn": key in dn_keys(tokens[other])}
                        for other in sorted(others)
                    ],
                }
            )
        if _is_cut_off_dn(entities[eid]["name"]):
            plan["cut_off"].append(name_of(eid))

    plan["merged"] = [
        {
            "junk_id": eid,
            "junk_name": entities[eid]["name"],
            "target_id": target_id,
            "target_name": entities[target_id]["name"],
        }
        for eid, target_id in sorted(targets.items())
    ]
    return plan


def _match_known_people(
    entities: dict[str, sqlite3.Row],
    tokens: dict[str, list[str]],
    junk_ids: set[str],
    known: dict[str, str],
) -> tuple[dict[str, str], dict[str, set[str]]]:
    """Find who each person in *known* (entity ID -> full DN key) provably is (#751).

    Only the same full DN or the same email address counts as proof, and a merge
    that would put two Slack IDs or two full DNs on one person is refused.
    Returns the target of each proven match, and the refused or ambiguous ones.
    """

    def is_one_person(eids: Iterable[str]) -> bool:
        return not _is_multi_identity("", [t for eid in eids for t in tokens[eid]])

    people = {eid for eid, r in entities.items() if r["type"] == "person" and is_one_person([eid])}
    by_dn: dict[str, set[str]] = {}
    by_email: dict[str, set[str]] = {}
    for eid, r in entities.items():
        if eid in people:
            for key in dn_keys(tokens[eid]):
                by_dn.setdefault(key, set()).add(eid)
        if r["type"] == "person" and eid not in junk_ids:
            for email in _proof_emails(tokens[eid]):
                by_email.setdefault(email, set()).add(eid)

    targets: dict[str, str] = {}
    unclear: dict[str, set[str]] = {}

    # Same full DN: the records of one person are joined first and then stay together.
    joined: dict[str, set[str]] = {}
    for key in sorted(set(known.values())):
        same = by_dn[key]
        members = {eid for eid in same if eid in known}
        keep = _pick_dn_holder([entities[eid] for eid in sorted(same - junk_ids or same)])
        if not is_one_person(members | {keep}):
            for eid in members:
                unclear[eid] = same - {eid}
            continue
        targets.update({eid: keep for eid in members if eid != keep})
        if keep in members:
            joined[keep] = members

    # Same email address, held by exactly one other person.
    joining: dict[str, set[str]] = {}
    for keep, members in joined.items():
        emails = {email for eid in members for email in _proof_emails(tokens[eid])}
        found = [by_email[email] for email in sorted(emails) if email in by_email]
        everyone = set().union(*found)
        if len(everyone) == 1:
            joining.setdefault(next(iter(everyone)), set()).add(keep)
        elif everyone:
            unclear[keep] = everyone
    for target_id, keeps in joining.items():
        members = {eid for keep in keeps for eid in joined[keep]}
        if target_id in people and is_one_person(members | {target_id}):
            targets.update(dict.fromkeys(members, target_id))
        else:
            for keep in keeps:
                unclear[keep] = {target_id}
    return targets, unclear


def _proof_emails(tokens: Iterable[str]) -> set[str]:
    """Whole email addresses among *tokens*, or at the end of a full DN, without case."""
    found: set[str] = set()
    for token in tokens:
        clean = normalize_alias(token).strip()
        email = _dn_trailing_smtp(clean) if dn_key(clean) else clean
        if email and _BARE_EMAIL_RE.match(email):
            found.add(email.casefold())
    return found


_ALL_PROOFS = ("slack_id", "dn", "email")


def _match_dns(
    conn: sqlite3.Connection,
    entities: dict[str, sqlite3.Row],
    tokens: dict[str, list[str]],
    dns: dict[str, str],
) -> tuple[dict[str, tuple[str, str]], dict[str, set[str]]]:
    """Find the proven owner of each DN in *dns* (key -> spelling) among *entities* (#755).

    Each DN is matched by ``_match_known_people``, as if it were a person known
    only by that DN. A match by email is also refused if the person's own messages
    name another DN. Returns the owner and the kind of proof for each DN that has
    one, and the refused or ambiguous matches.
    """
    people = {f"dn:{key}": key for key in dns}
    rows = {
        pid: {"id": pid, "name": dns[key], "aliases": "[]", "type": "person", "first_seen": ""}
        for pid, key in people.items()
    }
    targets, unclear = _match_known_people(
        {**entities, **rows},
        {**tokens, **{pid: [dns[key]] for pid, key in people.items()}},
        set(people),
        people,
    )
    owners = {
        people[pid]: (target, "dn" if people[pid] in dn_keys(tokens[target]) else "email")
        for pid, target in targets.items()
    }
    refused = {people[pid]: others - set(people) for pid, others in unclear.items()}
    for key, (owner, proof) in list(owners.items()):
        if proof == "email" and _message_dns(conn, owner) - {key}:
            del owners[key]
            refused[key] = {owner}
    return owners, refused


def _message_dns(conn: sqlite3.Connection, entity_id: str) -> set[str]:
    """Keys of the full DNs that the messages of an entity were sent from."""
    rows = conn.execute(
        "SELECT source, channel_id, text, metadata FROM observations WHERE sender_entity_id = ?",
        (entity_id,),
    )
    return dn_keys(value for obs in rows for value in _sender_keys(obs).values())


def _sender_keys(obs: sqlite3.Row) -> dict[str, str]:
    """What an observation itself says about its sender, by metadata key."""
    meta = json.loads(obs["metadata"] or "{}") or {}
    fields = ["sender_dn"]
    if obs["source"].startswith("slack"):
        fields.append("sender_slack_id")
    is_calendar = (obs["channel_id"] or "").startswith("calendar:")
    if is_calendar:
        fields.append("organizer_dn")
    keys = {f: str(meta[f]).strip() for f in fields if meta.get(f)}
    if is_calendar and "organizer_dn" not in keys:
        m = _ORGANIZER_RE.search(obs["text"] or "")
        if m and m.group(1).strip():
            keys["organizer_dn"] = m.group(1).strip()
    return {f: value for f, value in keys.items() if value}


def _keys_lent_by_channel(
    observations: list[sqlite3.Row], sender_keys: dict[str, dict[str, str]]
) -> dict[tuple[str, str], str]:
    """The one Slack ID or DN that all key-bearing messages of a channel share.

    Lending it to a message without a key is a guess: someone else may have
    written that message.
    """
    seen: dict[tuple[str, str], dict[str, str]] = {}
    for obs in observations:
        for field in ("sender_slack_id", "sender_dn"):
            value = sender_keys[obs["id"]].get(field)
            if value and obs["channel_id"]:
                spellings = seen.setdefault((obs["channel_id"], field), {})
                spellings.setdefault(value.casefold(), value)
    return {where: next(iter(v.values())) for where, v in seen.items() if len(v) == 1}


def _plan_split(conn: sqlite3.Connection, entity_id: str, *, include_guessed: bool) -> dict:
    """Plan the split of a record that mixes several people. Writes nothing.

    Returns the ``report`` shown to the user and the writes it stands for:
    ``moves``, ``gains`` (DNs per owner), and the record's new name and aliases.
    """
    record = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if not record:
        raise ValueError(f"Entity '{entity_id}' not found")
    aliases = [a for a in json.loads(record["aliases"] or "[]") if a]

    entities: dict[str, sqlite3.Row] = {}
    tokens: dict[str, list[str]] = {}
    owner_dns: set[str] = set()
    for r in conn.execute("SELECT * FROM entities WHERE id != ?", (entity_id,)):
        held = [r["name"], *(a for a in json.loads(r["aliases"] or "[]") if a)]
        if not r["is_owner"]:
            entities[r["id"]], tokens[r["id"]] = r, held
        elif not _is_multi_identity(held[0], held[1:]):
            owner_dns |= dn_keys(held)

    observations = conn.execute(
        "SELECT id, source, channel_id, text, metadata"
        " FROM observations WHERE sender_entity_id = ? ORDER BY timestamp, id",
        (entity_id,),
    ).fetchall()
    sender_keys = {obs["id"]: _sender_keys(obs) for obs in observations}

    # Every full DN the record holds, then those only its messages name.
    dns: dict[str, str] = {}
    message_values = [v for keys in sender_keys.values() for v in keys.values()]
    for token in [*aliases, record["name"], *message_values]:
        key = dn_key(token)
        if key and key not in owner_dns:
            dns.setdefault(key, normalize_alias(token).strip())
    dn_owners, unclear = _match_dns(conn, entities, tokens, dns)

    slack_holders: dict[str, set[str]] = {}
    email_holders: dict[str, set[str]] = {}
    name_holders: dict[str, set[str]] = {}
    single = {eid for eid, held in tokens.items() if not _is_multi_identity(held[0], held[1:])}
    people = {eid for eid, r in entities.items() if r["type"] == "person"}
    for eid in people:
        for slack_id in _collect_slack_ids(tokens[eid]):
            slack_holders.setdefault(slack_id, set()).add(eid)
        for email in _proof_emails(tokens[eid]):
            email_holders.setdefault(email, set()).add(eid)
        name, *held = tokens[eid]
        # A short name taken from a DN is a label, and an email has its own lookup.
        for token in held if is_dn_label(name, held) else tokens[eid]:
            if not _proof_emails([token]):
                name_holders.setdefault(_graph_normalize(normalize_alias(token)), set()).add(eid)

    def holders_of(token: str) -> set[str]:
        """People who hold *token*, an email address or a name, as a whole."""
        clean = normalize_alias(token).strip()
        if _BARE_EMAIL_RE.match(clean):
            return email_holders.get(clean.casefold(), set())
        return name_holders.get(_graph_normalize(clean), set())

    def sole_person(holders: set[str]) -> str | None:
        return next(iter(holders)) if len(holders) == 1 and holders <= single else None

    def proven_owner(field: str, value: str) -> tuple[str, str] | None:
        if field == "sender_slack_id":
            slack_id = normalize_alias(value).strip().upper()
            owner, proof = sole_person(slack_holders.get(slack_id, set())), "slack_id"
        elif (key := dn_key(value)) is not None:
            return dn_owners.get(key)
        elif field == "organizer_dn" and _BARE_EMAIL_RE.match(value):
            owner, proof = sole_person(holders_of(value)), "email"
        else:
            return None
        return (owner, proof) if owner else None

    moves: list[dict] = []
    by_proof = dict.fromkeys(_ALL_PROOFS, 0)
    guessable = 0
    left: list[sqlite3.Row] = []
    lent = _keys_lent_by_channel(observations, sender_keys)
    for obs in observations:
        keys = sender_keys[obs["id"]]
        found = [
            match
            for field in ("sender_slack_id", "sender_dn", "organizer_dn")
            if field in keys and (match := proven_owner(field, keys[field]))
        ]
        # Proof that points at two people proves nothing.
        if found and len({owner for owner, _ in found}) == 1:
            owner, proof = found[0]
            by_proof[proof] += 1
            moves.append({"id": obs["id"], "target_id": owner, "metadata": keys})
            continue
        if not keys:
            for field in ("sender_slack_id", "sender_dn"):
                if field == "sender_slack_id" and not obs["source"].startswith("slack"):
                    continue
                value = lent.get((obs["channel_id"], field))
                match = proven_owner(field, value) if value else None
                if match:
                    guessable += 1
                    if include_guessed:
                        moves.append(
                            {"id": obs["id"], "target_id": match[0], "metadata": {field: value}}
                        )
                    break
            else:
                match = None
            if match and include_guessed:
                continue
        left.append(obs)

    moved_by_dn = Counter(dn_key(m["metadata"].get("sender_dn", "")) for m in moves)
    alias_dns = dn_keys(aliases)
    routes = []
    for key, dn in dns.items():
        if key not in alias_dns and key not in dn_owners:
            continue
        owner, proof = dn_owners.get(key, (None, None))
        routes.append(
            {
                "dn": dn,
                "handle": _dn_trailing_handle(dn),
                "target_id": owner,
                "target_name": entities[owner]["name"] if owner else None,
                "proof": proof,
                "observations": moved_by_dn[key],
            }
        )

    # Weaker matches: a DN's short name, a refused match, an organizer's name.
    candidates: dict[str, set[str]] = {}
    for key, dn in dns.items():
        if key not in dn_owners:
            handle = _dn_trailing_handle(dn)
            by_handle = holders_of(handle) if handle else set()
            candidates[dn] = by_handle | unclear.get(key, set())
    for obs in left:
        organizer = sender_keys[obs["id"]].get("organizer_dn")
        if organizer and dn_key(organizer) is None:
            candidates[organizer] = holders_of(organizer)
    possibly_same = [
        {
            "name": name,
            "others": [{"id": eid, "name": entities[eid]["name"]} for eid in sorted(others)],
        }
        for name, others in candidates.items()
        if others
    ]

    gains = {
        owner: dns[key]
        for key, (owner, _) in dn_owners.items()
        if key not in dn_keys(tokens[owner])
    }

    def without(leaving: set[str]) -> tuple[str, list[str]]:
        """The record's name and aliases once the *leaving* DNs are gone."""
        name = record["name"]
        remaining = [a for a in aliases if dn_key(a) not in leaving]
        was_label = is_dn_label(name, aliases)
        if dn_key(name) in leaving or (was_label and not is_dn_label(name, remaining)):
            # The name came from a DN that leaves, so it must not name this record.
            cut_off = (normalize_alias(a).strip() for a in remaining if _is_cut_off_dn(a))
            name = next(cut_off, f"/O=SINK/{entity_id[:8]}")
        return name, remaining

    def unidentified(name: str, remaining: list[str]) -> int:
        """Messages left behind that no Slack ID or DN of the record accounts for."""
        slack_ids, held_dns = _collect_slack_ids([name, *remaining]), dn_keys([name, *remaining])
        return sum(
            not (
                {dn_key(v) for v in sender_keys[obs["id"]].values()} & held_dns
                or sender_keys[obs["id"]].get("sender_slack_id", "").upper() in slack_ids
            )
            for obs in left
        )

    name, remaining = without(set(dn_owners))
    markers: list[str] = []
    if (
        left
        and _is_multi_identity(record["name"], aliases)
        and not _is_multi_identity(name, remaining)
    ):
        ids_left = len(_collect_slack_ids([name, *remaining])) + len(dn_keys([name, *remaining]))
        if ids_left > 1 or (ids_left == 1 and unidentified(name, remaining)):
            # That person's next mail would claim every message left here. So one or two
            # DNs that have an owner stay too, and the record still counts as several
            # people. Their owners win them at ingest (_pick_dn_holder).
            for key in dict.fromkeys(k for k in map(dn_key, aliases) if k in dn_owners):
                markers.append(key)
                name, remaining = without(set(dn_owners) - set(markers))
                if _is_multi_identity(name, remaining):
                    break

    changed = bool(moves or gains or name != record["name"] or remaining != aliases)
    if changed and not _is_multi_identity(name, remaining):
        # The guards for mixed records no longer apply here, so a handle, email or
        # name that one other person holds must not make the record compete for it.
        remaining = [
            a
            for a in remaining
            if _is_cut_off_dn(a)
            or identifier_type(normalize_alias(a).strip()) in ("slack_id", "dn")
            or not sole_person(holders_of(a))
        ]

    unroutable = Counter(obs["source"] for obs in left)

    report = {
        "entity_id": entity_id,
        "entity_name": record["name"],
        "routes": routes,
        "routable_observations": len(moves),
        "by_proof": by_proof,
        "guessed_observations": guessable,
        "unroutable_by_source": dict(unroutable),
        "possibly_same": possibly_same,
        "kept_as_markers": [dns[key] for key in markers],
        "unidentified_observations": unidentified(name, remaining),
        "changed": changed,
    }
    return {
        "report": report,
        "moves": moves,
        "gains": gains,
        "aliases": aliases,
        "new_aliases": remaining,
        "new_name": name,
    }


def is_mixed_record(conn: sqlite3.Connection, entity_id: str) -> bool:
    """True for a record of several people, or one left with only a cut-off DN as its name."""
    row = conn.execute("SELECT name, aliases FROM entities WHERE id = ?", (entity_id,)).fetchone()
    return _is_multi_identity(row["name"], json.loads(row["aliases"] or "[]")) or _is_cut_off_dn(
        row["name"]
    )


def split_dn_sink(
    conn: sqlite3.Connection,
    entity_id: str,
    *,
    dry_run: bool = True,
    include_guessed: bool = False,
) -> dict:
    """Give the messages of a record that mixes several people to the people they belong to.

    A message moves only on proof (#755): its Slack ID, its sender's full DN, or a
    calendar organizer's whole email address, when exactly one person owns it. A
    DN belongs to the person who holds the same DN, or to the only person with the
    email address at its end; a match that would put two DNs or two Slack IDs on
    one person is refused. Such a DN moves to its owner. Everything else stays,
    and weaker matches are listed in ``possibly_same``.

    ``guessed_observations`` counts messages that say nothing about their sender,
    but share a channel in which all others come from one proven person. They move
    only with *include_guessed*.

    A message takes along its metadata, decisions and queued actions. Claims,
    relationships and style data stay: the receiving person's messages are marked
    unprocessed, so the next extraction derives theirs again.

    A dry run only returns the plan. A real run makes the plan, the backup and
    all changes in one transaction, and makes no backup if nothing changes.
    """
    if dry_run:
        return _plan_split(conn, entity_id, include_guessed=include_guessed)["report"]

    backup_path = None
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        plan = _plan_split(conn, entity_id, include_guessed=include_guessed)
        report = plan["report"]
        if report["changed"]:
            db_path = _store_file_path(conn)
            if db_path is not None:
                backup_path = str(backup_store(db_path))
            _apply_split(conn, entity_id, plan)
    return {
        **report,
        "backup": backup_path,
        "observations_routed": len(plan["moves"]),
        "rederived_entities": sorted({m["target_id"] for m in plan["moves"]}),
    }


def _apply_split(conn: sqlite3.Connection, entity_id: str, plan: dict) -> None:
    """Write a split plan. Does not commit; the caller owns the transaction."""
    for owner, dn in plan["gains"].items():
        row = conn.execute("SELECT name, aliases FROM entities WHERE id = ?", (owner,)).fetchone()
        held = json.loads(row["aliases"] or "[]")
        gained = [a for a in pin_genuine_name(row["name"], held, [dn]) if a not in held]
        conn.execute(
            "UPDATE entities SET aliases = ? WHERE id = ?", (json.dumps(held + gained), owner)
        )
        _record_alias_changes(conn, owner, added=gained)

    conn.execute(
        "UPDATE entities SET name = ?, aliases = ? WHERE id = ?",
        (plan["new_name"], json.dumps(plan["new_aliases"]), entity_id),
    )
    _record_alias_changes(
        conn, entity_id, removed=[a for a in plan["aliases"] if a not in plan["new_aliases"]]
    )

    for move in plan["moves"]:
        row = conn.execute(
            "SELECT metadata FROM observations WHERE id = ?", (move["id"],)
        ).fetchone()
        # Keep what the text or the channel said about the sender, next to the stored keys.
        meta = json.loads(row["metadata"] or "{}") or {}
        added = {k: v for k, v in move["metadata"].items() if not meta.get(k)}
        conn.execute(
            "UPDATE observations SET sender_entity_id = ?, metadata = ? WHERE id = ?",
            (
                move["target_id"],
                json.dumps({**meta, **added}) if added else row["metadata"],
                move["id"],
            ),
        )
        conn.execute(
            "UPDATE action_queue SET target_entity_id = ?"
            " WHERE target_observation_id = ? AND target_entity_id = ?",
            (move["target_id"], move["id"], entity_id),
        )

    for target_id in {m["target_id"] for m in plan["moves"]}:
        conn.execute(
            "UPDATE observations SET processed = 0 WHERE sender_entity_id = ?", (target_id,)
        )


def reprocess_observations(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    source: str | None = None,
    dry_run: bool = False,
) -> dict:
    conditions = ["processed = 1"]
    params: list[str] = []

    if since:
        from datetime import datetime as dt

        ts = dt.fromisoformat(since).timestamp()
        conditions.append("timestamp >= ?")
        params.append(str(ts))

    if source:
        conditions.append("source = ?")
        params.append(source)

    where = " AND ".join(conditions)

    count = conn.execute(
        f"SELECT COUNT(*) AS c FROM observations WHERE {where}",
        params,
    ).fetchone()["c"]

    result = {"reset_count": count}

    if dry_run or count == 0:
        return result

    conn.execute(
        f"UPDATE observations SET processed = 0 WHERE {where}",
        params,
    )
    conn.commit()
    return result


# Keys a promote --filter expression may use, and the observation column each matches.
PROMOTE_FILTER_KEYS = {"adapter": "source"}


def _parse_promote_filter(expr: str) -> tuple[str, list[str]]:
    """Parse ``key=value[,key=value...]`` into an AND-ed WHERE clause and its params."""
    conditions: list[str] = []
    params: list[str] = []
    for part in expr.split(","):
        key, sep, value = part.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not value or key not in PROMOTE_FILTER_KEYS:
            keys = ", ".join(sorted(PROMOTE_FILTER_KEYS))
            raise ValueError(
                f"Invalid filter {part.strip()!r}: expected key=value with key in {keys}"
            )
        conditions.append(f"{PROMOTE_FILTER_KEYS[key]} = ?")
        params.append(value)
    return " AND ".join(conditions), params


def promote_observations(
    conn: sqlite3.Connection,
    *,
    obs_id: str | None = None,
    filter_expr: str | None = None,
    confirm: bool = False,
) -> dict:
    """Select RETAIN_ONLY observations by id or filter and, with ``confirm``, promote them.

    Promoted rows become RETAIN_AND_EXTRACT, so the next extraction run reads them (#671).
    Without ``confirm`` nothing is written. Selected rows with any other outcome are
    reported in ``skipped``; an ``obs_id`` with no row is reported in ``not_found``.
    Exactly one of ``obs_id`` and ``filter_expr`` must be given.
    """
    if (obs_id is None) == (filter_expr is None):
        raise ValueError("Give exactly one of an observation id or a filter.")

    if obs_id is not None:
        where, params = "id = ?", [obs_id]
    else:
        where, params = _parse_promote_filter(filter_expr)

    rows = conn.execute(
        f"SELECT id, source, outcome FROM observations WHERE {where} ORDER BY timestamp, id",
        params,
    ).fetchall()

    by_outcome: dict[str, list[dict]] = {}
    for row in rows:
        by_outcome.setdefault(row["outcome"], []).append(
            {"id": row["id"], "adapter": row["source"], "outcome": row["outcome"]}
        )
    candidates = by_outcome.pop(IngestionOutcome.RETAIN_ONLY, [])
    skipped = [r for group in by_outcome.values() for r in group]

    promoted = promote_retain_only(conn, [r["id"] for r in candidates]) if confirm else 0
    return {
        "candidates": candidates,
        "promoted": promoted,
        "skipped": skipped,
        "not_found": [obs_id] if obs_id is not None and not rows else [],
    }


def ingestion_outcome_counts(conn: sqlite3.Connection) -> dict:
    """Observation rows per ingestion outcome, plus ``drop_log`` entries as DROP (#671).

    ``by_adapter`` keys observation rows by source and drop entries by adapter.
    Every outcome appears in ``total``, zero when there are none.
    """
    total = {o.value: 0 for o in IngestionOutcome}
    by_adapter: dict[str, dict[str, int]] = {}

    def _add(adapter: str, outcome: str, n: int) -> None:
        total[outcome] += n
        counts = by_adapter.setdefault(adapter, {})
        counts[outcome] = counts.get(outcome, 0) + n

    for row in conn.execute(
        "SELECT source, outcome, COUNT(*) AS c FROM observations GROUP BY source, outcome"
    ):
        _add(row["source"], row["outcome"], row["c"])

    has_drop_log = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'drop_log'"
    ).fetchone()
    if has_drop_log:
        for row in conn.execute("SELECT adapter, COUNT(*) AS c FROM drop_log GROUP BY adapter"):
            _add(row["adapter"], IngestionOutcome.DROP, row["c"])

    return {"total": total, "by_adapter": dict(sorted(by_adapter.items()))}


def clean_bogus_slack_aliases(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
) -> dict:
    """Remove ``slack:`` aliases whose value is not a valid Slack ID."""
    rows = conn.execute("SELECT id, name, aliases FROM entities").fetchall()

    cleaned: list[dict] = []
    for r in rows:
        aliases = json.loads(r["aliases"] or "[]")
        kept: list[str] = []
        removed: list[str] = []
        for a in aliases:
            if a.startswith("slack:"):
                suffix = a[len("slack:") :]
                if _SLACK_ID_RE.match(suffix.upper()):
                    kept.append(a)
                else:
                    removed.append(a)
            else:
                kept.append(a)
        if removed:
            cleaned.append({"id": r["id"], "name": r["name"], "removed": removed, "kept": kept})

    if not dry_run and cleaned:
        for c in cleaned:
            conn.execute(
                "UPDATE entities SET aliases = ? WHERE id = ?",
                (json.dumps(c["kept"]), c["id"]),
            )
        conn.commit()

    return {"cleaned": len(cleaned), "entities": cleaned}


def repair_multi_identity_names(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = True,
) -> dict:
    """Repair multi-identity entities retaining a member handle or name.

    Resets the entity name to its original truncated-DN alias if present,
    or otherwise to a neutral non-identity label (e.g. ``/O=SINK/<id>``),
    and strips the stolen name from its aliases.

    A single person carrying one stale Slack ID that another entity holds
    is not a sink (#522): it is left alone and listed under ``skipped``
    with reason ``stale_foreign_id`` for the foreign-ID strip path.
    """
    all_rows = conn.execute("SELECT id, name, aliases, is_owner FROM entities").fetchall()

    slack_holders: dict[str, set[str]] = {}
    token_holders: dict[str, set[str]] = {}
    for r in all_rows:
        tokens = [r["name"], *json.loads(r["aliases"] or "[]")]
        if not r["is_owner"]:
            for sid in _collect_slack_ids(tokens):
                slack_holders.setdefault(sid, set()).add(r["id"])
        for t in tokens:
            key = _graph_normalize(normalize_alias(t))
            if key:
                token_holders.setdefault(key, set()).add(r["id"])

    repaired: list[dict] = []
    skipped: list[dict] = []
    for r in all_rows:
        if r["is_owner"]:
            continue
        aliases = json.loads(r["aliases"] or "[]")
        if not _is_multi_identity(r["name"], aliases):
            continue

        if _is_truncated_dn(r["name"]):
            continue

        # A person with a stale foreign ID: once the Slack IDs another entity
        # holds are dropped, one own ID is left and nobody else holds the name.
        foreign_ids = {
            sid
            for sid in _collect_slack_ids([r["name"], *aliases])
            if slack_holders[sid] - {r["id"]}
        }
        if foreign_ids:
            own_aliases = [a for a in aliases if not _collect_slack_ids([a]) & foreign_ids]
            own_ids = _collect_slack_ids([r["name"], *own_aliases])
            name_key = _graph_normalize(normalize_alias(r["name"]))
            name_held_elsewhere = bool(token_holders.get(name_key, set()) - {r["id"]})
            if (
                len(own_ids) == 1
                and not name_held_elsewhere
                and not _is_multi_identity(r["name"], own_aliases)
            ):
                skipped.append(
                    {
                        "id": r["id"],
                        "name": r["name"],
                        "reason": "stale_foreign_id",
                        "foreign_ids": sorted(foreign_ids),
                    }
                )
                continue

        truncated_dn = next((a for a in aliases if _is_truncated_dn(a)), None)
        new_name = truncated_dn if truncated_dn else f"/O=SINK/{r['id'][:8]}"

        old_name = r["name"]
        old_norm = old_name.strip().lower()
        new_aliases = [
            a
            for a in aliases
            if a.strip().lower() != old_norm
            and (a.split(":", 1)[1].strip().lower() != old_norm if ":" in a else True)
        ]

        repaired.append(
            {
                "id": r["id"],
                "old_name": old_name,
                "new_name": new_name,
                "aliases": new_aliases,
                "stripped_aliases": [a for a in aliases if a not in new_aliases],
            }
        )

    if not dry_run and repaired:
        for item in repaired:
            conn.execute(
                "UPDATE entities SET name = ?, aliases = ? WHERE id = ?",
                (item["new_name"], json.dumps(item["aliases"]), item["id"]),
            )
            _record_alias_changes(conn, item["id"], removed=item["stripped_aliases"])
        conn.commit()

    # Also strip any member handles on sinks that belong to single-identity entities
    sink_handles = repair_sink_handle_aliases(conn, dry_run=dry_run)

    return {
        "repaired": len(repaired),
        "entities": repaired,
        "skipped": skipped,
        "sink_handles": sink_handles,
    }


def _is_handle_alias(alias: str) -> bool:
    """True for a bare or ``@``-prefixed handle (not a name, email, Slack ID or DN)."""
    value = normalize_alias(alias).strip().lstrip("@")
    if not value or " " in value or "@" in value:
        return False
    if _SLACK_ID_RE.match(value.upper()):
        return False
    return _name_type_rank(value) == 1


def repair_sink_handle_aliases(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = True,
) -> dict:
    """Strip member handle aliases left on multi-identity sinks (#502).

    A handle alias on a multi-identity entity is removed when exactly one
    single-identity entity also holds it (compared with ``normalize_name``).
    Only aliases are touched: names, Slack IDs and DNs stay, and
    single-identity entities are never modified.
    """
    rows = conn.execute("SELECT id, name, aliases FROM entities WHERE is_owner = 0").fetchall()

    sinks: list[tuple[sqlite3.Row, list[str]]] = []
    single_holders: dict[str, set[str]] = {}
    for r in rows:
        aliases = json.loads(r["aliases"] or "[]")
        if _is_multi_identity(r["name"], aliases):
            sinks.append((r, aliases))
            continue
        tokens = aliases if is_dn_label(r["name"], aliases) else [r["name"], *aliases]
        for a in tokens:
            key = _graph_normalize(normalize_alias(a))
            if key:
                single_holders.setdefault(key, set()).add(r["id"])

    stripped: list[dict] = []
    for r, aliases in sinks:
        kept: list[str] = []
        removed: list[str] = []
        for a in aliases:
            key = _graph_normalize(normalize_alias(a))
            if _is_handle_alias(a) and len(single_holders.get(key, ())) == 1:
                removed.append(a)
            else:
                kept.append(a)
        if removed:
            stripped.append({"id": r["id"], "name": r["name"], "removed": removed, "kept": kept})

    if not dry_run and stripped:
        for item in stripped:
            conn.execute(
                "UPDATE entities SET aliases = ? WHERE id = ?",
                (json.dumps(item["kept"]), item["id"]),
            )
            _record_alias_changes(conn, item["id"], removed=item["removed"])
        conn.commit()

    return {
        "stripped": sum(len(item["removed"]) for item in stripped),
        "entities": stripped,
    }


def _is_cut_off_dn(token: str) -> bool:
    """True for a DN cut off before its ``CN=`` part, with or without a platform prefix."""
    return _is_truncated_dn(normalize_alias(token))


def _known_full_name(aliases: list[str]) -> str | None:
    """A person's full name among *aliases*, written as ingest would name the sender.

    ``Brook, Dana (Example)`` gives ``Dana Brook``. A name stored in its final
    form wins over one that had to be rewritten.
    """
    names: list[tuple[bool, str]] = []
    for alias in aliases:
        name = normalize_alias(alias).split("(", 1)[0].strip()
        if not _is_full_name(name):
            continue
        if "," in name:
            last, first = (p.strip() for p in name.split(",", 1))
            name = f"{first} {last}".strip()
        # Initials and all-caps or all-lowercase directory names are still names.
        probe = name.replace(".", "")
        if probe.isupper() or probe.islower():
            probe = probe.title()
        if _is_full_name(name) and is_plausible_person_name(probe):
            names.append((name != alias, name))
    return min(names, key=lambda n: n[0])[1] if names else None


def _holders_by_token(rows: Iterable[tuple[str, str, list[str]]]) -> dict[str, set[str]]:
    """Entity IDs by each name and alias they hold, without case, platform prefix or ``@``."""
    holders: dict[str, set[str]] = {}
    for entity_id, name, aliases in rows:
        for token in (name, *aliases):
            holders.setdefault(_holder_key(token), set()).add(entity_id)
    return holders


def _holder_key(token: str) -> str:
    return normalize_alias(token).strip().lstrip("@").casefold()


def plan_dn_name_repairs(conn: sqlite3.Connection) -> dict:
    """Plan the repair of names and aliases that came from an Exchange DN. Writes nothing.

    Two kinds of entity are looked at: those holding a cut-off DN (stored before
    #731), and those named by an ID fragment of their DN (#747). Cut-off aliases
    are removed, and a cut-off or fragment name is replaced by the first
    available of a known full name, the readable short name of the full DN, or
    the full DN.

    ``also_held_by`` lists the other entities that hold a new short name as a
    name or alias. It is a hint for a person; nothing is merged.

    ``review`` lists the entities that are left alone: a multi-identity sink,
    whose cut-off name is its neutral label, and one with no usable new name.
    """
    repairs: list[dict] = []
    review: list[dict] = []
    entities = [
        (r["id"], r["name"], [a for a in json.loads(r["aliases"] or "[]") if a])
        for r in conn.execute("SELECT id, name, aliases FROM entities ORDER BY id")
    ]
    holders = _holders_by_token(entities)
    for entity_id, name, aliases in entities:
        cut_off = [a for a in aliases if _is_cut_off_dn(a)]
        replace_name = _is_cut_off_dn(name) or (
            is_id_fragment(name.strip()) and is_dn_label(name, aliases)
        )
        if not cut_off and not replace_name:
            continue

        # One spelling per DN: letter case does not make another person.
        dns: dict[str, str] = {}
        for token in sorted([name, *aliases]):
            key = dn_key(token)
            if key:
                dns.setdefault(key, normalize_alias(token).strip())

        new_name = name
        also_held_by: list[dict] = []
        reason = None
        if len(dns) > 1:
            reason = "different full DNs"
        elif _is_multi_identity(name, aliases):
            reason = "several Slack IDs"
        elif replace_name:
            new_name = _known_full_name(aliases)
            if new_name is None and dns:
                new_name = dn_display_label(next(iter(dns.values())))
                if dn_key(new_name) is None:
                    same_dn = holders.get(next(iter(dns)), set())
                    also_held_by = [
                        {"id": other, "shares_full_dn": other in same_dn}
                        for other in sorted(holders.get(_holder_key(new_name), set()) - {entity_id})
                    ]
            if new_name is None:
                reason = "no full DN or known full name"

        if reason:
            review.append(
                {
                    "id": entity_id,
                    "name": name,
                    "reason": reason,
                    "dns": list(dns.values()),
                    "cut_off_aliases": cut_off,
                }
            )
            continue
        repairs.append(
            {
                "id": entity_id,
                "old_name": name,
                "new_name": new_name,
                "also_held_by": also_held_by,
                "aliases": [a for a in aliases if a not in cut_off],
                "removed_aliases": cut_off,
            }
        )
    return {"repairs": repairs, "review": review}


def repair_dn_names(conn: sqlite3.Connection, *, confirm: bool = False) -> dict:
    """Repair names and aliases that came from an Exchange DN.

    See ``plan_dn_name_repairs`` for the rules.

    Dry-run by default. With ``confirm`` the store is backed up before the first
    write. No other writer can get in between the backup, the plan and the
    update, so the backup is exactly the store as it was before the repair.
    """
    if not confirm:
        return {**plan_dn_name_repairs(conn), "backup": None}

    backup_path = None
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        plan = plan_dn_name_repairs(conn)
        db_path = _store_file_path(conn)
        if plan["repairs"] and db_path is not None:
            backup_path = str(backup_store(db_path))
        for item in plan["repairs"]:
            conn.execute(
                "UPDATE entities SET name = ?, aliases = ? WHERE id = ?",
                (item["new_name"], json.dumps(item["aliases"]), item["id"]),
            )
            _record_alias_changes(conn, item["id"], removed=item["removed_aliases"])
    return {**plan, "backup": backup_path}
