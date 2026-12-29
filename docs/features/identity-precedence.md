# Identity Precedence

Patina resolves people from many sources (Slack, Outlook, calendar). Each
source identifies a person in a different way, so entity resolution needs one
fixed answer to "which identifier wins?". That answer is
`IDENTIFIER_PRECEDENCE` in `src/patina/graph.py`. It is defined once, and every
consumer derives its ordering from it.

## Precedence order

Strongest first:

| Rank | Type           | Example                                       |
|------|----------------|-----------------------------------------------|
| 0    | `slack_id`     | `U0000000A1`                                  |
| 1    | `dn` (full DN) | `/O=EXAMPLEORG/OU=X/CN=RECIPIENTS/CN=DBROOK`  |
| 2    | `email`        | `dbrook@example.com`                          |
| 3    | `handle`       | `dbrook`                                      |
| 4    | `display_name` | `Dana Brook`                                  |

`identifier_type(name)` classifies a token as one of these types, and
`identifier_rank(name)` returns its index (0 is strongest).

Classification checks, in this order:

1. A token starting with `/O=` is a full DN only if it has a `CN=` component
   (at the start or right after a `/`). Otherwise it is a truncated DN (see
   below).
2. Any other token containing `CN=` is a DN.
3. A token with a space is a display name.
4. A token with `@` is an email.
5. A token matching the Slack user/workspace ID pattern is a Slack ID.
6. Anything else is a handle.

## Truncated DNs are never identifiers

A legacy Exchange DN cut off before its `CN=` component, such as
`/O=EXAMPLEORG` or `/O=EXAMPLEORG/OU=X`, names an organisation, not a person.
Many unrelated senders share it. `identifier_type` returns `None` for it, and
`identifier_rank` ranks it after every identifier. As a result:

- A truncated-DN name (one cut off at its first `(`, for example) skips only
  the name phases of `resolve_entity_id`. The Slack ID and alias phases still
  run, so the full DN among the aliases finds its holder. With no matching
  Slack ID or alias the result is `None`, even if a stored entity has that same
  truncated name. Truncated-DN aliases are never matched.
- Ingest never stores the cut-off text as a new person's name or alias.
- `find_dedup_candidates` / `dedup_entities` never group entities on a shared
  truncated DN.
- `repair_multi_identity_names` uses a truncated DN (or the neutral
  `/O=SINK/<id>` label) as the name of a multi-identity sink, because that
  name cannot claim any member's identity.
- `_name_type_rank` never ranks a truncated DN above an identifier. It shares
  the last slot with the full DN.

## Full DNs are compared as whole strings

A full DN identifies one person. Two DNs are the same only if the whole
strings are equal, ignoring letter case (`dn_key`). No part of a DN is matched
on its own:

- `…/CN=dbrook@example.com` and `…/CN=dbrook@example.org` are two people.
  `normalize_name` does not cut a DN at `@` or reorder it at `,`.
- DNs that end in the same short name under different organisations are two
  people.
- When nobody holds an incoming DN, no weaker match (email, handle or name)
  joins the sender to an entity that holds a different DN. Only a shared Slack
  ID does.
- `find_dedup_candidates` never groups entities with different full DNs, also
  not through a third entity. A name, handle, email or Slack ID that such
  entities share groups nobody. They are listed under `needs_review` as
  "different full DNs", with any entity without a DN that shares the token. An
  entity that holds several full DNs is never merged ("multiple full DNs").
- If several entities already hold the same DN (a split record), ingest always
  picks one of them and never adds another: a single person before a sink, then
  the best display name, then the oldest.

### Short names from a DN are display labels

A person known only by a DN is shown as the short name at its end
(`…/CN=<guid>-DBROOK` → `dbrook`), or as the full DN if it has none
(`dn_display_label`). A piece of a machine ID (`…/CN=<guid>-1a2b3c4d-5e`) is
not a short name to show, so that person is shown as the full DN.
`is_id_fragment` recognizes such a piece: a GUID, whole or cut off after its
first dash, or 10 to 32 hex digits without dashes, with at least one digit.

This short name is a display label or a review suggestion. It never merges
people at ingest, whichever of them arrives first:

- It is never added to the aliases, including by `merge_entities`.
- `is_dn_label` recognizes it: the name equals the short name of a DN the
  entity holds, and no alias carries it. `resolve_entity_id` and
  `find_dedup_candidates` do not match on such a name. If a full-name person
  holds the same handle, dedup lists the pair under `needs_review`.
- It only ever replaces a DN as the displayed name. Any real name that arrives
  with the same DN replaces it.

A handle that a source really sent as the sender's name is stored as an alias,
so it still matches as a handle.

## Splitting a mixed record

`patina entity split <id>` (`split_dn_sink`) gives the messages of a record that
mixes several people to the people they belong to. Without `--confirm` it only
shows its plan, with a count for each kind of proof.

- **A DN's owner** is the person who holds the same full DN (ignoring letter
  case), or else the only person with the whole email address at the DN's end.
  The rules are those of `fix-senders`: a match that would put two full DNs or
  two Slack IDs on one person is refused. So is a match by email if the
  person's own messages name another DN.
- **A message moves** when it carries an owned `sender_dn`, a `sender_slack_id`
  that exactly one person holds, or, for a calendar entry, an organizer given as
  an owned DN or as an email address that exactly one person holds. If its keys
  point at two people, it stays.
- **Possibly the same person:** a match on a DN's short name, an organizer's
  plain name, and any refused match, is only listed.
- **Everything else stays** on the record, together with the DNs that have no
  owner. No `reference` is created. When an owner appears later, a second run
  moves their messages.
- **Guesses:** a message that says nothing about its sender, in a channel where
  all other messages of the record share one proven sender, is counted
  separately. It moves only with `--include-guessed`.

**What moves along:** the DN (to its owner, with alias provenance), the message's
metadata and decisions, and queued actions about that message. **What stays:**
claims, relationships, predictions and style data. They belong to the record as a
whole, and nothing proves whose they are. All messages of a person who received
some are marked unprocessed, so the next `patina extract` derives that
person's claims again. Calendar entries (`RETAIN_ONLY`) are not, because extract
never reads them.

**What is left of the record:** a record with no full DN and no Slack ID is
nobody's, so no new mail goes to it. The split also removes the handles, emails
and names that one other person holds from it. If exactly one identity would be
left next to messages it doesn't account for, that person's next mail would
claim them all. Then one or two DNs that have an owner stay on the record as
well, so that it still counts as several people. New mail from such a DN goes to
its owner.

Stop any running ingest first. `--confirm` makes a backup, then writes
everything in one transaction. If nothing changes, it makes no backup. Before it
is run on the live store, the Observer posts the preview's counts and the Owner
approves it.

## Repairing stored cut-off names and ID fragments

Ingest no longer stores cut-off DNs, but entities created earlier may still
have one as their name or among their aliases. Version 0.45.0 could also store
an ID fragment as a name. `patina entity repair-dn-names` repairs both:

```bash
patina entity repair-dn-names                          # dry run: writes nothing
patina entity repair-dn-names --confirm                # back up the store, then apply
patina entity repair-dn-names --restore <backup-path>  # undo
```

The dry run prints each affected entity's ID, old name, new name and the
aliases to remove, and how many names end as a full DN.

- **Aliases:** cut-off aliases are removed, and each removal is recorded in the
  alias provenance. Every other alias stays, including the full DN.
- **Names:** a cut-off name or an ID fragment becomes the first available of a
  known full name among the aliases, the readable short name of the full DN, or
  the full DN itself. Any other name is kept, including a handle that looks
  like a fragment but that a source really sent.
- **Possibly the same person:** if another entity already holds the new short
  name, the pair is listed with whether they share a full DN. The name is still
  repaired, and it still matches nobody.
- **Everything else** is unchanged. No entity is merged, deleted or given a new
  ID.

Some of these entities need a person to decide. They are listed
under "Manual review" and are never changed:

- Entities with different full DNs (ignoring letter case) or with several Slack
  IDs. These are multi-identity sinks, and a cut-off DN is their neutral name.
- Entities with a cut-off name and neither a full DN nor a known full name. A
  handle or an email alone is not used as the new name.

Stop any running ingest or heartbeat before `--confirm`: one that read the store
earlier could write a cut-off alias back. If the store is locked, the command
exits non-zero and changes nothing.

`--confirm` prints the path of the backup it made. If there is nothing to
repair, it says so and makes no backup.

`--restore` returns the **whole store** to that backup, so anything ingested
after the backup is lost too. Stop any running ingest or heartbeat first. If
the backup is missing or is not a valid Patina store, the command exits
non-zero and leaves the store unchanged.

Before `--confirm` is run on the live store, the Observer posts the dry-run
output and the Owner approves it.

## Pruning non-person entities

`patina entity prune --non-person` deletes entities that never sent a message
and whose name doesn't look like a person's, such as leftovers from text
extraction. A name alone is no reason to delete a person who can be identified,
so these are kept:

- **Full DN**, as the name or an alias. If the name only comes from that DN (the
  full DN itself, its short name, or a cut-off DN), it says nothing about who it
  is, and the command counts this person separately.
- **Slack ID**, as the name or an alias.
- **Email address**, as the name or an alias, unless it is clearly automated,
  such as `no-reply@` or `notifications@`.
- **`/O=SINK/<id>`:** a record that one of our own repairs named.

A record whose name is clearly not a person's, such as "Build Bot" or
`no-reply@example.com`, is pruned whatever it holds. The command prints how many
were kept for each reason.

## Telling a person from an organization

`patina entity retype`, and ingest for a new sender, treat a name as an
organization's if its last word is on a list, such as "Example Foundation" or
"Example Services LLC". Some words on the list are also surnames
(`_SURNAME_WORDS` in `maintenance.py`), such as "Head", "Press" or "Council". A
name of two or three words that ends in one of them stays a person's if an
identifier of one person is known: a full DN, a Slack ID, or an email address
that isn't clearly automated.

- **Where the identifier comes from:** the name and aliases, and the full DN that
  Outlook sends next to a display name. That DN is stored with the message and
  is not added to the aliases.
- **A clear word before it decides:** "Example Research Council" and
  "Department Head" are not people's names.
- **Without an identifier,** "Robin Head" still becomes an organization. A
  calendar organizer who is given by name only has none.
- **A stored type is not changed by later messages.** `retype` only turns people
  into organizations, never the other way round. It lists the people it kept
  under "Could be a surname, left unchanged".

## Cleaning up junk senders

`patina entity fix-senders` (`fix_junk_senders`) looks at senders whose name is
an Exchange DN or a bare email. Without `--confirm` it only shows its plan.

- **One full DN** (ignoring letter case): this is a known person, not junk. The
  person is never retyped. They are merged only into the holder of the same full
  DN, or into the only other person who holds the same whole email address. A
  merge that would put two full DNs or two Slack IDs on one person is refused.
- **Possibly the same person:** a match on the DN's short name, a full name or
  another alias, and any refused match, is only listed.
- **A cut-off name next to a full DN** is left for
  `patina entity repair-dn-names`.
- **Several full DNs or Slack IDs** (a multi-identity sink), or the neutral name
  `/O=SINK/<id>` that a repair gives to such a record: counted and left alone,
  never merged or retyped.
- **Anything else**, such as a bare email or a cut-off DN with no full DN, is
  merged into the person it resolves to. If it resolves to nobody:
  - **An email address stays a person** and is listed under "Known only by an
    email address, left unchanged". This includes unclear ones, such as a team
    mailbox, and a person whose only match is a record with a junk name itself.
  - **A clearly automated address** is retyped as `reference`, for example
    `no-reply@`, `alerts@` or `newsletter@`. The check is `is_automated_address`,
    which also decides which mail ingest drops, so a word is added to it only
    if it can't be a person's name.
  - **A cut-off DN** is retyped as `reference`.

## Merging two records by hand

`patina entity merge <keep> <drop>` first checks who the two records are
(`check_merge` in `maintenance.py`). `--dry-run` shows the result without
changing anything.

- **Refused:** together the records hold more than one full DN (ignoring letter
  case) or more than one Slack ID. This includes a record that already mixes
  several people. Nothing is changed, no backup is made, and no option
  overrides this.
- **Shared:** the kinds of identifier both records hold are printed: the same
  full DN, email address or Slack ID.
- **No shared identifier:** nothing proves that both are the same person. The
  merge then runs only with `--unproven`. A shared name, handle or DN short
  name is not proof.

`merge_entities` itself checks nothing. Ingest and the repairs apply their own
rules before they call it.

## Consumers

- **`resolve_entity_id`** (`graph.py`) resolves Slack IDs first (phase 2), then
  full DNs (phase 2b), and only then names. Phase 5 tries the remaining aliases
  in precedence order: email, then handle, then display name. If every alias
  matches a different entity, the strongest type wins.
- **Ingest** (`ingest.py`) builds sender entities with
  `extract_sender_entity` and stores them with `upsert_entity`. Both call
  `resolve_entity_id`, so ingest follows the same contract and has no ordering
  of its own. The owner is never resolved, so `_ingest_messages` matches the
  owner's DNs itself, with the same whole-string comparison.
- **`_upsert_entity`** (`beliefs/extractor.py`) given a DN as the name returns
  the entity that holds the full DN, and otherwise creates nothing.
- **`split_dn_sink`** (`maintenance.py`) moves an observation only on its
  sender's Slack ID, full DN or whole email address, never on a short name or a
  display name. See [Splitting a mixed record](#splitting-a-mixed-record).
- **`dedup_entities`** and **`repair_multi_identity_names`** use
  `_name_type_rank` and the shared truncated-DN rule.

A change to any of these is identity-critical. The ingest release that follows
it must attach the [identity gate](identity-gate.md) report.

## Display-label rank

`_name_type_rank` picks which name an entity *displays*, not which identifier
*matches*. It is used by `upsert_entity` and by the dedup survivor choice. Its
order is derived from `IDENTIFIER_PRECEDENCE`:

- Human-readable types in reverse precedence: display name (0), handle (1),
  email (2). Weaker identifiers are friendlier labels.
- Then opaque machine IDs in precedence order: Slack ID (3), DN (4).

The maintenance copy is a thin wrapper around the graph function. It also
requires a spaced name to pass `is_plausible_person_name`. A spaced token that
fails this check (e.g. `the quick fox`) ranks as an email or handle instead.

## Normalization

Tokens are normalized before they are compared, so variants of the same
identifier match one entity:

- **`slack:` prefix**: `normalize_alias` strips any platform prefix before
  the first `:`. So `slack:U0000000A1` and `U0000000A1` are the same Slack ID
  in `resolve_entity_id`. `_name_type_rank` classifies the raw stored token.
- **`@handle`**: `normalize_name` strips a leading `@`, so `@dbrook` and
  `dbrook` match the same entity. For an email, `normalize_name` keeps only
  the local part (`dbrook@example.com` → `dbrook`).
- **`Last, First`**: `normalize_name` reorders `Brook, Dana` to `dana brook`.
  `extract_sender_entity` stores a `Last, First` sender as `Dana Brook` and
  keeps the original form as an alias.
