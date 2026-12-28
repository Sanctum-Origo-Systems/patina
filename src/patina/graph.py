from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable

from patina.models import Claim, Entity, Observation, Relationship
from patina.owner import normalize_alias
from patina.store import record_alias_provenance

_SLACK_ID_PAT = re.compile(r"^[UW](?=[A-Z0-9]*\d)[A-Z0-9]{8,10}$")
_DN_CN_PAT = re.compile(r"(^|/)CN=")
_DN_HANDLE_RE = re.compile(
    r"/cn=[0-9a-f]{8}(?:-?[0-9a-f]{4}){3}-?[0-9a-f]{12}-(?P<handle>[^/=,]+)$",
    re.IGNORECASE,
)
_GUID_SHAPE = "00000000-0000-0000-0000-000000000000"
_HEX_DIGIT_RE = re.compile(r"[0-9a-f]", re.IGNORECASE)

# --- Identity contract (#444/#447/#511) ---
# Identifier types, strongest first. This is the single source of truth for
# which identifier wins when resolving, deduplicating or splitting entities;
# see docs/features/identity-precedence.md.
IDENTIFIER_PRECEDENCE: tuple[str, ...] = (
    "slack_id",
    "dn",
    "email",
    "handle",
    "display_name",
)

# Machine identifiers that carry no human-readable label.
_OPAQUE_IDENTIFIERS = frozenset({"slack_id", "dn"})

# Display-label preference (lower is better), derived from the precedence:
# readable identifiers in reverse (a full name reads better than a handle or an
# email), then opaque machine IDs strongest first.
_DISPLAY_ORDER: tuple[str, ...] = tuple(
    t for t in reversed(IDENTIFIER_PRECEDENCE) if t not in _OPAQUE_IDENTIFIERS
) + tuple(t for t in IDENTIFIER_PRECEDENCE if t in _OPAQUE_IDENTIFIERS)


def identifier_type(
    name: str,
    *,
    is_display_name: Callable[[str], bool] | None = None,
) -> str | None:
    """Classify *name* as an IDENTIFIER_PRECEDENCE type.

    Returns None for a truncated DN (``/O=`` without ``CN=``), which is never
    an identifier. *is_display_name* can veto the display-name type for
    spaced tokens; vetoed tokens fall through to email or handle.
    """
    upper = name.upper()
    if upper.startswith("/O="):
        return "dn" if _DN_CN_PAT.search(upper) else None
    if "CN=" in upper:
        return "dn"
    if " " in name and (is_display_name is None or is_display_name(name)):
        return "display_name"
    if "@" in name:
        return "email"
    if _SLACK_ID_PAT.match(name):
        return "slack_id"
    return "handle"


def dn_key(token: str) -> str | None:
    """Comparison key of a full DN: the whole string without case, else None."""
    clean = normalize_alias(token).strip()
    return clean.casefold() if identifier_type(clean) == "dn" else None


def dn_keys(tokens: Iterable[str]) -> set[str]:
    """Comparison keys of the full DNs among *tokens*."""
    return {key for key in (dn_key(t) for t in tokens if t) if key}


def _dn_trailing_handle(dn: str) -> str | None:
    """Return the handle after the GUID in an Exchange DN, e.g. ...CN=<guid>-DBROOK."""
    m = _DN_HANDLE_RE.search(dn.strip())
    return m.group("handle") if m else None


def _dn_short_name(dn: str) -> str | None:
    """Short name at the end of a full DN, without case; None if it is not a plain handle."""
    handle = (_dn_trailing_handle(dn) or "").strip()
    if not handle or identifier_type(handle) != "handle":
        return None
    return handle.casefold()


def is_id_fragment(short_name: str) -> bool:
    """True for a piece of a machine ID at the end of a DN, which is not a name (#747).

    That is a GUID, whole or cut off anywhere after its first dash, or 10 to 32
    hex digits without dashes. Letters a-f alone can be a name (``facade-bee``),
    so a fragment has at least one digit.
    """
    if not any(c in "0123456789" for c in short_name):
        return False
    shape = _HEX_DIGIT_RE.sub("0", short_name)
    if "-" in shape:
        return _GUID_SHAPE.startswith(shape)
    return 10 <= len(shape) <= 32 and not shape.strip("0")


def dn_display_label(dn: str) -> str:
    """How a person known only by a full DN is shown: its readable short name, else the DN."""
    short_name = _dn_short_name(dn)
    return dn if short_name is None or is_id_fragment(short_name) else short_name


def is_dn_label(name: str, aliases: Iterable[str]) -> bool:
    """True when *name* is only a short name taken from a DN among *aliases* (#731).

    Such a name is a display label and never matches anyone. A handle that a
    source really sent is also stored as an alias, so it is not a label.
    """
    key = name.strip().casefold()
    held = [normalize_alias(a).strip() for a in aliases if a]
    return any(_dn_short_name(a) == key for a in held) and not any(
        a.lstrip("@").casefold() == key for a in held
    )


def pin_genuine_name(name: str, held: list[str], gained: list[str]) -> list[str]:
    """*gained*, plus *name* when a gained DN would make a genuine name look like a label."""
    if is_dn_label(name, [*held, *gained]) and not is_dn_label(name, held):
        return [*gained, name]
    return gained


def identifier_rank(name: str) -> int:
    """Precedence rank of *name* (0 = strongest); non-identifiers rank last."""
    kind = identifier_type(name)
    if kind is None:
        return len(IDENTIFIER_PRECEDENCE)
    return IDENTIFIER_PRECEDENCE.index(kind)


def _name_type_rank(
    name: str,
    *,
    is_display_name: Callable[[str], bool] | None = None,
) -> int:
    """Display-label rank: full name (0) > handle (1) > email (2) > Slack ID (3) > DN (4).

    A truncated DN is not an identifier, so it never outranks one: it shares
    the last slot with the full DN.
    """
    kind = identifier_type(name, is_display_name=is_display_name)
    if kind is None:
        return len(_DISPLAY_ORDER) - 1
    return _DISPLAY_ORDER.index(kind)


def _display_rank(name: str, aliases: list[str]) -> float:
    """``_name_type_rank`` for choosing an entity's name at ingest (#731).

    A short name taken from a DN only replaces a DN, and a cut-off DN loses to
    everything, including the full DN.
    """
    if identifier_type(name) is None:
        return len(_DISPLAY_ORDER)
    if is_dn_label(name, aliases):
        return _DISPLAY_ORDER.index("dn") - 0.5
    return _name_type_rank(name)


def _is_multi_identity(name: str, aliases: list[str]) -> bool:
    """True when tokens contain >1 distinct Slack ID or DN — a known sink.

    Truncated DNs (/O= without CN=) are not identifiers, so they are never
    counted as DNs here.
    """
    slack_ids: set[str] = set()
    dns: set[str] = set()
    for token in [name] + aliases:
        if not token:
            continue
        clean = normalize_alias(token.strip())
        upper_clean = clean.upper()
        if _SLACK_ID_PAT.match(upper_clean):
            slack_ids.add(upper_clean)
        elif (key := dn_key(clean)) is not None:
            dns.add(key)
    return len(slack_ids) > 1 or len(dns) > 1


def _sole_single_identity_holder(matches: set[str], multi_matches: set[str]) -> str | None:
    """Pick the one alias holder that is not a multi-identity sink.

    A sink never owns a handle (#547, #553). Resolve only when exactly one
    single-identity holder remains, alongside at most one sink (#502 tiebreak).
    """
    candidates = matches - multi_matches
    if len(candidates) == 1 and len(multi_matches) <= 1:
        return next(iter(candidates))
    return None


def normalize_name(name: str) -> str:
    name = name.strip().lstrip("@")
    # A DN is one whole string: an "@" or "," in it separates nothing (#731).
    if identifier_type(name) in (None, "dn"):
        return name.casefold()
    if "@" in name:
        name = name.split("@")[0]
    if "," in name:
        parts = [p.strip() for p in name.split(",", 1)]
        if len(parts) == 2:
            name = f"{parts[1]} {parts[0]}"
    return name.lower().strip()


def _row_aliases(row: sqlite3.Row) -> list[str]:
    return json.loads(row["aliases"] or "[]")


def _name_matches(row: sqlite3.Row, normalized: str) -> bool:
    """True when the stored name is *normalized* and not just a label taken from a DN."""
    return normalize_name(row["name"]) == normalized and not is_dn_label(
        row["name"], _row_aliases(row)
    )


def _pick_dn_holder(holders: list[sqlite3.Row]) -> str:
    """The entity a DN goes to when *holders* all hold it (an already-split record).

    Always picks one, so a split record never gains another entity: a single
    person before a sink, then the best display name, then the oldest.
    """
    best = min(
        holders,
        key=lambda r: (
            _is_multi_identity(r["name"], _row_aliases(r)),
            _display_rank(r["name"], _row_aliases(r)),
            r["first_seen"] or "",
            r["id"],
        ),
    )
    return best["id"]


def resolve_entity_id(
    conn: sqlite3.Connection,
    name: str,
    aliases: list[str] | None = None,
) -> str | None:
    if not name or not name.strip():
        return None

    # A DN is matched only as a whole string (phase 2b). A cut-off DN, or a short
    # name taken from a DN, is no identifier: it skips only the name phases.
    name_kind = identifier_type(normalize_alias(name).strip())
    match_by_name = name_kind not in (None, "dn") and not is_dn_label(name, aliases or [])
    incoming_dns = dn_keys([name, *(aliases or [])])

    non_owner_rows = None

    # --- Phase 1: Exact name match (ambiguity-safe) ---
    rows = []
    if match_by_name:
        rows = [
            r
            for r in conn.execute(
                "SELECT id, name, aliases FROM entities WHERE name = ? AND is_owner = 0",
                (name,),
            )
            if not is_dn_label(r["name"], _row_aliases(r))
        ]

    # --- Phase 2: Slack ID priority lookup (ambiguity-safe) ---
    if aliases:
        incoming_slack_ids = set()
        for alias in aliases:
            if not alias:
                continue
            stripped = normalize_alias(alias)
            if identifier_type(stripped) == "slack_id":
                incoming_slack_ids.add(stripped)

        if incoming_slack_ids:
            non_owner_rows = conn.execute(
                "SELECT id, name, aliases FROM entities WHERE is_owner = 0"
            ).fetchall()

            all_holders: dict[str, list[sqlite3.Row]] = {}
            for slack_id in incoming_slack_ids:
                holders: list[sqlite3.Row] = []
                for r in non_owner_rows:
                    for stored_alias in json.loads(r["aliases"] or "[]"):
                        if normalize_alias(stored_alias) == slack_id:
                            holders.append(r)
                            break
                if holders:
                    all_holders[slack_id] = holders

            if all_holders:
                all_entity_ids = set()
                for holders in all_holders.values():
                    for r in holders:
                        all_entity_ids.add(r["id"])

                if len(all_entity_ids) == 1:
                    return all_entity_ids.pop()

                for slack_id, holders in all_holders.items():
                    holder_ids = {r["id"] for r in holders}
                    if len(holder_ids) > 1:
                        clean: list[sqlite3.Row] = []
                        for r in holders:
                            bare_slack_ids = set()
                            for sa in json.loads(r["aliases"] or "[]"):
                                bare = normalize_alias(sa)
                                if identifier_type(bare) == "slack_id":
                                    bare_slack_ids.add(bare)
                            if len(bare_slack_ids) == 1:
                                clean.append(r)
                        if len(clean) == 1:
                            return clean[0]["id"]
                        return None

    # --- Phase 2b: Full DNs, compared as whole strings without case ---
    dn_holding_ids: set[str] = set()
    if incoming_dns:
        dn_rows = conn.execute(
            "SELECT id, name, aliases, first_seen FROM entities WHERE is_owner = 0"
        ).fetchall()
        held_dns = {r["id"]: dn_keys([r["name"], *_row_aliases(r)]) for r in dn_rows}
        for key in sorted(incoming_dns):
            holders = [r for r in dn_rows if key in held_dns[r["id"]]]
            if holders:
                return _pick_dn_holder(holders)
        # Nobody holds the incoming DN, so whoever holds a DN holds another one.
        # Two different DNs are two people: no weaker match below may join them.
        dn_holding_ids = {eid for eid, held in held_dns.items() if held}

    # --- Phase 3: Exact name match ambiguity check ---
    name_clean = normalize_alias(name)
    normalized = normalize_name(name_clean) if match_by_name else ""

    if len(rows) == 1 and rows[0]["id"] not in dn_holding_ids:
        if not (normalized and len(normalized) > 2):
            return rows[0]["id"]
        if non_owner_rows is None:
            non_owner_rows = conn.execute(
                "SELECT id, name, aliases FROM entities WHERE is_owner = 0"
            ).fetchall()
        norm_count = sum(1 for r in non_owner_rows if _name_matches(r, normalized))
        if norm_count <= 1:
            return rows[0]["id"]

    # --- Phase 4: Normalized name / alias match (ambiguity-safe) ---
    if normalized and len(normalized) > 2:
        if non_owner_rows is None:
            non_owner_rows = conn.execute(
                "SELECT id, name, aliases FROM entities WHERE is_owner = 0"
            ).fetchall()

        name_matches: set[str] = set()
        for r in non_owner_rows:
            if _name_matches(r, normalized):
                name_matches.add(r["id"])
        if len(name_matches) == 1 and not name_matches & dn_holding_ids:
            return name_matches.pop()

        if not name_matches:
            alias_matches: set[str] = set()
            multi_matches: set[str] = set()
            for r in non_owner_rows:
                r_aliases = json.loads(r["aliases"] or "[]")
                for alias in r_aliases:
                    clean = normalize_alias(alias)
                    if normalize_name(clean) == normalized:
                        alias_matches.add(r["id"])
                        if _is_multi_identity(r["name"], r_aliases):
                            multi_matches.add(r["id"])
                        break
            holder = _sole_single_identity_holder(alias_matches, multi_matches)
            if holder is not None and holder not in dn_holding_ids:
                return holder

    # --- Phase 5: Remaining provided aliases, in IDENTIFIER_PRECEDENCE order ---
    if aliases:
        if non_owner_rows is None:
            non_owner_rows = conn.execute(
                "SELECT id, name, aliases FROM entities WHERE is_owner = 0"
            ).fetchall()
        ranked: list[tuple[int, str]] = []
        for alias in aliases:
            if not alias:
                continue
            stripped = normalize_alias(alias)
            kind = identifier_type(stripped)
            # Slack IDs and full DNs were handled in phases 2 and 2b; truncated
            # DNs are not identifiers.
            if kind is None or kind in _OPAQUE_IDENTIFIERS:
                continue
            ranked.append((IDENTIFIER_PRECEDENCE.index(kind), stripped))
        ranked.sort(key=lambda item: item[0])
        for rank, stripped in ranked:
            # Only handles get the sink guard; a sink's absorbed emails still
            # resolve to it until split_dn_sink routes them (#485).
            is_handle = IDENTIFIER_PRECEDENCE[rank] == "handle"
            matches: set[str] = set()
            multi_matches_2: set[str] = set()
            for r in non_owner_rows:
                r_aliases = json.loads(r["aliases"] or "[]")
                for stored_alias in r_aliases:
                    if normalize_alias(stored_alias) == stripped:
                        matches.add(r["id"])
                        if is_handle and _is_multi_identity(r["name"], r_aliases):
                            multi_matches_2.add(r["id"])
                        break
            holder = _sole_single_identity_holder(matches, multi_matches_2)
            if holder is not None and holder not in dn_holding_ids:
                return holder
            if matches:
                continue
            norm_alias = normalize_name(stripped)
            if norm_alias and len(norm_alias) > 2:
                name_matches_2: set[str] = set()
                for r in non_owner_rows:
                    if _name_matches(r, norm_alias):
                        name_matches_2.add(r["id"])
                if len(name_matches_2) == 1 and not name_matches_2 & dn_holding_ids:
                    return name_matches_2.pop()

    return None


def _strip_foreign_slack_ids(
    conn: sqlite3.Connection,
    aliases: list[str],
    target_id: str,
) -> list[str]:
    """Remove Slack ID aliases already held by a different entity."""
    result = []
    for alias in aliases:
        stripped = normalize_alias(alias)
        if not _SLACK_ID_PAT.match(stripped):
            result.append(alias)
            continue
        row = conn.execute(
            "SELECT id FROM entities WHERE id != ? AND is_owner = 0"
            " AND (UPPER(name) = ? OR UPPER(name) = ? OR aliases LIKE ? OR aliases LIKE ?)",
            (
                target_id,
                stripped.upper(),
                f"SLACK:{stripped.upper()}",
                f'%"{stripped}"%',
                f'%"slack:{stripped}"%',
            ),
        ).fetchone()
        if row is None:
            result.append(alias)
    return result


def _sink_held_id_aliases(name: str, held: list[str], incoming: list[str]) -> list[str]:
    """Incoming aliases a multi-identity sink may take (#561).

    Only forms of a Slack ID or DN the sink already holds in bare form, e.g.
    ``slack:W0EXAMPLE2`` when ``W0EXAMPLE2`` is held. Handles, emails, names
    and any Slack ID or DN the sink does not hold are dropped.
    """
    bare_ids = {
        token.upper()
        for token in [name, *held]
        if token
        and normalize_alias(token) == token
        and identifier_type(token) in _OPAQUE_IDENTIFIERS
    }
    return [alias for alias in incoming if alias and normalize_alias(alias).upper() in bare_ids]


def record_added_aliases(
    conn: sqlite3.Connection,
    entity_id: str,
    before: list[str],
    after: list[str],
    *,
    adapter: str | None,
    observation_id: str | None,
) -> None:
    """Record an 'added' provenance row for each alias in after but not in before.

    Writes nothing when adapter is None, since the alias source is unknown.
    Does not commit; the caller owns the transaction.
    """
    if adapter is None:
        return
    present = set(before)
    for alias in dict.fromkeys(after):
        if alias in present:
            continue
        record_alias_provenance(
            conn,
            entity_id,
            alias,
            adapter=adapter,
            action="added",
            observation_id=observation_id,
        )


_STRONG_IDENTIFIERS = frozenset({"slack_id", "dn", "email"})


def _strong_identifiers(tokens: list[str]) -> set[str]:
    """Slack IDs, DNs (as ``dn_key``) and emails among *tokens*, prefix-stripped."""
    result: set[str] = set()
    for token in tokens:
        if not token:
            continue
        stripped = normalize_alias(token)
        if identifier_type(stripped) in _STRONG_IDENTIFIERS:
            result.add(dn_key(stripped) or stripped)
    return result


def _ingest_merge_allowed(
    conn: sqlite3.Connection,
    keep_id: str,
    drop: sqlite3.Row,
    incoming_aliases: list[str],
) -> bool:
    """True when ingest may fold the stored *drop* entity into *keep_id* (#555).

    Only an ID match qualifies: *keep_id* must hold an incoming Slack ID, DN or
    email that *drop* does not. The merge is refused when the two together
    would hold more than one Slack ID or DN, so a sink is never merged away and
    no person gains a sink's identities.
    """
    keep = conn.execute("SELECT name, aliases FROM entities WHERE id = ?", (keep_id,)).fetchone()
    keep_tokens = [keep["name"], *json.loads(keep["aliases"] or "[]")]
    drop_tokens = [drop["name"], *json.loads(drop["aliases"] or "[]")]
    incoming = _strong_identifiers(incoming_aliases)
    if not (incoming & _strong_identifiers(keep_tokens)) - _strong_identifiers(drop_tokens):
        return False
    return not _is_multi_identity(keep_tokens[0], keep_tokens[1:] + drop_tokens)


def _merge_on_ingest(
    conn: sqlite3.Connection,
    *,
    keep_id: str,
    drop_id: str,
    drop: sqlite3.Row,
    adapter: str | None,
    observation_id: str | None,
) -> None:
    """Merge *drop_id* into *keep_id*, recording a 'merge' row per dropped token.

    merge_entities moves the dropped entity's provenance to the survivor, so
    the 'merge' rows under *drop_id* are what keeps the two apart; the
    observation they cite is the one now sent by *keep_id*.
    """
    from patina.maintenance import merge_entities

    merge_entities(conn, keep_id=keep_id, drop_id=drop_id)
    for token in dict.fromkeys([drop["name"], *json.loads(drop["aliases"] or "[]")]):
        record_alias_provenance(
            conn,
            drop_id,
            token,
            adapter=adapter or "unknown",
            action="merge",
            observation_id=observation_id,
        )


def _drop_cut_off_dns(entity: Entity) -> None:
    """Keep a cut-off DN out of an incoming person's name and aliases (#731).

    A cut-off name gives way to the display label of the full DN it came with.
    A multi-identity sink keeps its cut-off DN as a neutral name.
    """
    if _is_multi_identity(entity.name, entity.aliases):
        return
    entity.aliases = [
        a for a in entity.aliases if a and identifier_type(normalize_alias(a).strip()) is not None
    ]
    if identifier_type(entity.name.strip()) is None:
        full = sorted(a for a in entity.aliases if dn_key(a))
        if full:
            entity.name = dn_display_label(normalize_alias(full[0]).strip())


def upsert_entity(
    conn: sqlite3.Connection,
    entity: Entity,
    *,
    adapter: str | None = None,
    observation_id: str | None = None,
) -> None:
    _drop_cut_off_dns(entity)

    # IDs outrank names: no name-only re-resolve may override this match (#555).
    existing_id = resolve_entity_id(conn, entity.name, entity.aliases)

    if existing_id and existing_id != entity.id:
        source = conn.execute(
            "SELECT name, aliases FROM entities WHERE id = ?", (entity.id,)
        ).fetchone()
        if source:
            if _ingest_merge_allowed(conn, existing_id, source, entity.aliases):
                _merge_on_ingest(
                    conn,
                    keep_id=existing_id,
                    drop_id=entity.id,
                    drop=source,
                    adapter=adapter,
                    observation_id=observation_id,
                )
            else:
                # Leave the conflict to dedup's preview/confirm review.
                existing_id = entity.id

    if existing_id and existing_id != entity.id:
        existing = conn.execute(
            "SELECT name, aliases FROM entities WHERE id = ?", (existing_id,)
        ).fetchone()
        existing_aliases = json.loads(existing["aliases"] or "[]")
        new_aliases = _strip_foreign_slack_ids(conn, entity.aliases, existing_id)
        name = existing["name"]
        # A sink never gains a member's handle, email or new ID (#561).
        if _is_multi_identity(name, existing_aliases):
            new_aliases = _sink_held_id_aliases(name, existing_aliases, new_aliases)
        merged_aliases = list(set(existing_aliases + new_aliases))
        # A sink keeps its name and never collects the incoming name (#547).
        if not _is_multi_identity(name, merged_aliases):
            if _display_rank(entity.name, entity.aliases) < _display_rank(name, existing_aliases):
                if identifier_type(name) and not is_dn_label(name, existing_aliases):
                    new_aliases = new_aliases + [name]
                name = entity.name
            else:
                if (
                    entity.name != name
                    and identifier_type(entity.name)
                    and not is_dn_label(entity.name, entity.aliases)
                ):
                    new_aliases = new_aliases + _strip_foreign_slack_ids(
                        conn, [entity.name], existing_id
                    )
                new_aliases = pin_genuine_name(name, existing_aliases, new_aliases)
            merged_aliases = list(set(existing_aliases + new_aliases))
        conn.execute(
            "UPDATE entities SET name = ?, aliases = ?, last_seen = ? WHERE id = ?",
            (name, json.dumps(merged_aliases), entity.last_seen, existing_id),
        )
        record_added_aliases(
            conn,
            existing_id,
            existing_aliases,
            new_aliases,
            adapter=adapter,
            observation_id=observation_id,
        )
        conn.commit()
        entity.id = existing_id
        return

    existing = conn.execute(
        "SELECT name, aliases FROM entities WHERE id = ?", (entity.id,)
    ).fetchone()

    if existing:
        existing_aliases = json.loads(existing["aliases"] or "[]")
        new_aliases = _strip_foreign_slack_ids(conn, entity.aliases, entity.id)
        # A sink never gains a member's handle, email or new ID (#561).
        if _is_multi_identity(existing["name"], existing_aliases):
            new_aliases = _sink_held_id_aliases(existing["name"], existing_aliases, new_aliases)
        merged_aliases = list(set(existing_aliases + new_aliases))
        if (
            _is_multi_identity(existing["name"], merged_aliases)
            or _display_rank(existing["name"], existing_aliases)
            < _display_rank(entity.name, entity.aliases)
            # Another spelling of the DN it is already shown as.
            or (dn_key(existing["name"]) and dn_key(entity.name))
        ):
            name = existing["name"]
            new_aliases = pin_genuine_name(name, existing_aliases, new_aliases)
        else:
            name = entity.name
            if dn_key(existing["name"]):
                new_aliases = new_aliases + [existing["name"]]
        merged_aliases = list(set(existing_aliases + new_aliases))
        conn.execute(
            "UPDATE entities SET name = ?, aliases = ?, last_seen = ? WHERE id = ?",
            (name, json.dumps(merged_aliases), entity.last_seen, entity.id),
        )
        record_added_aliases(
            conn,
            entity.id,
            existing_aliases,
            new_aliases,
            adapter=adapter,
            observation_id=observation_id,
        )
    else:
        safe_aliases = _strip_foreign_slack_ids(conn, entity.aliases, entity.id)
        conn.execute(
            """INSERT INTO entities
                   (id, type, name, aliases, metadata, first_seen, last_seen,
                    decay_rate)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                entity.id,
                entity.type,
                entity.name,
                json.dumps(safe_aliases),
                json.dumps(entity.metadata),
                entity.first_seen,
                entity.last_seen,
                entity.decay_rate,
            ),
        )
        record_added_aliases(
            conn,
            entity.id,
            [],
            safe_aliases,
            adapter=adapter,
            observation_id=observation_id,
        )
    conn.commit()


def upsert_relationship(conn: sqlite3.Connection, rel: Relationship) -> None:
    conn.execute(
        """INSERT INTO relationships
               (id, subject_id, predicate, object_id, confidence,
                first_seen, last_confirmed, source_ids)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               confidence = MAX(relationships.confidence, excluded.confidence),
               last_confirmed = excluded.last_confirmed""",
        (
            rel.id,
            rel.subject_id,
            rel.predicate,
            rel.object_id,
            rel.confidence,
            rel.first_seen,
            rel.last_confirmed,
            json.dumps(rel.source_ids),
        ),
    )
    conn.commit()


def insert_claim(conn: sqlite3.Connection, claim: Claim) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO claims
               (id, subject_id, predicate, object, confidence,
                first_asserted, last_confirmed, decay_rate, source_ids)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            claim.id,
            claim.subject_id,
            claim.predicate,
            claim.object,
            claim.confidence,
            claim.first_asserted,
            claim.last_confirmed,
            claim.decay_rate,
            json.dumps(claim.source_ids),
        ),
    )
    conn.commit()


def insert_observation(conn: sqlite3.Connection, obs: Observation) -> bool:
    existing = conn.execute("SELECT 1 FROM observations WHERE id = ?", (obs.id,)).fetchone()

    conn.execute(
        """INSERT INTO observations
               (id, source, channel_id, thread_id, timestamp,
                sender_entity_id, text, metadata, ingested_at, processed, outcome)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               channel_id = CASE
                   WHEN observations.channel_id IS NULL OR observations.channel_id = ''
                   THEN excluded.channel_id
                   ELSE observations.channel_id
               END,
               thread_id = CASE
                   WHEN observations.thread_id IS NULL OR observations.thread_id = ''
                   THEN excluded.thread_id
                   ELSE observations.thread_id
               END""",
        (
            obs.id,
            obs.source,
            obs.channel_id,
            obs.thread_id,
            obs.timestamp,
            obs.sender_entity_id,
            obs.text,
            json.dumps(obs.metadata),
            obs.ingested_at,
            obs.processed,
            obs.outcome,
        ),
    )
    conn.commit()
    return existing is None


def get_entity(conn: sqlite3.Connection, entity_id: str) -> Entity | None:
    row = conn.execute("SELECT * FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if row is None:
        return None
    return Entity(
        id=row["id"],
        type=row["type"],
        name=row["name"],
        aliases=json.loads(row["aliases"]) if row["aliases"] else [],
        metadata=json.loads(row["metadata"]) if row["metadata"] else {},
        first_seen=row["first_seen"],
        last_seen=row["last_seen"],
        decay_rate=row["decay_rate"],
    )


def count_entities(conn: sqlite3.Connection, entity_type: str | None = None) -> int:
    if entity_type:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM entities WHERE type = ?", (entity_type,)
        ).fetchone()
    else:
        row = conn.execute("SELECT COUNT(*) AS c FROM entities").fetchone()
    return row["c"]


def count_observations(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS c FROM observations").fetchone()
    return row["c"]
