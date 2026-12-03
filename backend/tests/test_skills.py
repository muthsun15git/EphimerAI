"""Role packs: validation, loading, switching, enforcement in code, auto-detect, and the admin Studio."""

import re
import time

import pytest

from app.policy import Principal, parse_policy
from app.policy.engine import PolicyError, skill_allowed
from app.router.types import ToolCall
from app.security.guardrails import ActionContext, ActionDenied, Guardrails, SessionBudget, ToolPolicy
from app.security.orgs import OrgService
from app.skills import SkillError, SkillRegistry, detect_skill, match_switch_command, parse_pack
from tests.test_accounts import env, events_until, last_key, outbox, register, sign_in  # noqa: F401  (fixtures)
from tests.test_orgs import join_with, open_limits
from tests.test_realtime import FakeLLM, FakeRouter

GOOD_MD = """---
id: legal
name: Legal
icon: file
department: Legal
description: "Contract questions."
keywords: [contract, clause, nda]
examples:
  - Does this contract have an NDA clause
---
Be careful and cite the clause number.
"""
GOOD_POLICY = "version: 1\nallowed_tools: [search_documents, read_document]\napprovals: []\n"
TOOLS = frozenset({"search_documents", "read_document", "send_email", "get_help", "run_sql", "write_sql", "publish_post",
                   "create_erp_draft_document", "write_cloud_file", "generate_image", "api_call_write"})
SCOPES = frozenset({"documents", "email", "database", "social", "help", "media", "erp", "cloud", "api", "finance"})


def pack(md=GOOD_MD, pol=GOOD_POLICY, **kw):
    return parse_pack(md, pol, known_tools=TOOLS, known_scopes=SCOPES, **kw)


# ---------------------------------------------------------------- validation


def test_a_good_pack_parses_with_everything_it_declares():
    s = pack()
    assert (s.id, s.name, s.icon, s.department, s.version) == ("legal", "Legal", "file", "Legal", 1)
    assert s.keywords == ("contract", "clause", "nda") and "cite the clause" in s.sop
    assert s.check("search_documents", "documents").allowed and not s.check("send_email", "email").allowed
    assert s.check("get_help", "help").allowed  # every role can ask what it can do


@pytest.mark.parametrize("md,pol,fragment", [
    ("no front matter", GOOD_POLICY, "must start with a front matter"),
    ("---\nid: a\n", GOOD_POLICY, "not closed"),
    ("---\nid: [unclosed\n---\nbody", GOOD_POLICY, "isn't valid YAML"),
    (GOOD_MD.replace("id: legal", "id: ../etc"), GOOD_POLICY, "id must be"),
    (GOOD_MD.replace("id: legal", "id: Legal"), GOOD_POLICY, "id must be"),
    (GOOD_MD.replace("id: legal", "id: legal\nsecret: x"), GOOD_POLICY, "unknown field secret"),
    (GOOD_MD.replace("icon: file", "icon: skull"), GOOD_POLICY, "icon 'skull'"),
    (GOOD_MD.replace("name: Legal\n", ""), GOOD_POLICY, "name is required"),
    (GOOD_MD.split("---\nBe")[0] + "---\n\n", GOOD_POLICY, "needs instructions"),
    (GOOD_MD, "allowed_tools: [made_up_tool]", "unknown tool 'made_up_tool'"),
    (GOOD_MD, "allowed_tools: ['scope:nope']", "unknown scope 'nope'"),
    (GOOD_MD, "version: 1", "allowed_tools must list at least one"),
    (GOOD_MD, "allowed_tools: ['*']\nrun: rm -rf /", "unknown field run"),
    (GOOD_MD, "allowed_tools: ['*']\nsensitivity: secret", "sensitivity must be"),
    (GOOD_MD, "allowed_tools: ['*']\nallowed_roles: [god]", "unknown role god"),
    (GOOD_MD, "allowed_tools: ['*']\nbudget: {session_cost_usd: -1}", "budget.session_cost_usd"),
    (GOOD_MD, "allowed_tools: ['*']\nbudget: {tokens: 5}", "budget may contain only"),
    (GOOD_MD, "allowed_tools: ['*']\nversion: 0", "version must be"),
    (GOOD_MD, "allowed_tools: ['*']\nmemory: {carry_history: maybe}", "carry_history"),
    (GOOD_MD, "allowed_tools: *not yaml", "isn't valid YAML"),
    (GOOD_MD, "- a\n- list", "must be a set of"),
])
def test_bad_packs_are_rejected_with_a_message_that_says_what_to_fix(md, pol, fragment):
    with pytest.raises(SkillError) as exc:
        pack(md, pol)
    assert fragment in str(exc.value)


def test_oversize_and_unsafe_yaml_are_refused():
    with pytest.raises(SkillError, match="larger than"):
        pack(GOOD_MD + "x" * 21_000)
    with pytest.raises(SkillError, match="larger than"):
        pack(GOOD_MD, "allowed_tools: ['*']\n" + "# c\n" * 3000)
    # python object tags are not executed: safe_load refuses them
    with pytest.raises(SkillError):
        pack(GOOD_MD, "allowed_tools: !!python/object/apply:os.system ['id']")
    with pytest.raises(SkillError):
        pack(GOOD_MD.replace("Contract questions.", "bad\x00byte"))


# ---------------------------------------------------------------- registry


def test_builtin_packs_load_cleanly_against_the_real_tool_names(env):
    _, state, _ = env
    skills = state.skills.all("any-org")
    assert {"general", "exec-comms", "field-ops", "finance"} <= set(skills) and state.skills.problems("any-org") == []
    assert state.skills.default("any-org").id == "general"
    assert skills["general"].check("send_email", "email").allowed
    assert skills["exec-comms"].check("send_email", "email").effect.value == "require_approval"
    assert not skills["field-ops"].check("send_email", "email").allowed
    assert skills["finance"].sensitivity == "internal" and skills["finance"].masking  # masking on; restricting is the organisation's call


def test_org_packs_publish_version_reload_and_never_shadow_a_builtin(tmp_path):
    reg = SkillRegistry(tmp_path, TOOLS, SCOPES)
    assert "legal" not in reg.all("org1")
    reg.publish("org1", GOOD_MD, GOOD_POLICY)
    assert reg.get("org1", "legal").source == "org" and reg.get("org2", "legal") is None  # other organisations never see it
    with pytest.raises(SkillError, match="version must be higher"):
        reg.publish("org1", GOOD_MD, GOOD_POLICY)
    v2 = GOOD_POLICY.replace("version: 1", "version: 2")
    reg.publish("org1", GOOD_MD.replace("cite the clause", "cite the clause and page"), v2)
    assert reg.get("org1", "legal").version == 2 and "and page" in reg.get("org1", "legal").sop
    assert reg.history("org1", "legal") == ["1"]
    with pytest.raises(SkillError, match="built-in"):
        reg.publish("org1", GOOD_MD.replace("id: legal", "id: finance"), GOOD_POLICY)
    assert reg.remove("org1", "legal") and reg.get("org1", "legal") is None and not reg.remove("org1", "finance")


def test_editing_a_pack_on_disk_is_picked_up_without_a_restart_and_a_broken_edit_is_reported(tmp_path, monkeypatch):
    reg = SkillRegistry(tmp_path, TOOLS, SCOPES)
    reg.publish("o", GOOD_MD, GOOD_POLICY)
    monkeypatch.setattr("app.skills.registry.CHECK_EVERY_S", 0)
    path = tmp_path / "skills" / "o" / "legal" / "SKILL.md"
    path.write_text(GOOD_MD.replace("Contract questions.", "Edited on disk."))
    assert reg.get("o", "legal").description == "Edited on disk."
    path.write_text("garbage")
    time.sleep(0.01)
    assert reg.get("o", "legal") is None  # a broken pack is skipped, not half loaded ...
    assert reg.problems("o")[0]["pack"] == "legal" and "front matter" in reg.problems("o")[0]["error"]  # ... and reported


def test_a_folder_name_that_disagrees_with_the_id_is_refused(tmp_path):
    reg = SkillRegistry(tmp_path, TOOLS, SCOPES)
    d = tmp_path / "skills" / "o" / "sneaky"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(GOOD_MD)
    (d / "policy.yaml").write_text(GOOD_POLICY)
    assert reg.get("o", "legal") is None and "folder is named" in reg.problems("o")[0]["error"]


# ---------------------------------------------------------------- who may use which role


def test_organisation_rules_decide_who_may_use_a_role():
    p = parse_policy({"skills": {"finance": {"roles": ["admin", "owner"]}, "legal": {"enabled": False},
                                 "ops": {"departments": ["Warehouse"]}}})
    member, boss, wh = Principal("u", "o", "member"), Principal("u", "o", "admin"), Principal("u", "o", "member", "warehouse")
    assert not skill_allowed(member, "finance", ("owner", "admin", "member"), p) and skill_allowed(boss, "finance", ("owner", "admin", "member"), p)
    assert not skill_allowed(boss, "legal", ("owner", "admin", "member"), p)
    assert not skill_allowed(member, "ops", ("owner", "admin", "member"), p) and skill_allowed(wh, "ops", ("owner", "admin", "member"), p)
    assert not skill_allowed(boss, "x", ("owner",), p) and skill_allowed(member, "unlisted", ("member",), p)
    with pytest.raises(PolicyError):
        parse_policy({"skills": {"x": {"enabled": "yes"}}})
    with pytest.raises(PolicyError):
        parse_policy({"skills": {"x": {"bogus": 1}}})


# ---------------------------------------------------------------- switching and auto-detect


@pytest.fixture
def skills(tmp_path):
    reg = SkillRegistry(tmp_path, None, None)
    return list(reg.all("o").values())


def test_voice_commands_to_switch_are_understood_and_sentences_that_merely_mention_a_role_are_not(skills):
    ok = {"switch to finance": "finance", "Please switch to the Finance role.": "finance", "switch over to field ops": "field-ops",
          "Switch to exec comms mode": "exec-comms", "change to general": "general", "go back to general": "general",
          "switch to auto": "auto", "switch to automatic mode": "auto", "be my finance assistant": "finance", "use the field ops role": "field-ops"}
    for said, want in ok.items():
        assert match_switch_command(said, skills) == want, said
    for said in ("switch to the next slide", "I need to switch to a new supplier", "what is the finance team budget",
                 "switch to", "please don't switch to finance when I ask about invoices", "use the finance report"):
        assert match_switch_command(said, skills) is None, said


LABELLED = [
    ("Does the Acme invoice match its purchase order?", "finance"), ("Which vendor invoices are overdue?", "finance"),
    ("Reconcile the supplier ledger for March", "finance"), ("What are the payment terms on this PO?", "finance"),
    ("Do a three-way match on this goods receipt", "finance"), ("How much expense did we book in travel?", "finance"),
    ("Draft a LinkedIn post about the product launch", "exec-comms"), ("Write a press release for the announcement", "exec-comms"),
    ("Prepare talking points for the all-hands", "exec-comms"), ("Make a newsletter intro for the executive memo", "exec-comms"),
    ("Write a caption for the brand tweet", "exec-comms"), ("Draft an internal update for the whole company", "exec-comms"),
    ("Read the serial number on this label", "field-ops"), ("Is this pallet damaged in the warehouse?", "field-ops"),
    ("Inspect the equipment nameplate", "field-ops"), ("Scan this barcode and check the shelf stock", "field-ops"),
    ("There is a defect on the forklift, open a ticket", "field-ops"), ("What does the gauge say?", "field-ops"),
    ("What's the weather like?", None), ("Tell me a joke", None), ("Summarize my unread email", None),
    ("What can you do?", None), ("How are you today?", None), ("Translate hello into French", None),
]


def test_auto_detect_is_accurate_on_a_labelled_set_and_stays_put_when_unsure(skills):
    wrong = [(t, want, detect_skill(t, skills)) for t, want in LABELLED if detect_skill(t, skills) != want]
    assert not wrong, wrong
    # a tie between two roles is not guessed
    assert detect_skill("invoice announcement", skills) is None
    assert detect_skill("", skills) is None


# ---------------------------------------------------------------- enforcement in the guardrails


async def echo(p):
    return p


async def test_a_role_cannot_use_a_tool_outside_its_list_even_when_the_model_asks(db, user_id, tmp_path):
    reg = SkillRegistry(tmp_path)
    g = Guardrails(db.sessionmaker, approval_timeout_seconds=0.3, mutating_actions_per_hour=20, approval_ttl_seconds=0.3)
    g.register(ToolPolicy("search_emails", scope="email"), ToolPolicy("send_email", scope="email", mutating=True, label="Send"),
               ToolPolicy("get_help", scope="help"), ToolPolicy("search_documents", scope="documents"))
    events: list = []

    async def emit(e):
        events.append(e)

    def ctx(skill):
        return ActionContext(user_id=user_id, session_id="s", budget=SessionBudget(1000, 1.0), emit=emit,
                             enabled_scopes={"email", "help", "documents"}, skill=skill)

    field_ops = reg.get("o", "field-ops")
    with pytest.raises(ActionDenied) as exc:
        await g.run_tool(ctx(field_ops), "search_emails", {}, echo)
    assert "Field ops" in str(exc.value) and "Switch" in str(exc.value) and events == []
    assert await g.run_tool(ctx(field_ops), "get_help", {}, echo) == {}
    assert await g.run_tool(ctx(field_ops), "search_documents", {}, echo) == {}
    assert await g.run_tool(ctx(reg.get("o", "general")), "search_emails", {}, echo) == {}  # the General role allows it
    # a role's own approval rule asks even for a tool that isn't state-changing
    legal = pack(GOOD_MD, "allowed_tools: ['*']\napprovals: [search_documents]")
    with pytest.raises(ActionDenied):  # nobody answers: it must not run
        await g.run_tool(ctx(legal), "search_documents", {}, echo)
    assert events[0]["type"] == "approval_required"


# ---------------------------------------------------------------- through the websocket


class SpyLLM(FakeLLM):
    def __init__(self, script):
        super().__init__(script)
        self.systems: list[str] = []
        self.tool_names: list[list[str]] = []

    async def stream_chat(self, *, system, messages, tools=None, max_tokens=4096):
        self.systems.append(system)
        self.tool_names.append(sorted(t.name for t in tools or []))
        async for e in super().stream_chat(system=system, messages=messages, tools=tools, max_tokens=max_tokens):
            yield e


def signed_in(env, script):
    client, state, outbox = env
    open_limits(state)
    register(client, outbox, photo=False)
    sign_in(client, last_key(outbox))
    state.router = FakeRouter(SpyLLM(script))
    return client, state, outbox


def test_ready_lists_the_roles_and_the_general_role_starts_active(env):
    client, state, _ = signed_in(env, [])
    with client.websocket_connect("/ws/session") as ws:
        ready = ws.receive_json()
    assert ready["skill"]["id"] == "general" and ready["skill_mode"] == "manual"
    assert [s["id"] for s in ready["skills"]] == ["general", "exec-comms", "field-ops", "finance"]


def test_switching_by_voice_changes_the_prompt_and_the_offered_tools_without_calling_the_model(env):
    client, state, _ = signed_in(env, ["Here you go.", "The invoice looks fine.", "Back to normal."])
    llm = state.router.llm
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "text", "text": "Hello there"})
        events_until(ws, "assistant_done")
        assert "Active role: General" in llm.systems[0]

        ws.send_json({"type": "text", "text": "switch to finance"})
        events = events_until(ws, "assistant_done")
        changed = next(e for e in events if e["type"] == "skill_changed")
        assert changed["skill"]["id"] == "finance" and changed["reason"] == "command"
        assert any(e["type"] == "assistant_delta" and "Switched to Finance" in e["text"] for e in events)
        assert len(llm.calls) == 1  # the switch cost no model call

        ws.send_json({"type": "text", "text": "Does the invoice from Acme look right?"})
        events_until(ws, "assistant_done")
        assert "Active role: Finance" in llm.systems[1] and "Quote amounts" in llm.systems[1]
        assert "get_help" in llm.tool_names[1]  # the history from the General turn is still valid for this call

        ws.send_json({"type": "skill", "skill": "general"})
        assert events_until(ws, "skill_changed")[-1]["skill"]["id"] == "general"
        ws.send_json({"type": "skill", "skill": "nope"})
        assert events_until(ws, "error")[-1]["code"] == "unknown_role"


def test_auto_mode_picks_a_role_from_the_message_and_says_so(env):
    client, state, _ = signed_in(env, ["Looking at the stock.", "Sure."])
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "skill", "skill": "auto"})
        assert events_until(ws, "skill_changed")[-1]["mode"] == "auto"
        ws.send_json({"type": "text", "text": "Is this pallet damaged?"})
        events = events_until(ws, "assistant_done")
        assert any(e["type"] == "notice" and "Field ops" in e["text"] for e in events)
        assert "Active role: Field ops" in state.router.llm.systems[0]
        ws.send_json({"type": "text", "text": "Tell me a joke"})  # unclear: stays where it is
        events_until(ws, "assistant_done")
        assert "Active role: Field ops" in state.router.llm.systems[1]


def test_a_role_that_does_not_carry_history_starts_the_conversation_fresh(env):
    client, state, _ = signed_in(env, ["First.", "Second."])
    state.skills.publish(_org_id(client), GOOD_MD.replace("id: legal", "id: fresh").replace("name: Legal", "name: Fresh"),
                         "version: 1\nallowed_tools: ['*']\nmemory: {carry_history: false}\n")
    with client.websocket_connect("/ws/session") as ws:
        ws.receive_json()
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "text", "text": "remember the word pineapple"})
        events_until(ws, "assistant_done")
        ws.send_json({"type": "text", "text": "switch to fresh"})
        events_until(ws, "assistant_done")
        ws.send_json({"type": "text", "text": "what word?"})
        events_until(ws, "assistant_done")
    last_call = state.router.llm.calls[-1]
    assert len(last_call) == 1  # only the new question: nothing from before the switch


def _org_id(client):
    return client.get("/api/org").json()["id"]


def test_a_roles_budget_lowers_the_session_limits_and_switching_back_restores_them(env):
    client, state, _ = signed_in(env, [])
    org = _org_id(client)
    state.skills.publish(org, GOOD_MD.replace("id: legal", "id: cheap").replace("name: Legal", "name: Cheap"),
                         "version: 1\nallowed_tools: ['*']\nbudget: {session_cost_usd: 0.1, session_tokens: 500}\n")
    with client.websocket_connect("/ws/session") as ws:
        ready = ws.receive_json()
        assert ready["budget"]["cost_limit_usd"] == 2.0
        ws.send_json({"type": "settings", "tts": False})
        ws.send_json({"type": "text", "text": "switch to cheap"})
        events_until(ws, "assistant_done")
        ws.send_json({"type": "skill", "skill": "general"})
        events_until(ws, "skill_changed")
        ws.send_json({"type": "skill", "skill": "cheap"})
        events_until(ws, "skill_changed")
        ws.send_json({"type": "text", "text": "switch to general"})
        last = events_until(ws, "assistant_done")[-1]
        assert last["budget"]["cost_limit_usd"] == 2.0 and last["budget"]["token_limit"] == 200_000


# ---------------------------------------------------------------- the API and the Studio


def test_members_see_only_the_roles_the_organisation_allows_them(env):
    client, state, outbox = signed_in(env, [])
    client.put("/api/org/policy", json={"skills": {"finance": {"roles": ["owner", "admin"]}, "field-ops": {"enabled": False}}})
    ids = {s["id"] for s in client.get("/api/skills").json()}
    assert ids == {"general", "exec-comms", "finance"}  # the owner still has finance, nobody has field-ops
    code = client.post("/api/org/invites", json={}).json()["code"]
    join_with(client, outbox, code, "m@example.com")
    assert {s["id"] for s in client.get("/api/skills").json()} == {"general", "exec-comms"}
    state.router = FakeRouter(SpyLLM(["ok"]))
    with client.websocket_connect("/ws/session") as ws:
        ready = ws.receive_json()
        assert {s["id"] for s in ready["skills"]} == {"general", "exec-comms"}
        ws.send_json({"type": "skill", "skill": "finance"})  # asking for a role they can't use is refused
        assert events_until(ws, "error")[-1]["code"] == "unknown_role"


def test_studio_is_for_administrators_validates_dry_runs_and_audits_publishing(env):
    client, state, outbox = signed_in(env, [])
    body = {"skill_md": GOOD_MD, "policy_yaml": GOOD_POLICY}
    r = client.post("/api/org/skills/validate", json=body)
    assert r.status_code == 200 and r.json()["skill"]["id"] == "legal"
    assert {t["tool"] for t in r.json()["tools"]} >= {"search_documents", "read_document", "get_help"}
    assert "send_email" not in {t["tool"] for t in r.json()["tools"]}
    assert client.get("/api/org/skills").json()["packs"]  # nothing saved by the dry run:
    assert "legal" not in {p["id"] for p in client.get("/api/org/skills").json()["packs"]}

    bad = client.post("/api/org/skills/validate", json={"skill_md": GOOD_MD, "policy_yaml": "allowed_tools: [nope]"})
    assert bad.status_code == 422 and "unknown tool 'nope'" in bad.json()["detail"]
    assert client.put("/api/org/skills", json={"skill_md": GOOD_MD.replace("id: legal", "id: general"), "policy_yaml": GOOD_POLICY}).status_code == 422

    assert client.put("/api/org/skills", json=body).status_code == 200
    packs = {p["id"]: p for p in client.get("/api/org/skills").json()["packs"]}
    assert packs["legal"]["source"] == "org" and packs["finance"]["source"] == "builtin"
    src = client.get("/api/org/skills/legal/source").json()
    assert src["skill_md"] == GOOD_MD
    actions = [e["action"] for e in client.get("/api/audit").json()["entries"]]
    assert "org.skill.publish" in actions

    code = client.post("/api/org/invites", json={}).json()["code"]
    join_with(client, outbox, code, "m@example.com")
    for method, url, kw in (("get", "/api/org/skills", {}), ("post", "/api/org/skills/validate", {"json": body}),
                            ("put", "/api/org/skills", {"json": body}), ("delete", "/api/org/skills/legal", {}),
                            ("get", "/api/org/skills/legal/source", {})):
        assert getattr(client, method)(url, **kw).status_code == 403, url
    sign_in(client, _owner_key(outbox))
    assert client.delete("/api/org/skills/legal").status_code == 204
    assert client.delete("/api/org/skills/finance").status_code == 404  # built-ins can't be removed


def _owner_key(outbox):
    keys = [re.search(r"claw-[A-Z2-9]{5}(?:-[A-Z2-9]{5}){3}", m["text"]).group(0) for m in outbox if "claw-" in m["text"]]
    return keys[0]
