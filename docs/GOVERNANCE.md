# Approvals, audit and migrations

## Approvals (human in the loop)

Every action that changes something (send an email, publish a post, create an ERP document, save a file, change data in a
database) is stored as an **approval** before you see it, then waits for your Approve or Reject.

- **Live:** while the conversation is open the card appears on all your devices; tapping it answers instantly. You can edit the
  proposed text or SQL first. Edits can only change fields the assistant proposed.
- **Parked:** if nobody answers within `APPROVAL_TIMEOUT_SECONDS` (default 5 minutes) the conversation moves on and is told the
  action is waiting. The action stays in **Menu > Approvals** for `APPROVAL_TTL_SECONDS` (default 15 minutes). Approving it there
  runs it immediately with your own credentials; after that it expires and nothing happens. Interrupting the assistant (talking
  over it) withdraws the approval for good.
- **Durable:** approvals are stored in the database, so a server restart does not lose them. What is persisted is the action
  (tool and arguments), not the conversation.
- **Safe by construction:** only the owner can see or decide an approval; decisions are compare-and-set, so two devices tapping
  at once run the action once; the arguments are encrypted at rest and pinned by a SHA-256 hash that is re-checked before
  anything runs, so a modified row is refused; an expired approval can't be approved; the hourly limit on state-changing
  actions applies to inbox approvals too.
- API: `GET /api/approvals?scope=pending|history`, `POST /api/approvals/{id}/decision` with `{"approved": true, "params": {...}}`.

## Activity log (audit trail)

Every attempt, decision and outcome is recorded: who, what, when, approved/rejected/auto, ok/error/skipped/parked/expired, and the
parameters (secrets masked). **Menu > Activity** lets you search, filter and export it (CSV or JSON lines).

**Tamper evidence.** Each entry stores a keyed hash (HMAC-SHA256, key derived from `APP_SECRET`) of its contents and of the entry
before it. Editing, reordering or deleting an entry in the middle breaks the chain from that point, and without the key the chain
can't be recomputed from database access alone. A chain held only in the database can still be clipped at its end, so each entry
is also appended to `DATA_DIR/audit/audit-YYYY-MM.jsonl` (and optionally sent to a webhook, signed with `AUDIT_WEBHOOK_SECRET`, or
to syslog). **Verify integrity** checks the chain and compares it with that off-database copy.

Notes:
- Keep `APP_SECRET` stable: changing it makes earlier entries fail verification.
- Entries from before this feature were sealed into the chain at first start; their hashes attest to the log as it was then.
- For real assurance, ship the copy somewhere the application can't rewrite (a webhook to your SIEM, syslog, or a write-once bucket).
- Sinks never block the action being audited; a failing sink is logged and skipped.

## Database migrations

Changes to existing tables are applied by a small versioned migration runner at startup (`app/migrations.py`, recorded in
`schema_migrations`). Before applying any pending migration the SQLite database is copied to `DATA_DIR/backups/` (the last 10 are
kept), and each migration runs in its own transaction, so it applies fully or not at all.
