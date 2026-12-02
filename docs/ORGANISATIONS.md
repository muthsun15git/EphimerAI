# Organisations, roles and policy

Everyone belongs to one organisation. A personal install has a single default organisation; **the first person to register is its owner**.

| Role | Can do |
|---|---|
| owner | everything: manage administrators and owners, invite admins, edit rules |
| admin | invite members, manage members (department, suspend), edit rules and limits |
| member | use the assistant within the organisation's rules |

## Joining
- An owner or admin creates an **invite** on the Team page (role, optional department, days valid, number of people). The code (`join-XXXXX-XXXXX-XXXXX`) is shown once; only a keyed hash is stored.
- The person enters it on the sign-in page like any key, then registers as usual. The invite is **used up only when registration completes**, so a single-use invite admits exactly one person, an abandoned sign-up doesn't burn it, and an invite that expires or is revoked part-way stops the sign-up cleanly.
- The setup code (`ACCESS_CODE`) still works: the first registrant becomes the owner. Afterwards it admits people as ordinary members; set `ACCESS_CODE_JOINS=false` for company use so people can only join by invitation.

## Rules and limits (Team → Rules & limits)
Rules are stored per organisation and checked **in code** at the point a tool runs (and again when an approval is answered later from the inbox), so a model can't talk its way past them.

```json
{
  "budgets": {
    "roles": { "member": { "session_tokens": 50000, "session_cost_usd": 0.5, "actions_per_hour": 5 } },
    "departments": { "Finance": { "session_cost_usd": 2 } }
  },
  "tools": [
    { "match": "scope:erp", "roles": ["member"], "effect": "require_approval" },
    { "match": "send_email", "departments": ["Sales"], "effect": "deny" }
  ]
}
```
- `match`: a tool name, `scope:<scope>` (email, social, erp, media…) or `*`. Empty `roles`/`departments` means everyone.
- `effect`: `allow`, `require_approval` (even for read-only tools) or `deny`. If several rules apply, deny beats require_approval beats allow.
- Budgets: the department rule wins over the role rule, which wins over the server default. The server's settings (`SESSION_TOKEN_BUDGET`, `SESSION_COST_BUDGET_USD`, `MUTATING_ACTIONS_PER_HOUR`) are a **ceiling** no rule can raise.
- Rules are validated when saved: a typo is rejected, not silently ignored. A stored policy that somehow fails validation makes every tool require approval rather than open everything up.

## Suspending people
Suspending a member blocks sign-in and cuts off their open sessions within a few seconds. Owners can't suspend or demote themselves, and the last active owner can't be removed.

## Audit
Inviting, revoking, role changes and rule changes are written to the tamper-evident audit trail (see GOVERNANCE.md).

## Limits to know
One organisation per person; the policy cache and status cache live in one process (multi-process hosting arrives with the hosted phase).
