# Roles (skill packs)

A **role** changes what the assistant is for the moment: its instructions, the tools it may use, the approvals it asks for and its budgets. Pick one with the pill bar above the message box, say "switch to finance", or choose **Auto** and it picks from what you ask ("This looks like a Finance task, so I switched to Finance").

Built in: **General** (everything, the default), **Exec comms** (email, social, images; always asks before sending or posting), **Field ops** (camera, stock, ERP drafts), **Finance** (documents, database, ERP; restricted sensitivity). Administrators can add their own on the Team page, Roles tab.

## Enforced in code
The tool list the model sees is narrowed to the role, **and** the guardrails refuse any call outside it even if the model asks for it. A role can lower budgets (never raise them) and can require approval for tools that normally run freely. Switching back restores your normal limits. `get_help` is always available.

## A pack is two text files
Packs are plain text and are never executed. YAML is read with `safe_load`, SKILL.md is capped at 20 KB and policy.yaml at 8 KB, ids are limited to `a-z0-9-`, and unknown fields, tools or scopes are rejected with a message saying what to fix.

`SKILL.md`
```
---
id: legal                 # 2-32 chars: a-z, 0-9, dashes; must match the folder name
name: Legal
icon: file                # one of the built-in icons
department: Legal
description: "One line shown on hover."
voice: "calm and careful"     # optional: how to speak
keywords: [contract, clause]  # used by Auto
examples:                      # sample requests, also used by Auto
  - Does this contract have an NDA clause
---
The instructions the assistant follows in this role, in plain markdown.
```
`policy.yaml`
```
version: 1                              # must increase each time you publish a change
allowed_tools: ["scope:documents", "send_email"]   # tool names, scope:<scope>, or "*"
approvals: [send_email]                 # always ask first, even for read-only tools
connections: [email]                    # informational: what the role works best with
sensitivity: internal                   # public | internal | restricted (enforced from Phase 3)
budget: {session_cost_usd: 1.0, session_tokens: 50000, actions_per_hour: 10}
allowed_roles: [owner, admin, member]   # who may use it, before the organisation's own rules
memory: {carry_history: true}           # false: the conversation starts fresh when switching in
```
Scopes: `documents`, `database`, `cloud`, `email`, `social`, `erp`, `media`, `help`.

## Who may use which role
Under Team > Rules & limits, add a `skills` section: `{"skills": {"finance": {"roles": ["owner","admin"], "departments": ["Finance"]}, "field-ops": {"enabled": false}}}`. A person needs both the pack's `allowed_roles` and the organisation's rule to agree. Roles someone can't use never appear for them and are refused if requested.

## Where packs live
Built in: `backend/app/skills/builtin/<id>/`. Organisation packs: `DATA_DIR/skills/<organisation>/<id>/`, written by the Studio. Editing a file on disk is picked up within a couple of seconds, no restart. A broken pack is skipped and shown on the Roles tab, never half-loaded. A custom pack can't reuse a built-in id. Publishing keeps the previous version under `history/`, and publish and remove are written to the audit trail.

## Limits to know
- Auto uses keywords and sample requests only (no model call) and stays where it is when two roles tie or nothing fits; it doesn't yet use the model to break ties.
- Switching changes the instructions and tools from the next message; earlier messages stay in the conversation unless the new role sets `carry_history: false`.
- `sensitivity` is recorded and shown but only becomes a routing rule in Phase 3.
- The Finance pack is a starting point; the full three-way-match content arrives in Phase 4.
