from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import typer

from patina.autonomy.actions import (
    approve_action,
    list_pending,
    reject_action,
)
from patina.autonomy.evaluate import evaluate_autonomy
from patina.autonomy.levels import (
    DOMAINS,
    can_advance,
    current_level,
    is_frozen,
    level_description,
    set_level,
)
from patina.autonomy.tracker import (
    check_demotion,
    clear_anti_pattern,
    get_anti_patterns,
)
from patina.beliefs.contradictions import (
    MAX_CONTRADICTIONS,
    count_by_predicate,
    find_all_contradictions,
)
from patina.beliefs.decay import get_stale_beliefs
from patina.beliefs.relationships import get_relationship_map
from patina.decisions import record_decision
from patina.graph import count_entities, count_observations
from patina.ingest import ingest_from_export
from patina.llm import MockLLM
from patina.priority.catch_up import catch_up as do_catch_up
from patina.priority.catch_up import priorities as do_priorities
from patina.priority.objectives import (
    add_objective,
    get_objective,
    list_objectives,
    remove_objective,
    update_objective,
)
from patina.store import (
    connect,
    delete_dangling_references,
    find_dangling_references,
    get_db_path,
    init_db,
)
from patina.style.consolidator import build_all_profiles
from patina.style.draft import generate_draft, load_style_profile
from patina.version import version_text

app = typer.Typer(help="Patina — a cognitive app that compounds.")
objectives_app = typer.Typer(help="Manage objectives.")
app.add_typer(objectives_app, name="objectives")
style_app = typer.Typer(help="Style profiles.")
app.add_typer(style_app, name="style")
autonomy_app = typer.Typer(help="Autonomy system.")
app.add_typer(autonomy_app, name="autonomy")
entity_app = typer.Typer(help="Entity maintenance.")
app.add_typer(entity_app, name="entity")
heartbeat_app = typer.Typer(help="Background heartbeat tasks.")
app.add_typer(heartbeat_app, name="heartbeat")
owner_app = typer.Typer(help="Owner entity management.")
app.add_typer(owner_app, name="owner")


def _version_option(value: bool) -> None:
    if value:
        typer.echo(version_text())
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_option,
        is_eager=True,
        help="Show the version and where Patina runs from.",
    ),
) -> None:
    pass


@app.command("version")
def version_cmd() -> None:
    """Show the version and where Patina runs from."""
    typer.echo(version_text())


def _bootstrap_home(home_dir: Path) -> None:
    home_dir.mkdir(parents=True, exist_ok=True)
    (home_dir / "journal").mkdir(exist_ok=True)
    (home_dir / "style").mkdir(exist_ok=True)

    soul = home_dir / "SOUL.md"
    if not soul.exists():
        soul.write_text(
            "# SOUL.md\n"
            "#\n"
            "# Define how the agent communicates.\n"
            "# This file is read-only to the agent — it cannot modify its own personality.\n"
            "#\n"
            "# Examples:\n"
            "#   - Be direct and concise\n"
            "#   - No emojis\n"
            "#   - Push back when I'm stalling\n"
            "#   - Match my energy — casual in DMs, formal in client channels\n"
            "\n"
            "## Context Persistence\n"
            "- After significant decisions or insights → call `journal_write` "
            "immediately\n"
            "- After learning a user correction or preference → journal it\n"
            "- After career/strategic discussions → journal the key takeaways\n"
            "- Before ending a long session → checkpoint what matters to the "
            "journal\n"
            "- Context is working memory. Journal is long-term memory. Never rely "
            "on\n"
            "  context alone for anything that matters beyond this moment.\n"
            "\n"
            "## Journal Search\n"
            '- Never say "I don\'t have context" or "we haven\'t discussed this" '
            "without\n"
            "  first calling `journal_search`\n"
            "- If a user asks about a prior conversation, search the journal "
            "before\n"
            "  responding\n"
            "- The journal is your long-term memory — use it\n",
            encoding="utf-8",
        )

    profile = home_dir / "PROFILE.md"
    if not profile.exists():
        profile.write_text(
            "# PROFILE.md\n"
            "#\n"
            "# Auto-generated summary of the user from the belief graph.\n"
            "# Will be populated after ingestion and processing.\n"
        )

    style_self = home_dir / "style" / "self.md"
    if not style_self.exists():
        style_self.write_text(
            "# self.md\n"
            "#\n"
            "# Your observed communication patterns.\n"
            "# Populated by `patina style build`.\n"
        )

    import yaml

    config = home_dir / "config.yaml"
    if not config.exists():
        default_config = {
            "owner": {"user_ids": [], "name": ""},
            "adapters": {"chat": [], "email": []},
            "heartbeat": {
                "enabled": True,
                "interval_minutes": 30,
                "tasks": {
                    "ingest": True,
                    "decay": True,
                    "escalation_check": True,
                    "profile_refresh": False,
                },
            },
        }
        config.write_text(yaml.dump(default_config, default_flow_style=False))

    gateway_config = home_dir / "gateway.yaml"
    if not gateway_config.exists():
        default_gateway = {
            "adapters": {
                "telegram": {
                    "enabled": False,
                    "token": "${TELEGRAM_BOT_TOKEN}",
                    "allowed_users": [],
                },
            },
            "agent_url": "http://127.0.0.1:8321",
        }
        gateway_config.write_text(yaml.dump(default_gateway, default_flow_style=False))


@app.command()
def init(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Initialize the Patina database and home directory."""
    import yaml

    from patina.store import DEFAULT_HOME

    home_dir = home or DEFAULT_HOME
    _bootstrap_home(home_dir)
    db_path = get_db_path(home)
    init_db(db_path)

    config_path = home_dir / "config.yaml"
    with open(config_path) as f:
        config = yaml.safe_load(f) or {}

    owner = config.setdefault("owner", {})
    if not owner.get("user_ids"):
        typer.echo()
        typer.echo("Your messaging user ID (e.g., Slack member ID, email address).")
        typer.echo("Leave blank to set later in config.yaml.")
        user_id = input("> ").strip()
        if user_id:
            owner["user_ids"] = [user_id]
            if not owner.get("name"):
                name = input("Your display name: ").strip()
                if name:
                    owner["name"] = name
            with open(config_path, "w") as f:
                yaml.dump(config, f, default_flow_style=False)
            typer.echo(f"Owner set: {user_id}")

    typer.echo(f"Initialized Patina at {home_dir}")


@app.command("extract")
def extract_cmd(
    batch_size: int = typer.Option(10, "--batch-size", help="Messages per LLM call"),
    limit: int = typer.Option(500, "--limit", help="Max observations to process"),
    model: str = typer.Option("sonnet", "--model", help="Claude model to use"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Count without calling LLM"),
    reprocess: bool = typer.Option(
        False, "--reprocess", help="Reset processed flag before extracting"
    ),
    since: str | None = typer.Option(
        None, "--since", help="Reprocess observations since DATE (ISO)"
    ),
    source: str | None = typer.Option(
        None, "--source", help="Reprocess observations from this source"
    ),
    history: bool = typer.Option(
        False, "--history", help="Show the last N extraction runs instead of extracting"
    ),
    history_count: int | None = typer.Argument(
        None, metavar="[N]", help="Number of runs for --history (default 10)", min=1
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Extract beliefs from unprocessed observations via LLM."""
    if history:
        _print_extraction_history(history_count or 10, home)
        return
    if history_count is not None:
        typer.echo("N is only valid with --history.", err=True)
        raise typer.Exit(2)

    if reprocess:
        from patina.maintenance import reprocess_observations

        db_path = get_db_path(home)
        if not db_path.exists():
            typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
            raise typer.Exit(1)

        conn = connect(db_path)
        try:
            result = reprocess_observations(conn, since=since, source=source, dry_run=dry_run)
            mode = "Would reset" if dry_run else "Reset"
            typer.echo(f"{mode} {result['reset_count']} observations for reprocessing.")
        finally:
            conn.close()

        if dry_run:
            return

    from patina.beliefs.extractor import extract_beliefs

    extract_beliefs(
        batch_size=batch_size,
        limit=limit,
        model=model,
        dry_run=dry_run,
        home=home,
    )


def _print_extraction_history(limit: int, home: Path | None) -> None:
    import json

    from patina.store import get_recent_extraction_runs

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        runs = get_recent_extraction_runs(conn, limit)
    finally:
        conn.close()

    if not runs:
        typer.echo("No extraction runs recorded.")
        return

    typer.echo(
        f"{'Date':<20} {'Processed':>9} {'Skipped':>8} {'Collisions':>10} {'Fallbacks':>9}"
        "  Top source (skips)"
    )
    for run in runs:
        by_source = json.loads(run["by_source_json"] or "{}")
        top = max(
            by_source.items(),
            key=lambda kv: kv[1].get("skipped_unresolved", 0),
            default=None,
        )
        if top and top[1].get("skipped_unresolved", 0):
            top_label = f"{top[0]} ({top[1]['skipped_unresolved']})"
        else:
            top_label = "-"
        date = run["started_at"][:19].replace("T", " ")
        typer.echo(
            f"{date:<20} {run['observations_processed']:>9} "
            f"{run['skipped_unresolved']:>8} {run['alias_collisions']:>10} "
            f"{run['batch_fallbacks']:>9}  {top_label}"
        )


def _get_discovery_threshold(home: Path | None) -> int:
    import yaml

    from patina.store import DEFAULT_HOME

    config_path = (home or DEFAULT_HOME) / "config.yaml"
    if not config_path.exists():
        return 3
    try:
        with open(config_path) as f:
            config = yaml.safe_load(f) or {}
    except Exception:
        return 3
    return config.get("discovery", {}).get("zero_streak_threshold", 3)


def _write_journal_warning(home: Path | None, warning: str) -> None:
    import hashlib
    from datetime import UTC, datetime

    db_path = get_db_path(home)
    init_db(db_path)
    conn = connect(db_path)
    try:
        now = datetime.now(UTC).isoformat()
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        entry_id = hashlib.sha256(f"journal:{today}:{now}".encode()).hexdigest()[:16]
        conn.execute(
            """INSERT INTO journal (id, date, body, entry_type, created_at)
               VALUES (?, ?, ?, 'note', ?)""",
            (entry_id, today, warning, now),
        )
        conn.commit()
    finally:
        conn.close()


def _echo_relevance(counts: dict[str, int], sender_unresolved: int = 0) -> None:
    """Print Outlook keep/drop counts by reason (counts and reasons only)."""
    from patina.ingest import DROPPED_PREFIX, RELEVANCE_DROP_REASONS

    drop_keys = {f"{DROPPED_PREFIX}{r}" for r in RELEVANCE_DROP_REASONS}
    dropped = sum(n for k, n in counts.items() if k in drop_keys)
    total = sum(counts.values())
    typer.echo(f"Outlook relevance: {total} fetched, {total - dropped} kept, {dropped} dropped")
    for reason in sorted(counts, key=lambda k: (k in drop_keys, k)):
        typer.echo(f"  {reason}: {counts[reason]}")
    if sender_unresolved:
        typer.echo(f"  sender_unresolved: {sender_unresolved} (not_direct, no sender address)")


def _ingest_dry_run(from_export: Path | None, lookback_days: int, home: Path | None) -> None:
    if from_export:
        typer.echo("--dry-run applies to live adapters only.", err=True)
        raise typer.Exit(2)

    from patina.ingest import ingest_all

    result = ingest_all(home=home, lookback_days=lookback_days, dry_run=True)
    if result.get("adapters_run", 0) == 0:
        typer.echo("No adapters configured. Use 'patina connect slack'.")
        return
    typer.echo("Dry run: nothing written.")
    _echo_relevance(result["relevance"], result.get("sender_unresolved", 0))


ingest_app = typer.Typer(help="Ingest messages and manage ingested observations.")
app.add_typer(ingest_app, name="ingest")


@ingest_app.callback(invoke_without_command=True)
def ingest(
    ctx: typer.Context,
    from_export: Path | None = typer.Option(None, "--from-export", help="Path to Slack export zip"),
    lookback_days: int = typer.Option(3, "--lookback-days", help="Days to look back for messages"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report Outlook keep/drop counts by reason without writing"
    ),
) -> None:
    """Ingest messages from export file or configured live adapters."""
    if ctx.invoked_subcommand is not None:
        return

    if dry_run:
        _ingest_dry_run(from_export, lookback_days, home)
        return

    if from_export:
        if not from_export.exists():
            typer.echo(f"Error: {from_export} not found", err=True)
            raise typer.Exit(1)
        result = ingest_from_export(from_export, home=home)
    else:
        from patina.ingest import ingest_all

        result = ingest_all(home=home, lookback_days=lookback_days)
        adapters_run = result.get("adapters_run", 0)
        if adapters_run == 0:
            typer.echo(
                "No adapters configured. Use 'patina connect slack' "
                "or 'patina ingest --from-export <path>'."
            )
            return

    non_person = result.get("non_person_skipped", 0)
    non_person_msg = f", {non_person} non-person senders skipped" if non_person else ""
    typer.echo(
        f"Done. Inserted {result['messages_inserted']} messages "
        f"({result['messages_skipped']} skipped{non_person_msg}). "
        f"{result['entities_created']} entities found. "
        f"Total: {result['total_observations']} observations, "
        f"{result['total_entities']} entities."
    )
    if result.get("relevance"):
        _echo_relevance(result["relevance"], result.get("sender_unresolved", 0))

    channels_seen = result.get("channels_seen", 0)
    newly_watched = result.get("newly_watched", 0)
    typer.echo(f"Discovery: {channels_seen} channels seen, {newly_watched} newly watched")

    zero_streak = result.get("zero_streak", 0)
    threshold = _get_discovery_threshold(home)
    if channels_seen == 0 and zero_streak >= threshold:
        warning = (
            f"Warning: discovery returned 0 channels for "
            f"{zero_streak} consecutive runs. "
            f"Likely causes: adapter/bridge response-shape change, "
            f"permission loss, or no group DMs."
        )
        typer.echo(warning)
        _write_journal_warning(home, warning)


@ingest_app.command("promote")
def ingest_promote(
    obs_id: str | None = typer.Option(None, "--id", help="Observation ID to promote"),
    filter_expr: str | None = typer.Option(
        None, "--filter", help="Select rows by key=value, e.g. adapter=outlook_mcp_calendar"
    ),
    confirm: bool = typer.Option(
        False, "--confirm", help="Promote the rows (default is a dry run)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Promote RETAIN_ONLY observations to RETAIN_AND_EXTRACT so extraction reads them."""
    from patina.maintenance import promote_observations

    if (obs_id is None) == (filter_expr is None):
        typer.echo("Give exactly one of --id or --filter.", err=True)
        raise typer.Exit(2)

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        try:
            result = promote_observations(
                conn, obs_id=obs_id, filter_expr=filter_expr, confirm=confirm
            )
        except ValueError as e:
            typer.echo(str(e), err=True)
            raise typer.Exit(2) from None
    finally:
        conn.close()

    candidates = result["candidates"]
    if confirm:
        typer.echo(f"Promoted {result['promoted']} row(s) to RETAIN_AND_EXTRACT.")
    else:
        typer.echo(f"Dry run: {len(candidates)} RETAIN_ONLY row(s) would be promoted.")
    for row in candidates:
        typer.echo(f"  {row['id']}  {row['adapter']}")
    skipped = result["skipped"]
    if obs_id is not None:
        for row in skipped:
            typer.echo(f"Skipped {row['id']}: already {row['outcome']}")
    elif skipped:
        typer.echo(f"Skipped {len(skipped)} matching row(s) not RETAIN_ONLY.")
    for missing in result["not_found"]:
        typer.echo(f"Not found: {missing}")
    if not confirm and candidates:
        typer.echo("Re-run with --confirm to promote.")


@app.command()
def status(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Show database status."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        obs = count_observations(conn)
        people = count_entities(conn, "person")
        orgs = count_entities(conn, "organization")
        topics = count_entities(conn, "topic")
        refs = count_entities(conn, "reference")
        total = count_entities(conn)
        typer.echo(f"Observations: {obs}")
        parts = [f"{people} people"]
        if orgs:
            parts.append(f"{orgs} organizations")
        parts.extend([f"{topics} topics", f"{refs} references"])
        typer.echo(f"Entities: {total} ({', '.join(parts)})")
    finally:
        conn.close()


@app.command("doctor")
def doctor_cmd(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Check database integrity."""
    from patina.maintenance import ingestion_outcome_counts

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        dangling = find_dangling_references(conn)
        if dangling.get("claims"):
            typer.echo(
                f"WARN dangling claims: {dangling['claims']} claim(s) reference missing entities"
            )
        if dangling.get("relationships"):
            typer.echo(
                f"WARN dangling relationships: {dangling['relationships']} "
                f"relationship(s) reference missing entities"
            )
        if dangling.get("senders"):
            typer.echo(
                f"WARN dangling senders: {dangling['senders']} observation(s) "
                f"reference missing entities"
            )
        if dangling.get("style_exemplars"):
            typer.echo(
                f"WARN dangling style exemplars: {dangling['style_exemplars']} "
                f"style exemplar(s) reference missing entities"
            )
        _echo_outcome_counts(ingestion_outcome_counts(conn))
    finally:
        conn.close()


def _echo_outcome_counts(counts: dict) -> None:
    """Print rows per ingestion outcome, overall then per adapter (#671)."""
    order = ("RETAIN_AND_EXTRACT", "RETAIN_ONLY", "DROP")

    def _fmt(by_outcome: dict[str, int]) -> str:
        return ", ".join(f"{o}={by_outcome.get(o, 0)}" for o in order)

    typer.echo(f"Ingestion outcomes: {_fmt(counts['total'])}")
    for adapter, by_outcome in counts["by_adapter"].items():
        typer.echo(f"  {adapter}: {_fmt(by_outcome)}")


def _format_age(staleness_days: float) -> str:
    if staleness_days < 1.0:
        hours = staleness_days * 24
        return f"{hours:.0f}h ago"
    return f"{staleness_days:.1f}d"


def _truncate(text: str, length: int = 60) -> str:
    if len(text) <= length:
        return text
    return text[: length - 3] + "..."


@app.command("catch-up")
def catch_up_cmd(
    days: int = typer.Option(3, "--days", help="Look back N days"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Show what needs your attention."""
    result = do_catch_up(home=home, days=days)

    typer.echo("── NEEDS ACTION NOW ──────────────────────────────")
    if result["needs_action"]:
        for item in result["needs_action"]:
            age = _format_age(item["staleness_days"])
            typer.echo(
                f"  ⚠ [{item['id'][:8]}] "
                f"{item['sender_name']}: "
                f"{_truncate(item['text'])} ({age} overdue)"
            )
    else:
        typer.echo("  (none)")

    typer.echo()
    typer.echo("── NEW ───────────────────────────────────────────")
    if result["new"]:
        for item in result["new"]:
            age = _format_age(item["staleness_days"])
            typer.echo(
                f"  • [{item['id'][:8]}] {item['sender_name']}: {_truncate(item['text'])} ({age})"
            )
    else:
        typer.echo("  (none)")

    typer.echo()
    typer.echo("── WAITING ───────────────────────────────────────")
    if result["waiting"]:
        for item in result["waiting"]:
            age = _format_age(item["staleness_days"])
            esc = item.get("escalation") or ""
            suffix = f", {esc}" if esc else ""
            typer.echo(
                f"  • [{item['id'][:8]}] "
                f"{item['sender_name']}: "
                f"{_truncate(item['text'])} ({age}{suffix})"
            )
    else:
        typer.echo("  (none)")


@app.command("priorities")
def priorities_cmd(
    days: int = typer.Option(7, "--days", help="Look back N days"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Show items grouped by priority quadrant."""
    result = do_priorities(home=home, days=days)

    labels = {
        "Q1": "Q1 — DO NOW (urgent + important)",
        "Q2": "Q2 — DELEGATE/DECLINE (urgent + not important)",
        "Q3": "Q3 — SCHEDULE (not urgent + important)",
        "Q4": "Q4 — DROP (not urgent + not important)",
    }

    for q in ["Q1", "Q2", "Q3", "Q4"]:
        typer.echo(f"── {labels[q]} ──")
        items = result[q]
        if items:
            for item in items:
                age = _format_age(item["staleness_days"])
                typer.echo(
                    f"  [{item['id'][:8]}] {item['sender_name']}: {_truncate(item['text'])} ({age})"
                )
        else:
            typer.echo("  (none)")
        typer.echo()


@app.command()
def dismiss(
    item_id: str = typer.Argument(..., help="Observation ID to dismiss"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Dismiss an observation."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        row = conn.execute(
            "SELECT id FROM observations WHERE id LIKE ?",
            (item_id + "%",),
        ).fetchone()
        if not row:
            typer.echo(f"No observation found matching '{item_id}'", err=True)
            raise typer.Exit(1)

        record_decision(conn, row["id"], "dismissed")
        typer.echo(f"Dismissed [{row['id'][:8]}]")
    finally:
        conn.close()


@objectives_app.command("add")
def objectives_add(
    label: str = typer.Argument(..., help="Objective label"),
    keywords: str = typer.Option("", "--keywords", help="Comma-separated keywords"),
    participant: list[str] | None = typer.Option(
        None, "--participant", help="Entity ID or email address (repeatable)"
    ),
    customer_domain: list[str] | None = typer.Option(
        None, "--customer-domain", help="Customer domain name (repeatable)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Add a new objective."""
    obj = add_objective(
        label,
        keywords,
        participants=participant,
        customer_domains=customer_domain,
        home=home,
    )
    typer.echo(f"Added objective [{obj.id[:8]}] {obj.label}")
    _echo_objective_targets(obj)


@objectives_app.command("update")
def objectives_update(
    obj_id: str = typer.Argument(..., help="Objective ID (or ID prefix) to update"),
    label: str | None = typer.Option(None, "--label", help="New label"),
    keywords: str | None = typer.Option(None, "--keywords", help="Comma-separated keywords"),
    participant: list[str] | None = typer.Option(
        None, "--participant", help="Entity ID or email address (repeatable, replaces list)"
    ),
    customer_domain: list[str] | None = typer.Option(
        None, "--customer-domain", help="Customer domain name (repeatable, replaces list)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Update an objective; omitted fields are left unchanged."""
    updated = update_objective(
        obj_id,
        label=label,
        keywords=keywords,
        participants=participant or None,
        customer_domains=customer_domain or None,
        home=home,
    )
    obj = get_objective(obj_id, home=home) if updated else None
    if obj is None:
        typer.echo(f"No objective updated matching '{obj_id}'", err=True)
        raise typer.Exit(1)
    typer.echo(f"Updated objective [{obj.id[:8]}] {obj.label}")
    _echo_objective_targets(obj)


def _echo_objective_targets(obj) -> None:
    typer.echo(f"      participants: {', '.join(obj.participants) or '-'}")
    typer.echo(f"      customer_domains: {', '.join(obj.customer_domains) or '-'}")


@objectives_app.command("list")
def objectives_list(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """List active objectives."""
    objs = list_objectives(home=home)
    if not objs:
        typer.echo("No objectives set.")
        return
    for obj in objs:
        kw = f" (keywords: {obj.keywords})" if obj.keywords else ""
        typer.echo(f"  [{obj.id[:8]}] {obj.label}{kw}")
        _echo_objective_targets(obj)


@objectives_app.command("remove")
def objectives_remove(
    obj_id: str = typer.Argument(..., help="Objective ID to remove"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Remove an objective."""
    if remove_objective(obj_id, home=home):
        typer.echo(f"Removed objective [{obj_id[:8]}]")
    else:
        typer.echo(f"No objective found matching '{obj_id}'", err=True)
        raise typer.Exit(1)


def _find_entity_by_name(conn, name: str):
    row = conn.execute(
        "SELECT id, name FROM entities WHERE LOWER(name) LIKE ?",
        (f"%{name.lower()}%",),
    ).fetchone()
    return row


@style_app.command("build")
def style_build(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Build style profiles from sent messages."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        from patina.owner import get_owner_entity_id

        owner_id = get_owner_entity_id(conn)
        if not owner_id:
            typer.echo(
                "No owner entity found. Run 'patina init' and set your user ID, "
                "then ingest messages first.",
                err=True,
            )
            raise typer.Exit(1)

        count = build_all_profiles(conn, owner_id)
        typer.echo(f"Built {count} style profile(s).")
    finally:
        conn.close()


@style_app.command("show")
def style_show(
    entity_name: str = typer.Argument(..., help="Entity name to look up"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Show style profile for an entity."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        row = _find_entity_by_name(conn, entity_name)
        if not row:
            typer.echo(f"No entity found matching '{entity_name}'", err=True)
            raise typer.Exit(1)

        import json

        profile = load_style_profile(conn, row["id"])
        if not profile:
            typer.echo(f"No style profile for {row['name']}.")
            return

        data = json.loads(profile)
        typer.echo(f"Style profile for {row['name']}:")
        for key, val in data.items():
            typer.echo(f"  {key}: {val}")
    finally:
        conn.close()


@app.command("draft")
def draft_cmd(
    to: str = typer.Option(..., "--to", help="Recipient entity name"),
    context: str = typer.Option(..., "--context", help="What to write about"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Generate a draft message."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        row = _find_entity_by_name(conn, to)
        if not row:
            typer.echo(f"No entity found matching '{to}'", err=True)
            raise typer.Exit(1)

        llm = MockLLM()
        draft_text = generate_draft(
            context=context,
            recipient_entity_id=row["id"],
            llm=llm,
            conn=conn,
        )
        typer.echo(f"Draft to {row['name']}:")
        typer.echo(draft_text)
    finally:
        conn.close()


@app.command("beliefs")
def beliefs_cmd(
    entity_type: str = typer.Option("all", "--type", help="Filter: person, topic, or all"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """List entities with claim counts."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if entity_type == "all":
            entities = conn.execute(
                "SELECT id, type, name FROM entities WHERE is_owner = 0 ORDER BY type, name"
            ).fetchall()
        else:
            entities = conn.execute(
                "SELECT id, type, name FROM entities WHERE type = ? AND is_owner = 0 ORDER BY name",
                (entity_type,),
            ).fetchall()

        if not entities:
            typer.echo("No entities found.")
            return

        for ent in entities:
            claim_count = conn.execute(
                "SELECT COUNT(*) AS c FROM claims WHERE subject_id = ?",
                (ent["id"],),
            ).fetchone()["c"]
            rel_count = conn.execute(
                "SELECT COUNT(*) AS c FROM relationships WHERE subject_id = ? OR object_id = ?",
                (ent["id"], ent["id"]),
            ).fetchone()["c"]
            typer.echo(
                f"  [{ent['type']}] {ent['name']}: {claim_count} claims, {rel_count} relationships"
            )
    finally:
        conn.close()


@app.command("stale")
def stale_cmd(
    threshold: float = typer.Option(0.3, "--threshold", help="Confidence threshold"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Show beliefs below confidence threshold."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        stale = get_stale_beliefs(conn, threshold)
        if not stale:
            typer.echo("No stale beliefs found.")
            return

        typer.echo(f"Stale beliefs (confidence < {threshold}):")
        for item in stale:
            typer.echo(
                f"  [{item['type']}] {item['subject_name']} "
                f"{item['predicate']} {item['object']} "
                f"(conf={item['effective_confidence']:.2f}, "
                f"{item['days_since_confirmed']:.0f}d old)"
            )
    finally:
        conn.close()


@app.command("contradictions")
def contradictions_cmd(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Find contradictory claims."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        all_results = find_all_contradictions(conn)
        if not all_results:
            typer.echo("No contradictions found.")
            return

        totals = count_by_predicate(all_results)
        typer.echo("Uncapped totals: " + ", ".join(f"{p}={n}" for p, n in totals.items()))
        results = all_results[:MAX_CONTRADICTIONS]
        typer.echo(f"Found {len(results)} contradiction(s):")
        for item in results:
            tag = "" if item["relation"] == "conflict" else f" [{item['relation']}]"
            typer.echo(
                f"  {item['subject']} {item['predicate']}{tag}:\n"
                f"    A: {item['object_1']} (conf={item['confidence_1']:.2f})\n"
                f"    B: {item['object_2']} (conf={item['confidence_2']:.2f})"
            )
    finally:
        conn.close()


@app.command("relationships")
def relationships_cmd(
    top: int = typer.Option(20, "--top", help="Number of relationships to show"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Show relationship map."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        rels = get_relationship_map(conn, top_n=top)
        if not rels:
            typer.echo("No relationships found.")
            return

        typer.echo(f"{'Name':<25} {'Trust':<7} {'Activity':<15} {'Msgs/wk':<9} {'Last'}")
        typer.echo("─" * 70)
        for r in rels:
            days = f"{r['days_since_last']:.0f}d ago" if r["days_since_last"] else "never"
            typer.echo(
                f"  {r['name']:<23} {r['trust_level']:<7.2f} "
                f"{r['activity_status']:<15} {r['avg_per_week']:<9.1f} {days}"
            )
    finally:
        conn.close()


@autonomy_app.command("status")
def autonomy_status(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Show autonomy level and stats per domain."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        typer.echo(f"{'Domain':<10} {'Level':<8} {'Description':<40} {'Frozen':<8} {'Advance'}")
        typer.echo("─" * 90)
        for domain in DOMAINS:
            level = current_level(conn, domain)
            desc = level_description(level)
            frozen = is_frozen(conn, domain)
            can, reason = can_advance(conn, level, domain)
            advance = f"Ready: {reason}" if can else reason
            typer.echo(
                f"  {domain:<8} {level:<8} {desc:<40} {'yes' if frozen else 'no':<8} {advance}"
            )
    finally:
        conn.close()


@autonomy_app.command("pending")
def autonomy_pending(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """List proposed actions awaiting approval."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        pending = list_pending(conn)
        if not pending:
            typer.echo("No pending actions.")
            return
        for item in pending:
            typer.echo(
                f"  [{item['id'][:8]}] {item['action_type']} "
                f"(conf={item['confidence']:.2f}, level={item['autonomy_level']})"
            )
    finally:
        conn.close()


@autonomy_app.command("set-level")
def autonomy_set_level(
    level: int = typer.Argument(..., help="Level to set (0-6)"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Manually set autonomy level."""
    if level < 0 or level > 6:
        typer.echo("Level must be 0-6", err=True)
        raise typer.Exit(1)

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        set_level(conn, level)
        typer.echo(f"Set autonomy level to {level} — {level_description(level)}")
    finally:
        conn.close()


@autonomy_app.command("anti-patterns")
def autonomy_anti_patterns(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """List stored anti-patterns."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        patterns = get_anti_patterns(conn)
        if not patterns:
            typer.echo("No anti-patterns stored.")
            return
        for p in patterns:
            kw = ", ".join(p["text_keywords"]) if p["text_keywords"] else "none"
            typer.echo(
                f"  [{p['id'][:8]}] {p['pattern_type']} "
                f"(from level {p['from_level']}): "
                f"keywords=[{kw}] "
                f"wrong={p['wrong_action']} correct={p['correct_action']}"
            )
    finally:
        conn.close()


@autonomy_app.command("clear-pattern")
def autonomy_clear_pattern(
    pattern_id: str = typer.Argument(..., help="Anti-pattern ID to remove"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Remove an anti-pattern."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if clear_anti_pattern(conn, pattern_id):
            typer.echo(f"Removed anti-pattern [{pattern_id[:8]}]")
        else:
            typer.echo(f"No anti-pattern found matching '{pattern_id}'", err=True)
            raise typer.Exit(1)
    finally:
        conn.close()


@autonomy_app.command("evaluate")
def autonomy_evaluate(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without changing state"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Evaluate one step of the autonomy ladder."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if dry_run:
            level = current_level(conn)
            should_demote, reason, _items = check_demotion(conn, level)
            if should_demote:
                typer.echo(f"Would demote: level {level} → {level - 1} ({reason})")
                return
            can, reason = can_advance(conn, level)
            if can:
                typer.echo(f"Would advance: level {level} → {level + 1} ({reason})")
                return
            typer.echo(f"No change (level {level}): {reason}")
        else:
            result = evaluate_autonomy(conn)
            if result:
                typer.echo(
                    f"Level {result['from']} → {result['to']} "
                    f"({result['direction']}): {result['reason']}"
                )
            else:
                level = current_level(conn)
                typer.echo(f"No change (level {level})")
    finally:
        conn.close()


@app.command("approve")
def approve_cmd(
    action_id: str = typer.Argument(..., help="Action ID to approve"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Approve a proposed action."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if approve_action(conn, action_id):
            typer.echo(f"Approved [{action_id[:8]}]")
        else:
            typer.echo(f"No pending action found matching '{action_id}'", err=True)
            raise typer.Exit(1)
    finally:
        conn.close()


@app.command("reject")
def reject_cmd(
    action_id: str = typer.Argument(..., help="Action ID to reject"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Reject a proposed action (freezes advancement)."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if reject_action(conn, action_id):
            typer.echo(f"Rejected [{action_id[:8]}]. Advancement frozen for 7 days.")
        else:
            typer.echo(f"No pending action found matching '{action_id}'", err=True)
            raise typer.Exit(1)
    finally:
        conn.close()


@entity_app.command("merge")
def entity_merge_cmd(
    keep: str = typer.Argument(..., help="Entity ID to keep"),
    drop: str = typer.Argument(..., help="Entity ID to merge into keep and delete"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing"),
    unproven: bool = typer.Option(
        False,
        "--unproven",
        help="Merge although the records share no full directory name, email address or Slack ID",
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Merge entity DROP into KEEP, rewiring all references."""
    from patina.maintenance import backup_store, check_merge, merge_entities

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        keep_rows = conn.execute(
            "SELECT id, name FROM entities WHERE id LIKE ?",
            (keep + "%",),
        ).fetchall()
        drop_rows = conn.execute(
            "SELECT id, name FROM entities WHERE id LIKE ?",
            (drop + "%",),
        ).fetchall()

        if not keep_rows:
            typer.echo(f"No entity found matching '{keep}'", err=True)
            raise typer.Exit(1)
        if len(keep_rows) > 1:
            matches = ", ".join(f"{r['id']} ({r['name']})" for r in keep_rows)
            typer.echo(
                f"Ambiguous keep ID '{keep}' matches {len(keep_rows)} entities: {matches}",
                err=True,
            )
            raise typer.Exit(1)
        if not drop_rows:
            typer.echo(f"No entity found matching '{drop}'", err=True)
            raise typer.Exit(1)
        if len(drop_rows) > 1:
            matches = ", ".join(f"{r['id']} ({r['name']})" for r in drop_rows)
            typer.echo(
                f"Ambiguous drop ID '{drop}' matches {len(drop_rows)} entities: {matches}",
                err=True,
            )
            raise typer.Exit(1)

        keep_row = keep_rows[0]
        drop_row = drop_rows[0]

        check = check_merge(conn, keep_row["id"], drop_row["id"])
        if check["refused"]:
            typer.echo(f"Refused: {check['refused']}. Nothing was changed.", err=True)
            raise typer.Exit(1)
        if check["shared"]:
            typer.echo(f"Shared: {', '.join(check['shared'])}")
        else:
            typer.echo("No shared identifier: nothing proves that both are the same person.")
            if not unproven:
                typer.echo("If you know that they are, add --unproven to merge them.")
                if not dry_run:
                    typer.echo("Nothing was changed.", err=True)
                    raise typer.Exit(1)

        if not dry_run:
            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")

        result = merge_entities(conn, keep_row["id"], drop_row["id"], dry_run=dry_run)

        mode = "Would merge" if dry_run else "Merged"
        if dry_run and not check["shared"] and not unproven:
            mode = "Would merge, only with --unproven,"
        typer.echo(f"{mode} '{result['drop_name']}' into '{result['keep_name']}'")
        typer.echo(f"  Observations: {result['observations_moved']}")
        typer.echo(f"  Claims: {result['claims_moved']}")
        typer.echo(f"  Relationships: {result['relationships_moved']}")
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    finally:
        conn.close()


@entity_app.command("dedup")
def entity_dedup_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Execute merges (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Deduplicate entities by normalized name."""
    from patina.maintenance import backup_store, dedup_entities

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if confirm:
            from patina.maintenance import store_snapshot_token

            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")
            token = store_snapshot_token(conn)
        else:
            token = None

        result = dedup_entities(conn, dry_run=not confirm, snapshot_token=token)

        needs_review = result.get("needs_review", [])

        if result["groups"] == 0 and not needs_review:
            typer.echo("No duplicate entities found.")
            return

        mode = "Dedup" if confirm else "Dry run"
        typer.echo(f"{mode}: {result['groups']} group(s), {result['entities_merged']} merge(s)")
        for merge in result["merges"]:
            match = merge.get("match_identifier", "")
            suffix = f" (match: {match})" if match else ""
            if merge.get("shape"):
                suffix += f" [shape: {merge['shape']}]"
            typer.echo(f"  '{merge['drop_name']}' -> '{merge['keep_name']}'{suffix}")
        for skip in result.get("skipped", []):
            drop, keep = skip["drop_name"], skip["keep_name"]
            typer.echo(f"  SKIP '{drop}' -> '{keep}' ({skip['reason']})")
        for review in needs_review:
            suffix = f" [shape: {review['shape']}]" if review.get("shape") else ""
            typer.echo(f"  REVIEW '{review['name']}' (needs review: {review['reason']}){suffix}")
        if not confirm and result["entities_merged"] > 0:
            n = result["entities_merged"]
            typer.echo(f"{n} merges proposed — re-run with --confirm to apply")
    finally:
        conn.close()


@entity_app.command("prune")
def entity_prune_cmd(
    non_person: bool = typer.Option(False, "--non-person", help="Remove non-person entities"),
    confirm: bool = typer.Option(
        False, "--confirm", help="Execute pruning (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Prune entities matching filter criteria."""
    from patina.maintenance import backup_store, prune_non_person_entities

    if not non_person:
        typer.echo("Specify a filter: --non-person", err=True)
        raise typer.Exit(1)

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if confirm:
            from patina.maintenance import store_snapshot_token

            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")
            token = store_snapshot_token(conn)
        else:
            token = None

        result = prune_non_person_entities(conn, dry_run=not confirm, snapshot_token=token)

        reasons = {
            "dn_only": "person(s) known only by an Exchange directory name",
            "dn": "person(s) who hold an Exchange directory name",
            "slack_id": "person(s) known by a Slack ID",
            "email": "person(s) known by an email address",
            "sink": "record(s) named by a repair (/O=SINK/...)",
        }
        for known_by, label in reasons.items():
            count = sum(ent["known_by"] == known_by for ent in result["kept"])
            if count:
                typer.echo(f"Kept {count} {label}.")

        if result["pruned"] == 0:
            typer.echo("No non-person entities found.")
            return

        mode = "Pruned" if confirm else "Would prune"
        typer.echo(f"{mode} {result['pruned']} non-person entity(ies):")
        for ent in result["entities"]:
            typer.echo(f"  {ent['name']}")
        if not confirm and result["pruned"] > 0:
            n = result["pruned"]
            typer.echo(f"{n} prune(s) proposed — re-run with --confirm to apply")
    finally:
        conn.close()


@entity_app.command("prune-links")
def entity_prune_links_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview without writing"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Remove Slack link-markup entities (names containing '|')."""
    from patina.maintenance import backup_store, prune_slack_link_entities

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if not dry_run:
            from patina.maintenance import store_snapshot_token

            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")
            token = store_snapshot_token(conn)
        else:
            token = None

        result = prune_slack_link_entities(conn, dry_run=dry_run, snapshot_token=token)

        if result["pruned"] == 0:
            typer.echo("No link-markup entities found.")
            return

        mode = "Would prune" if dry_run else "Pruned"
        typer.echo(f"{mode} {result['pruned']} link-markup entity(ies):")
        for ent in result["entities"]:
            typer.echo(f"  {ent['name']}")
    finally:
        conn.close()


@entity_app.command("rekey-references")
def entity_rekey_references_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Apply changes (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Re-key reference entities whose URLs carry credential query parameters."""
    from patina.maintenance import rekey_credential_references

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        result = rekey_credential_references(conn, confirm=confirm)

        if result["backup"]:
            typer.echo(f"Backup: {result['backup']}")

        if not result["entities"]:
            typer.echo("No credential-bearing reference entities found.")
            return

        mode = "Re-keyed" if confirm else "Would re-key"
        alias_only = (
            f", {result['aliases_sanitized']} aliases only" if result["aliases_sanitized"] else ""
        )
        typer.echo(
            f"{mode} {len(result['entities'])} reference entity(ies)"
            f" ({result['renamed']} renamed, {result['merged']} merged{alias_only}):"
        )
        for ent in result["entities"]:
            typer.echo(
                f"  {ent['old_id'][:8]} -> {ent['new_id'][:8]} ({ent['action']}) {ent['name']}"
            )
        if not confirm:
            n = len(result["entities"])
            typer.echo(f"{n} re-key(s) proposed — re-run with --confirm to apply")
    finally:
        conn.close()


@entity_app.command("retype")
def entity_retype_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Apply changes (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Retype person entities that look like organizations."""
    from patina.maintenance import backup_store, retype_organization_entities

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if confirm:
            from patina.maintenance import store_snapshot_token

            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")
            token = store_snapshot_token(conn)
        else:
            token = None

        result = retype_organization_entities(conn, dry_run=not confirm, snapshot_token=token)

        if result["kept"]:
            typer.echo(f"Could be a surname, left unchanged: {len(result['kept'])} person(s):")
            for ent in result["kept"]:
                typer.echo(f"  {ent['name']}")

        if result["retyped"] == 0:
            typer.echo("No person entities to retype as organization.")
            return

        mode = "Retyped" if confirm else "Would retype"
        typer.echo(f"{mode} {result['retyped']} entity(ies) to organization:")
        for ent in result["entities"]:
            typer.echo(f"  {ent['name']}")
        if not confirm:
            typer.echo(f"{result['retyped']} retype(s) proposed — re-run with --confirm to apply")
    finally:
        conn.close()


def _echo_possibly_same(pairs: Iterable[tuple[str, list[dict]]]) -> None:
    for entity_id, others in pairs:
        for other in others:
            dn_note = "same full DN" if other["shares_full_dn"] else "no shared full DN"
            typer.echo(f"  {entity_id} and {other['id']} ({dn_note})")


@entity_app.command("fix-senders")
def entity_fix_senders_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Apply changes (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Merge or retype junk sender entities (cut-off DNs and automated email addresses)."""
    from patina.maintenance import backup_store, fix_junk_senders

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if confirm:
            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")

        result = fix_junk_senders(conn, dry_run=not confirm)

        merged = result["merged"]
        retyped = result["retyped"]

        if result["cut_off"]:
            typer.echo(
                f"Cut-off directory name, left unchanged: {len(result['cut_off'])} person(s). "
                "Use 'patina entity repair-dn-names'."
            )
        if result["split_needed"]:
            typer.echo(
                "Several people in one record, left unchanged: "
                f"{len(result['split_needed'])} entity(ies)."
            )
        if result["possibly_same"]:
            typer.echo(
                f"Possibly the same person, not merged: {len(result['possibly_same'])} "
                "person(s) whose short name or other details another entity holds:"
            )
            _echo_possibly_same((p["id"], p["others"]) for p in result["possibly_same"])
        if result["email_only"]:
            typer.echo(
                "Known only by an email address, left unchanged: "
                f"{len(result['email_only'])} person(s):"
            )
            for person in result["email_only"]:
                typer.echo(f"  {person['name']}")

        if not merged and not retyped:
            typer.echo("No junk sender entities found.")
            return

        mode = "Applied" if confirm else "Would apply"

        if merged:
            typer.echo(f"{mode} {len(merged)} merge(s):")
            for m in merged:
                typer.echo(f"  {m['junk_name']} → {m['target_name']}")

        if retyped:
            typer.echo(f"{mode} {len(retyped)} retype(s):")
            for r in retyped:
                typer.echo(f"  {r['name']} → reference")

        if not confirm and (merged or retyped):
            n = len(merged) + len(retyped)
            typer.echo(f"{n} fix(es) proposed — re-run with --confirm to apply")
    finally:
        conn.close()


@entity_app.command("clean-slack-aliases")
def entity_clean_slack_aliases_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Apply changes (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Remove slack: aliases that are not valid Slack IDs."""
    from patina.maintenance import backup_store, clean_bogus_slack_aliases

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if confirm:
            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")

        result = clean_bogus_slack_aliases(conn, dry_run=not confirm)

        if result["cleaned"] == 0:
            typer.echo("No bogus slack: aliases found.")
            return

        mode = "Removed" if confirm else "Would remove"
        typer.echo(f"{mode} bogus slack: alias(es) from {result['cleaned']} entity(ies):")
        for ent in result["entities"]:
            for alias in ent["removed"]:
                typer.echo(f"  {ent['name']}: {alias}")
        if not confirm:
            typer.echo(f"{result['cleaned']} entity(ies) affected — re-run with --confirm to apply")
    finally:
        conn.close()


@entity_app.command("repair-multi-identity")
def entity_repair_multi_identity_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Apply changes (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Repair multi-identity entities retaining a member handle or name."""
    from patina.maintenance import backup_store, repair_multi_identity_names

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if confirm:
            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")

        result = repair_multi_identity_names(conn, dry_run=not confirm)

        for skip in result["skipped"]:
            typer.echo(
                f"  Skipped {skip['id'][:8]} '{skip['name']}' ({skip['reason']}):"
                f" {', '.join(skip['foreign_ids'])}"
            )

        sink_handles = result["sink_handles"]
        if result["repaired"] == 0 and sink_handles["stripped"] == 0:
            typer.echo("No multi-identity entities need name repair.")
            return

        if result["repaired"]:
            mode = "Repaired" if confirm else "Would repair"
            typer.echo(f"{mode} {result['repaired']} multi-identity entity(ies):")
            for ent in result["entities"]:
                stripped = ", ".join(ent["stripped_aliases"]) or "(none)"
                typer.echo(
                    f"  {ent['id'][:8]}: '{ent['old_name']}' -> '{ent['new_name']}'"
                    f" (stripped aliases: {stripped})"
                )

        # Sink-handle strips run in the same call (#563)
        if sink_handles["stripped"]:
            mode = "Stripped" if confirm else "Would strip"
            typer.echo(
                f"{mode} {sink_handles['stripped']} handle alias(es) from multi-identity sinks:"
            )
            for ent in sink_handles["entities"]:
                for alias in ent["removed"]:
                    typer.echo(f"  {ent['id'][:8]} '{ent['name']}': {alias}")

        if not confirm:
            total = result["repaired"] + sink_handles["stripped"]
            typer.echo(f"{total} repair(s) proposed — re-run with --confirm to apply")
    finally:
        conn.close()


@entity_app.command("repair-sink-handles")
def entity_repair_sink_handles_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Apply changes (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Strip member handle aliases left on multi-identity sinks."""
    from patina.maintenance import backup_store, repair_sink_handle_aliases

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if confirm:
            backup_path = backup_store(db_path)
            typer.echo(f"Backup: {backup_path}")

        result = repair_sink_handle_aliases(conn, dry_run=not confirm)

        if result["stripped"] == 0:
            typer.echo("No sink handle aliases need stripping.")
            return

        mode = "Stripped" if confirm else "Would strip"
        typer.echo(f"{mode} {result['stripped']} handle alias(es) from multi-identity sinks:")
        for ent in result["entities"]:
            for alias in ent["removed"]:
                typer.echo(f"  {ent['id'][:8]} '{ent['name']}': {alias}")
        if not confirm:
            typer.echo(f"{result['stripped']} strip(s) proposed — re-run with --confirm to apply")
    finally:
        conn.close()


@entity_app.command("repair-dn-names")
def entity_repair_dn_names_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Apply changes (preview only without this flag)"
    ),
    restore: Path | None = typer.Option(
        None, "--restore", help="Return the store to this backup, discarding later changes"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Repair names and aliases that are cut-off Exchange DNs, and names that are ID fragments."""
    import sqlite3

    from patina.graph import dn_key
    from patina.maintenance import InvalidBackupError, repair_dn_names, restore_store
    from patina.store import connect_readonly

    if confirm and restore is not None:
        typer.echo("Use either --confirm or --restore, not both.", err=True)
        raise typer.Exit(1)

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    if restore is not None:
        try:
            restore_store(db_path, restore)
        except (FileNotFoundError, InvalidBackupError, sqlite3.Error) as e:
            typer.echo(f"Restore failed, store unchanged: {e}", err=True)
            raise typer.Exit(1)
        typer.echo(f"Restored {db_path} from {restore}")
        return

    try:
        # The preview must not even fold a pending -wal into the store file.
        conn = connect(db_path) if confirm else connect_readonly(db_path)
        try:
            result = repair_dn_names(conn, confirm=confirm)
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as e:
        typer.echo(f"Repair failed, store unchanged: {e}", err=True)
        raise typer.Exit(1)

    repairs, review = result["repairs"], result["review"]
    if result["backup"]:
        typer.echo(f"Backup: {result['backup']}")

    if repairs:
        mode = "Repaired" if confirm else "Would repair"
        typer.echo(f"{mode} {len(repairs)} entity(ies):")
        for ent in repairs:
            kept = " (unchanged)" if ent["new_name"] == ent["old_name"] else ""
            typer.echo(f"  {ent['id']}")
            typer.echo(f"    old name: {ent['old_name']}")
            typer.echo(f"    new name: {ent['new_name']}{kept}")
            for alias in ent["removed_aliases"]:
                typer.echo(f"    remove alias: {alias}")
        full_dn_names = sum(dn_key(ent["new_name"]) is not None for ent in repairs)
        typer.echo(f"Full DN as the name: {full_dn_names} of {len(repairs)}")
    else:
        typer.echo("Nothing to repair.")

    shared = [ent for ent in repairs if ent["also_held_by"]]
    if shared:
        typer.echo(
            f"Possibly the same person, not merged: {len(shared)} repaired entity(ies) "
            "whose new name another entity holds:"
        )
        _echo_possibly_same((ent["id"], ent["also_held_by"]) for ent in shared)

    if review:
        typer.echo(f"Manual review, left unchanged: {len(review)} entity(ies):")
        for ent in review:
            typer.echo(f"  {ent['id']} ({ent['reason']})")
            typer.echo(f"    name: {ent['name']}")
            for dn in ent["dns"]:
                typer.echo(f"    full DN: {dn}")
            for alias in ent["cut_off_aliases"]:
                typer.echo(f"    cut-off alias: {alias}")

    if repairs and not confirm:
        typer.echo(f"{len(repairs)} repair(s) proposed — re-run with --confirm to apply")


@entity_app.command("split")
def entity_split_cmd(
    entity: str = typer.Argument(..., help="ID of the record that mixes several people"),
    confirm: bool = typer.Option(
        False, "--confirm", help="Apply changes (preview only without this flag)"
    ),
    include_guessed: bool = typer.Option(
        False,
        "--include-guessed",
        help="Also move messages whose sender is only guessed from their channel",
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Give the messages of a record that mixes several people to the people they belong to."""
    import sqlite3

    from patina.maintenance import is_mixed_record, split_dn_sink
    from patina.store import connect_readonly

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    try:
        conn = connect(db_path) if confirm else connect_readonly(db_path)
        try:
            ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM entities WHERE substr(id, 1, ?) = ? ORDER BY id",
                    (len(entity), entity),
                )
            ]
            if entity in ids:
                ids = [entity]
            if len(ids) != 1:
                reason = f"matches {len(ids)} entities" if ids else "matches no entity"
                typer.echo(f"'{entity}' {reason}. Give the full ID.", err=True)
                raise typer.Exit(1)
            if not is_mixed_record(conn, ids[0]):
                typer.echo(
                    f"'{ids[0]}' holds one person's identifiers. There is nothing to split.",
                    err=True,
                )
                raise typer.Exit(1)
            result = split_dn_sink(
                conn, ids[0], dry_run=not confirm, include_guessed=include_guessed
            )
        finally:
            conn.close()
    except (OSError, sqlite3.Error) as e:
        typer.echo(f"Split failed, store unchanged: {e}", err=True)
        raise typer.Exit(1)

    proofs = {
        "dn": "same full directory name",
        "email": "same email address",
        "slack_id": "same Slack ID",
    }
    if result.get("backup"):
        typer.echo(f"Backup: {result['backup']}")
    moved = result["routable_observations"]
    typer.echo(f"{'Moved' if confirm else 'Would move'} {moved} message(s):")
    for kind, label in proofs.items():
        typer.echo(f"  {label}: {result['by_proof'][kind]}")
    guessed = result["guessed_observations"]
    if include_guessed:
        typer.echo(f"  guessed from the channel: {guessed}")

    staying = sum(result["unroutable_by_source"].values())
    typer.echo(f"Not moved: {staying} message(s) without proof")
    if guessed and not include_guessed:
        typer.echo(f"  could be guessed from the channel (--include-guessed): {guessed}")

    typer.echo(f"  of unknown senders: {result['unidentified_observations']}")

    routes = result["routes"]
    owned = [r for r in routes if r["target_id"]]
    typer.echo(f"Directory names with a proven owner: {len(owned)} of {len(routes)}")
    for r in owned:
        typer.echo(f"  {r['dn']}")
        typer.echo(
            f"    owner: {r['target_name']} ({r['target_id']}, {proofs[r['proof']]}, "
            f"{r['observations']} message(s))"
        )

    if result["kept_as_markers"]:
        typer.echo(
            f"Also kept on the record: {len(result['kept_as_markers'])} of these, "
            "so that it still counts as several people"
        )

    if result["possibly_same"]:
        typer.echo(
            f"Possibly the same person, not moved: {len(result['possibly_same'])} name(s) "
            "that others hold only in part:"
        )
        for item in result["possibly_same"]:
            typer.echo(f"  {item['name']}")
            for other in item["others"]:
                typer.echo(f"    {other['id']} ({other['name']})")

    if not result["changed"]:
        typer.echo("Nothing to split.")
    elif not confirm:
        typer.echo("Re-run with --confirm to apply")


@entity_app.command("list")
def entity_list_cmd(
    entity_type: str = typer.Option(
        "all", "--type", help="Filter: person, topic, reference, organization, or all"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """List all entities."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if entity_type == "all":
            rows = conn.execute(
                "SELECT id, type, name FROM entities ORDER BY type, name"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, type, name FROM entities WHERE type = ? ORDER BY name",
                (entity_type,),
            ).fetchall()

        if not rows:
            typer.echo("No entities found.")
            return

        for r in rows:
            typer.echo(f"  [{r['type']}] {r['id'][:8]} {r['name']}")
    finally:
        conn.close()


@entity_app.command("resolve-names")
def entity_resolve_names_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Execute resolution (preview only without this flag)"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Resolve entities still named by a raw Slack ID."""
    import json

    from patina.maintenance import find_id_named_entities

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        id_named = find_id_named_entities(conn)
        if not id_named:
            typer.echo("No ID-named entities found.")
            return

        if not confirm:
            typer.echo(f"Found {len(id_named)} entity(ies) named by raw Slack ID:")
            for ent in id_named:
                typer.echo(f"  {ent['id'][:8]} {ent['name']}")
            typer.echo(f"{len(id_named)} entity(ies) to resolve — re-run with --confirm to apply")
            return

        from patina.extraction import extract_sender_entity
        from patina.graph import resolve_entity_id
        from patina.graph import upsert_entity as do_upsert
        from patina.ingest import _load_adapters
        from patina.maintenance import backup_store, merge_entities

        backup_path = backup_store(db_path)
        typer.echo(f"Backup: {backup_path}")

        adapters = _load_adapters(home)
        slack_adapter = None
        for _name, port in adapters:
            if hasattr(port, "_resolve_user_name"):
                slack_adapter = port
                break

        if not slack_adapter:
            typer.echo(
                "No Slack adapter configured. Add one to config.yaml first.",
                err=True,
            )
            for _, port in adapters:
                if hasattr(port, "close"):
                    try:
                        port.close()
                    except Exception:
                        pass
            raise typer.Exit(1)

        try:
            renamed = 0
            merged = 0
            failed = 0
            for ent in id_named:
                name = slack_adapter._resolve_user_name(ent["name"])
                if not name:
                    failed += 1
                    typer.echo(f"  {ent['name']}: lookup failed")
                    continue

                entity = extract_sender_entity(ent["name"], name, source_family="slack")
                entity.id = ent["id"]

                target_id = resolve_entity_id(conn, entity.name, entity.aliases)
                if target_id and target_id != ent["id"]:
                    merge_entities(conn, keep_id=target_id, drop_id=ent["id"])
                    existing = conn.execute(
                        "SELECT aliases FROM entities WHERE id = ?", (target_id,)
                    ).fetchone()
                    existing_aliases = json.loads(existing["aliases"] or "[]")
                    final_aliases = list(set(existing_aliases + entity.aliases))
                    conn.execute(
                        "UPDATE entities SET aliases = ? WHERE id = ?",
                        (json.dumps(final_aliases), target_id),
                    )
                    conn.commit()
                    merged += 1
                    typer.echo(f"  {ent['name']} -> {name} (merged into {target_id[:8]})")
                else:
                    do_upsert(conn, entity)
                    renamed += 1
                    typer.echo(f"  {ent['name']} -> {name}")
            typer.echo(f"Renamed {renamed}, merged {merged}, failed {failed} of {len(id_named)}.")
        finally:
            for _, port in adapters:
                if hasattr(port, "close"):
                    try:
                        port.close()
                    except Exception:
                        pass
    finally:
        conn.close()


@entity_app.command("cleanup")
def entity_cleanup_cmd(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview dangling counts without writing"
    ),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Remove claims and relationships referencing deleted entities."""
    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    conn = connect(db_path)
    try:
        if dry_run:
            result = find_dangling_references(conn)
            if not result:
                typer.echo("No dangling references found.")
            else:
                parts = []
                if result.get("claims"):
                    parts.append(f"{result['claims']} claim(s)")
                if result.get("relationships"):
                    parts.append(f"{result['relationships']} relationship(s)")
                if result.get("senders"):
                    parts.append(f"{result['senders']} sender ref(s)")
                if result.get("style_exemplars"):
                    parts.append(f"{result['style_exemplars']} style exemplar(s)")
                typer.echo(f"Would fix: {', '.join(parts)}.")
        else:
            result = delete_dangling_references(conn)
            total = sum(result.values())
            if total == 0:
                typer.echo("No dangling references found.")
            else:
                parts = []
                if result["claims"]:
                    parts.append(f"{result['claims']} dangling claim(s)")
                if result["relationships"]:
                    parts.append(f"{result['relationships']} dangling relationship(s)")
                if result["senders"]:
                    parts.append(f"{result['senders']} dangling sender ref(s)")
                if result["style_exemplars"]:
                    parts.append(f"{result['style_exemplars']} dangling style exemplar(s)")
                typer.echo(f"Removed {', '.join(parts)}.")
    finally:
        conn.close()


def _load_outlook_refetch_adapter(home: Path | None) -> object | None:
    """Build the configured Outlook MCP email adapter for read-only re-fetch, or None."""
    import yaml

    from patina.ingest import _make_mcp_adapter

    config_path = get_db_path(home).parent / "config.yaml"
    if not config_path.exists():
        return None
    with open(config_path) as f:
        config = yaml.safe_load(f) or {}
    for adapter_cfg in config.get("adapters", {}).get("email", []):
        if adapter_cfg.get("provider") == "outlook_mcp":
            return _make_mcp_adapter("outlook_mcp", adapter_cfg)
    return None


def _format_obs_ts(ts: float | None) -> str | None:
    if ts is None:
        return None
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


def _meeting_selection_report(selection) -> dict:
    und = selection.undetermined
    return {
        "total_count": selection.total_count,
        "selected_count": selection.selected_count,
        "earliest": _format_obs_ts(selection.earliest),
        "latest": _format_obs_ts(selection.latest),
        "processed": selection.processed_count,
        "unprocessed": selection.unprocessed_count,
        "selected": [
            {
                "observation_id": s.observation_id,
                "date": _format_obs_ts(s.timestamp),
                "item_classes": s.item_classes,
                "citing_claims": s.citing_claims,
            }
            for s in selection.selected
        ],
        "total_citations": selection.total_citations,
        "unknown_provenance": selection.unknown_provenance,
        "unknown_provenance_claims": selection.unknown_provenance_claims,
        "unknown_provenance_relationships": selection.unknown_provenance_relationships,
        "undetermined": {
            "count": und.count,
            "earliest": _format_obs_ts(und.earliest),
            "latest": _format_obs_ts(und.latest),
            "reasons": dict(und.reasons),
            "zero_timestamp": und.zero_timestamp,
        },
        "not_meeting": selection.not_meeting_count,
        "calendar_out_of_scope": selection.calendar_out_of_scope_count,
    }


@app.command("cleanup-meeting-obs")
def cleanup_meeting_obs_cmd(
    confirm: bool = typer.Option(
        False, "--confirm", help="Delete selected rows (read-only dry run without this flag)"
    ),
    accept_unknown_provenance: bool = typer.Option(
        False,
        "--accept-unknown-provenance",
        help="With --confirm, delete even though unknown-provenance claims exist",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print one machine-readable JSON object"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Find (and with --confirm, remove) outlook_mcp_email meeting observations."""
    import json

    from patina.cleanup_meeting_obs import (
        SOURCE,
        RemovalRefused,
        UnknownProvenanceRefused,
        remove_meeting_observations,
        select_meeting_observations,
    )

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    try:
        adapter = _load_outlook_refetch_adapter(home)
    except Exception as exc:
        typer.echo(f"Outlook re-fetch unavailable ({exc}); stored metadata only.", err=True)
        adapter = None
    try:
        selection = select_meeting_observations(db_path, adapter)
    finally:
        if hasattr(adapter, "close"):
            try:
                adapter.close()
            except Exception:
                pass

    report = _meeting_selection_report(selection)

    if not as_json:
        typer.echo(f"Total {SOURCE} rows: {report['total_count']}")
        typer.echo(f"Selected: {report['selected_count']} meeting observation(s)")
        if report["selected_count"]:
            typer.echo(f"  Earliest: {report['earliest']}")
            typer.echo(f"  Latest: {report['latest']}")
        typer.echo(f"  Processed: {report['processed']}  Unprocessed: {report['unprocessed']}")
        for row in report["selected"]:
            typer.echo(
                f"  {row['observation_id']}  {row['date']}  {', '.join(row['item_classes'])}"
                f"  citing claims: {row['citing_claims']}"
            )
        typer.echo(f"Total citing claims: {report['total_citations']}")
        und = report["undetermined"]
        und_range = f" ({und['earliest']} to {und['latest']})" if und["earliest"] else ""
        typer.echo(f"Undetermined (not selected): {und['count']}{und_range}")
        if und["count"]:
            for reason, count in und["reasons"].items():
                typer.echo(f"  {reason}: {count}")
            typer.echo(f"  zero_timestamp: {und['zero_timestamp']}")
        typer.echo(f"Not meeting: {report['not_meeting']}")
        typer.echo(f"Calendar, out of scope: {report['calendar_out_of_scope']}")
        typer.echo("Unknown provenance (cite no existing observation):")
        typer.echo(f"  claims: {report['unknown_provenance_claims']}")
        typer.echo(f"  relationships: {report['unknown_provenance_relationships']}")
        unknown = report["unknown_provenance"]
        typer.echo(
            f"selected {report['selected_count']}; {report['total_citations']} known citing;"
            f" {unknown} unknown{', cannot rule out' if unknown else ''}"
        )

    if not confirm:
        if as_json:
            typer.echo(json.dumps(report))
        elif report["selected_count"]:
            flag = " --accept-unknown-provenance" if report["unknown_provenance"] else ""
            typer.echo(f"Dry run — re-run with --confirm{flag} to delete the selected rows")
        return

    try:
        result = remove_meeting_observations(
            db_path, selection, accept_unknown_provenance=accept_unknown_provenance
        )
    except RemovalRefused as exc:
        if as_json:
            report["refused"] = [r.observation_id for r in exc.rows]
            typer.echo(json.dumps(report))
        else:
            typer.echo(f"Refusing to delete: {len(exc.rows)} selected row(s) have citing claims:")
            for row in exc.rows:
                typer.echo(f"  {row.observation_id}  citing claims: {row.citing_claims}")
            typer.echo("No changes made.")
        raise typer.Exit(1) from None
    except UnknownProvenanceRefused as exc:
        if as_json:
            report["refused"] = [r.observation_id for r in selection.selected]
            report["refused_unknown_provenance"] = exc.unknown
            typer.echo(json.dumps(report))
        else:
            typer.echo(
                f"Refusing to delete: {exc.unknown} claim(s) and relationship(s) have unknown"
                " provenance, so citing claims cannot be ruled out."
            )
            typer.echo("Re-run with --confirm --accept-unknown-provenance to delete anyway.")
            typer.echo("No changes made.")
        raise typer.Exit(1) from None

    backup = str(result.backup_path) if result.backup_path else None
    if as_json:
        report["removal"] = {
            "backup_path": backup,
            "deleted": result.deleted,
            "before_count": result.before_count,
            "after_count": result.after_count,
            "unknown_provenance_accepted": result.unknown_provenance,
        }
        typer.echo(json.dumps(report))
        return
    if backup:
        typer.echo(f"Backup: {backup}")
    if result.unknown_provenance:
        typer.echo(
            f"Accepted unknown provenance: {result.unknown_provenance} claim(s) and"
            " relationship(s) cannot be ruled out"
        )
    typer.echo(f"Deleted {result.deleted} observation(s)")
    typer.echo(f"outlook_mcp_email observations: {result.before_count} -> {result.after_count}")


@app.command("backfill-decisions")
def backfill_decisions_cmd(
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview count without writing"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Backfill decisions from historical reactions by the owner."""
    from patina.backfill import run_backfill

    result = run_backfill(home=home, dry_run=dry_run)

    if result.get("error") == "no_owner_ids":
        typer.echo(
            "No owner user IDs configured. Set owner.user_ids in config.yaml first.",
            err=True,
        )
        raise typer.Exit(1)

    mode = "Dry run" if dry_run else "Backfill"
    typer.echo(f"{mode} complete.")
    typer.echo(f"  Observations with reactions: {result['scanned']}")
    typer.echo(f"  Decisions inserted: {result['inserted']}")
    typer.echo(f"  Already had decision: {result['skipped']}")


connect_app = typer.Typer(help="Connect live data sources.")
app.add_typer(connect_app, name="connect")


def _ensure_config(home: Path | None) -> Path:
    import yaml

    config_dir = home or (Path.home() / ".patina")
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "config.yaml"
    if not config_path.exists():
        config_path.write_text(yaml.dump({"adapters": {"chat": [], "email": []}}))
    return config_path


@connect_app.command("slack")
def connect_slack(
    token: str = typer.Option(..., "--token", help="Slack bot or user token"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Connect a Slack workspace."""
    import yaml

    config_path = _ensure_config(home)
    with open(config_path) as f:
        config = yaml.safe_load(f) or {}

    adapters = config.setdefault("adapters", {})
    chat_list = adapters.setdefault("chat", [])

    for existing in chat_list:
        if existing.get("provider") == "slack":
            existing["token"] = token
            break
    else:
        chat_list.append({"provider": "slack", "token": token})

    with open(config_path, "w") as f:
        yaml.dump(config, f)

    typer.echo(f"Slack connected. Token saved to {config_path}")


@connect_app.command("email")
def connect_email(
    host: str = typer.Option(..., "--host", help="IMAP host"),
    port: int = typer.Option(993, "--port", help="IMAP port"),
    username: str = typer.Option(..., "--username", help="Email username"),
    password: str = typer.Option(..., "--password", help="Email password"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Connect an email account via IMAP."""
    import yaml

    config_path = _ensure_config(home)
    with open(config_path) as f:
        config = yaml.safe_load(f) or {}

    adapters = config.setdefault("adapters", {})
    email_list = adapters.setdefault("email", [])

    email_list.append(
        {
            "provider": "imap",
            "host": host,
            "port": port,
            "username": username,
            "password": password,
            "use_ssl": True,
        }
    )

    with open(config_path, "w") as f:
        yaml.dump(config, f)

    typer.echo(f"Email connected. Settings saved to {config_path}")


@heartbeat_app.command("once")
def heartbeat_once_cmd(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Run all heartbeat tasks once and exit."""
    from patina.scheduler import heartbeat_once

    result = heartbeat_once(home=home)
    typer.echo(f"Heartbeat complete. Tasks run: {', '.join(result['tasks_run'])}")
    if result.get("ingest"):
        i = result["ingest"]
        np = i.get("non_person_skipped", 0)
        np_msg = f", {np} non-person skipped" if np else ""
        typer.echo(
            f"  Ingest: {i['messages_inserted']} new, {i['messages_skipped']} skipped{np_msg}"
        )
    if result.get("decay"):
        typer.echo(f"  Decay: {result['decay']['stale_count']} beliefs below threshold")
    if result.get("escalation"):
        typer.echo(f"  Escalation: {result['escalation']['shifts']} urgency shifts detected")
    if result.get("autonomy"):
        a = result["autonomy"]
        typer.echo(f"  Autonomy: level {a['from']} → {a['to']} ({a['direction']}): {a['reason']}")
    if result["errors"]:
        for err in result["errors"]:
            typer.echo(f"  Error: {err}", err=True)


@heartbeat_app.command("start")
def heartbeat_start_cmd(
    interval: int = typer.Option(30, "--interval", help="Minutes between heartbeats"),
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Run heartbeat continuously at configured interval."""
    from patina.scheduler import heartbeat_start

    typer.echo(f"Starting heartbeat (every {interval}m). Press Ctrl+C to stop.")
    heartbeat_start(interval_minutes=interval, home=home)


@owner_app.command("merge")
def owner_merge(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show candidates without modifying"),
) -> None:
    """Fold duplicate self-entities into the canonical owner entity."""
    import json

    from patina.owner import get_owner_entity_id, get_owner_identifiers, normalize_alias

    db_path = get_db_path(home)
    if not db_path.exists():
        typer.echo("Patina not initialized. Run 'patina init' first.", err=True)
        raise typer.Exit(1)

    identifiers = get_owner_identifiers(home)
    if not identifiers:
        typer.echo("No owner identifiers configured. Nothing to merge.")
        return

    conn = connect(db_path)
    try:
        owner_id = get_owner_entity_id(conn)
        if not owner_id:
            typer.echo("No canonical owner entity found (is_owner=1). Nothing to merge.")
            return

        normalized_ids = set()
        for ident in identifiers:
            normalized_ids.add(ident.lower())
            stripped = normalize_alias(ident)
            if stripped != ident:
                normalized_ids.add(stripped.lower())

        all_entities = conn.execute(
            "SELECT id, name, aliases FROM entities WHERE is_owner = 0"
        ).fetchall()

        candidates: list[tuple[str, str, str]] = []  # (entity_id, name, match_reason)
        for ent in all_entities:
            if ent["id"] == owner_id:
                continue
            name = ent["name"]
            if name.lower() in normalized_ids:
                reason = f"name '{name}' matches owner id"
                candidates.append((ent["id"], name, reason))
                continue
            stripped_name = normalize_alias(name)
            if stripped_name.lower() in normalized_ids:
                reason = f"name '{name}' matches owner id (stripped)"
                candidates.append((ent["id"], name, reason))
                continue
            aliases = json.loads(ent["aliases"] or "[]")
            for alias in aliases:
                if alias.lower() in normalized_ids:
                    reason = f"alias '{alias}' matches owner id"
                    candidates.append((ent["id"], name, reason))
                    break
                stripped_alias = normalize_alias(alias)
                if stripped_alias.lower() in normalized_ids:
                    reason = f"alias '{alias}' matches owner id (stripped)"
                    candidates.append((ent["id"], name, reason))
                    break

        if not candidates:
            typer.echo("No duplicate owner entities found. Nothing to merge.")
            return

        name_matches_owner = set()
        for ident in identifiers:
            name_matches_owner.add(ident.lower())
            s = normalize_alias(ident)
            if s != ident:
                name_matches_owner.add(s.lower())

        merge_ids = []
        for ent_id, ent_name, match_reason in candidates:
            obs_count = conn.execute(
                "SELECT COUNT(*) AS c FROM observations WHERE sender_entity_id = ?",
                (ent_id,),
            ).fetchone()["c"]
            claim_count = conn.execute(
                "SELECT COUNT(*) AS c FROM claims WHERE subject_id = ?",
                (ent_id,),
            ).fetchone()["c"]
            rel_count = conn.execute(
                "SELECT COUNT(*) AS c FROM relationships WHERE subject_id = ? OR object_id = ?",
                (ent_id, ent_id),
            ).fetchone()["c"]

            ent_name_norm = normalize_alias(ent_name).lower()
            name_is_owner = (
                ent_name.lower() in name_matches_owner or ent_name_norm in name_matches_owner
            )
            if not name_is_owner and obs_count > 0:
                typer.echo(
                    f"SKIP {ent_id} ({ent_name}): matched by {match_reason} "
                    f"but has {obs_count} sent observation(s) under non-owner identity"
                )
                continue

            if dry_run:
                typer.echo(
                    f"CANDIDATE {ent_id} ({ent_name}): {match_reason} — "
                    f"observations: {obs_count}, claims: {claim_count}, "
                    f"relationships: {rel_count}"
                )
            else:
                merge_ids.append(ent_id)

        if dry_run:
            return

        if not merge_ids:
            typer.echo("No safe candidates to merge after safety checks.")
            return

        observations_moved = 0
        claims_moved = 0
        relationships_moved = 0

        for dup_id in merge_ids:
            cursor = conn.execute(
                "UPDATE observations SET sender_entity_id = ? WHERE sender_entity_id = ?",
                (owner_id, dup_id),
            )
            observations_moved += cursor.rowcount

            dup_claims = conn.execute(
                "SELECT id, predicate, object FROM claims WHERE subject_id = ?",
                (dup_id,),
            ).fetchall()
            for claim in dup_claims:
                existing = conn.execute(
                    "SELECT id FROM claims WHERE subject_id = ? AND predicate = ? AND object = ?",
                    (owner_id, claim["predicate"], claim["object"]),
                ).fetchone()
                if existing:
                    conn.execute("DELETE FROM claims WHERE id = ?", (claim["id"],))
                else:
                    conn.execute(
                        "UPDATE claims SET subject_id = ? WHERE id = ?",
                        (owner_id, claim["id"]),
                    )
                claims_moved += 1

            dup_rels = conn.execute(
                "SELECT id, subject_id, predicate, object_id FROM relationships "
                "WHERE subject_id = ? OR object_id = ?",
                (dup_id, dup_id),
            ).fetchall()
            for rel in dup_rels:
                new_subject = owner_id if rel["subject_id"] == dup_id else rel["subject_id"]
                new_object = owner_id if rel["object_id"] == dup_id else rel["object_id"]
                existing = conn.execute(
                    "SELECT id FROM relationships "
                    "WHERE subject_id = ? AND predicate = ? AND object_id = ?",
                    (new_subject, rel["predicate"], new_object),
                ).fetchone()
                if existing:
                    conn.execute("DELETE FROM relationships WHERE id = ?", (rel["id"],))
                else:
                    conn.execute(
                        "UPDATE relationships SET subject_id = ?, object_id = ? WHERE id = ?",
                        (new_subject, new_object, rel["id"]),
                    )
                relationships_moved += 1

            conn.execute("DELETE FROM entities WHERE id = ?", (dup_id,))

        conn.commit()

        typer.echo(
            f"Merged {len(merge_ids)} duplicate(s) into owner entity. "
            f"Observations: {observations_moved}, "
            f"claims: {claims_moved}, "
            f"relationships: {relationships_moved}."
        )
    finally:
        conn.close()


@app.command("chat")
def chat_cmd(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Start interactive conversation with your cognitive partner."""
    import asyncio

    from patina.agent.config import load_config
    from patina.agent.runtime import AgentRuntime
    from patina.conversations import store_exchange

    config = load_config()
    config.repl_mode = True
    runtime = AgentRuntime(config)

    db_path = get_db_path(home)
    init_db(db_path)
    conn = connect(db_path)

    last_checkpoint = conn.execute(
        """SELECT body FROM journal WHERE entry_type = 'session_end'
           ORDER BY created_at DESC LIMIT 1"""
    ).fetchone()
    if last_checkpoint:
        typer.echo("Resuming from last session checkpoint.")
    else:
        typer.echo("Welcome to Patina. Type /quit to exit.")

    async def _chat_loop():
        import readline  # noqa: F401 — enables arrow-key history for input()

        from claude_agent_sdk import ResultMessage

        try:
            while True:
                try:
                    user_input = await asyncio.to_thread(input, "\n> ")
                except (KeyboardInterrupt, EOFError):
                    typer.echo("\nCheckpointing session...")
                    break

                if user_input.strip() in ("/quit", "/exit"):
                    typer.echo("Checkpointing session...")
                    break

                if not user_input.strip():
                    continue

                store_exchange(conn, "repl-local", "default", "user", user_input)

                from patina.spinner import Spinner

                spinner = Spinner("Thinking")
                spinner.start()
                response_parts: list[str] = []
                try:
                    async for message in runtime.query(user_input):
                        if isinstance(message, ResultMessage):
                            spinner.stop()
                            text = message.result if hasattr(message, "result") else ""
                            response_parts.append(text)
                finally:
                    spinner.stop()

                response_text = "".join(response_parts)
                if response_text:
                    from rich.console import Console
                    from rich.markdown import Markdown

                    console = Console()
                    console.print(Markdown(response_text))
                    store_exchange(conn, "repl-local", "default", "assistant", response_text)
        finally:
            conn.close()

    asyncio.run(_chat_loop())


@app.command("serve")
def serve_cmd(
    port: int = typer.Option(8321, "--port", help="Port to listen on"),
    host: str = typer.Option("127.0.0.1", "--host", help="Host to bind to"),
) -> None:
    """Start HTTP server for gateway integration."""
    import uvicorn

    from patina.serve import create_app

    http_app = create_app()
    typer.echo(f"Starting Patina server on {host}:{port}")
    uvicorn.run(http_app, host=host, port=port)


@app.command("gateway")
def gateway_cmd(
    home: Path | None = typer.Option(None, "--home", help="Custom home directory"),
) -> None:
    """Start messaging gateway (connects Telegram/Slack to agent)."""
    import asyncio

    from patina.gateway.base import load_gateway_config
    from patina.gateway.telegram import TelegramAdapter

    config = load_gateway_config()
    adapters = []

    if config.telegram.enabled:
        if not config.telegram.token:
            typer.echo("Error: Telegram token not configured", err=True)
            raise typer.Exit(1)
        adapters.append(
            TelegramAdapter(
                token=config.telegram.token,
                agent_url=config.agent_url,
                allowed_users=config.telegram.allowed_users or None,
            )
        )

    if not adapters:
        typer.echo("No adapters enabled. Configure ~/.patina/gateway.yaml first.")
        raise typer.Exit(1)

    typer.echo(f"Starting gateway with {len(adapters)} adapter(s)...")

    async def _run():
        for adapter in adapters:
            await adapter.start()
        typer.echo("Gateway running. Press Ctrl+C to stop.")
        try:
            await asyncio.Event().wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            for adapter in adapters:
                await adapter.stop()
            typer.echo("Gateway stopped.")

    asyncio.run(_run())
