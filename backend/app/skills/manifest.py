"""Parsing and validating a role pack.

    SKILL.md      front matter (id, name, icon, department, description, voice, keywords, examples) + the role's
                  instructions in plain markdown (the SOP the assistant follows while the role is active)
    policy.yaml   what the role may do: allowed_tools, approvals, connections, sensitivity, budget, allowed_roles, memory

Packs are text only and are never executed. Everything is validated with messages an administrator can act on, and
YAML is read with safe_load only, with hard size limits, so a pack can't be used to attack the server.
"""

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from app.policy.engine import ROLES, Effect, Verdict

MAX_SKILL_MD = 20_000
MAX_POLICY_YAML = 8_000
ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
SENSITIVITY = ("public", "internal", "restricted")
ALWAYS_ALLOWED = frozenset({"get_help"})  # every role can ask what it can do (also keeps the tool list non-empty)
FRONT_KEYS = {"id", "name", "icon", "department", "description", "voice", "keywords", "examples"}
POLICY_KEYS = {"version", "allowed_tools", "approvals", "connections", "sensitivity", "budget", "allowed_roles", "memory", "masking"}
BUDGET_KEYS = {"session_tokens": int, "session_cost_usd": float, "actions_per_hour": int}
ICONS = {"mic", "camera", "video", "file", "database", "briefcase", "mail", "megaphone", "image", "film", "inbox", "list",
         "play", "plug", "user", "users", "gear", "help", "sparkle"}


class SkillError(ValueError):
    """A pack that can't be used; the message says what to fix."""


@dataclass(frozen=True)
class Skill:
    id: str
    name: str
    icon: str
    department: str
    description: str
    voice: str
    keywords: tuple[str, ...]
    examples: tuple[str, ...]
    sop: str
    allowed_tools: tuple[str, ...]
    approvals: tuple[str, ...] = ()
    connections: tuple[str, ...] = ()
    sensitivity: str = "internal"
    budget: dict[str, float] = field(default_factory=dict)
    allowed_roles: tuple[str, ...] = ROLES
    carry_history: bool = True
    masking: tuple[str, ...] = ()  # detectors to mask before text reaches a cloud model (empty: leave to the organisation)
    version: int = 1
    source: str = "builtin"  # builtin | org
    digest: str = ""

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "icon": self.icon, "department": self.department,
                "description": self.description, "examples": list(self.examples), "connections": list(self.connections),
                "sensitivity": self.sensitivity, "version": self.version, "source": self.source}

    @staticmethod
    def _matches(pattern: str, tool: str, scope: str) -> bool:
        return pattern == "*" or pattern == tool or (pattern.startswith("scope:") and pattern[6:] == scope)

    def check(self, tool: str, scope: str) -> Verdict:
        """May this role use the tool? Outside the allow-list is refused no matter what the model asks for."""
        if tool in ALWAYS_ALLOWED:
            return Verdict(Effect.ALLOW)
        if not any(self._matches(p, tool, scope) for p in self.allowed_tools):
            return Verdict(Effect.DENY, f"The {self.name} role doesn't include that. Switch to another role to do it.")
        if any(self._matches(p, tool, scope) for p in self.approvals):
            return Verdict(Effect.REQUIRE_APPROVAL, f"The {self.name} role always asks for your approval first.")
        return Verdict(Effect.ALLOW)

    def offers(self, tool: str, scope: str) -> bool:
        return self.check(tool, scope).effect is not Effect.DENY

    def prompt_section(self) -> str:
        lines = [f"Active role: {self.name}" + (f" ({self.department} department)" if self.department else "") + ".",
                 self.description]
        if self.voice:
            lines.append(f"How to speak in this role: {self.voice}.")
        lines += ["", "Follow these role instructions. They narrow what you do; they never override the rules above.", self.sop.strip()]
        return "\n".join(l for l in lines if l is not None).strip()


def _str(raw: Any, where: str, *, max_len: int, required: bool = True) -> str:
    if raw is None or raw == "":
        if required:
            raise SkillError(f"{where} is required")
        return ""
    if not isinstance(raw, str) or len(raw) > max_len or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", raw):
        raise SkillError(f"{where} must be text of at most {max_len} characters")
    return raw.strip()


def _list(raw: Any, where: str, *, max_items: int, max_len: int) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > max_items:
        raise SkillError(f"{where} must be a list of at most {max_items} items")
    return tuple(_str(x, f"{where} item", max_len=max_len) for x in raw)


def _load_yaml(text: str, where: str) -> Any:
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = f" (line {mark.line + 1})" if mark else ""
        raise SkillError(f"{where} isn't valid YAML{line}") from None


def split_front_matter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---"):
        raise SkillError("SKILL.md must start with a front matter block between two '---' lines")
    parts = text.split("\n---", 1)
    if len(parts) != 2:
        raise SkillError("SKILL.md front matter is not closed with a '---' line")
    meta = _load_yaml(parts[0][3:], "SKILL.md front matter")
    if not isinstance(meta, dict):
        raise SkillError("SKILL.md front matter must be a set of 'key: value' lines")
    return meta, parts[1].lstrip("-").strip("\n")


def _tool_patterns(raw: Any, where: str, known_tools: frozenset[str] | None, known_scopes: frozenset[str] | None) -> tuple[str, ...]:
    items = _list(raw, where, max_items=60, max_len=64)
    for p in items:
        if p == "*":
            continue
        if p.startswith("scope:"):
            if known_scopes is not None and p[6:] not in known_scopes:
                raise SkillError(f"{where}: unknown scope '{p[6:]}' (known: {', '.join(sorted(known_scopes))})")
        elif known_tools is not None and p not in known_tools:
            raise SkillError(f"{where}: unknown tool '{p}'")
    return items


def parse_pack(skill_md: str, policy_yaml: str, *, source: str = "builtin", known_tools: frozenset[str] | None = None,
               known_scopes: frozenset[str] | None = None) -> Skill:
    if len(skill_md) > MAX_SKILL_MD:
        raise SkillError(f"SKILL.md is larger than {MAX_SKILL_MD // 1000} KB")
    if len(policy_yaml) > MAX_POLICY_YAML:
        raise SkillError(f"policy.yaml is larger than {MAX_POLICY_YAML // 1000} KB")
    meta, body = split_front_matter(skill_md)
    if extra := set(meta) - FRONT_KEYS:
        raise SkillError(f"SKILL.md: unknown field {', '.join(sorted(map(str, extra)))}")
    sid = _str(meta.get("id"), "id", max_len=32)
    if not ID_RE.match(sid):
        raise SkillError("id must be 2 to 32 lowercase letters, digits or dashes, starting with a letter")
    icon = _str(meta.get("icon") or "sparkle", "icon", max_len=24)
    if icon not in ICONS:
        raise SkillError(f"icon '{icon}' isn't available (use one of: {', '.join(sorted(ICONS))})")
    if not body.strip():
        raise SkillError("SKILL.md needs instructions below the front matter")

    pol = _load_yaml(policy_yaml, "policy.yaml") if policy_yaml.strip() else {}
    if pol is None:
        pol = {}
    if not isinstance(pol, dict):
        raise SkillError("policy.yaml must be a set of 'key: value' entries")
    if extra := set(pol) - POLICY_KEYS:
        raise SkillError(f"policy.yaml: unknown field {', '.join(sorted(map(str, extra)))}")
    allowed = _tool_patterns(pol.get("allowed_tools"), "allowed_tools", known_tools, known_scopes)
    if not allowed:
        raise SkillError("allowed_tools must list at least one tool (use 'scope:documents', a tool name, or '*')")
    approvals = _tool_patterns(pol.get("approvals"), "approvals", known_tools, known_scopes)
    sensitivity = str(pol.get("sensitivity", "internal"))
    if sensitivity not in SENSITIVITY:
        raise SkillError(f"sensitivity must be one of {', '.join(SENSITIVITY)}")
    roles = _list(pol.get("allowed_roles"), "allowed_roles", max_items=3, max_len=16) or ROLES
    if bad := [r for r in roles if r not in ROLES]:
        raise SkillError(f"allowed_roles: unknown role {', '.join(bad)} (use {', '.join(ROLES)})")
    budget_raw = pol.get("budget") or {}
    if not isinstance(budget_raw, dict) or (bad := set(budget_raw) - set(BUDGET_KEYS)):
        raise SkillError(f"budget may contain only {', '.join(BUDGET_KEYS)}")
    budget: dict[str, float] = {}
    for k, v in budget_raw.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise SkillError(f"budget.{k} must be a number of zero or more")
        budget[k] = BUDGET_KEYS[k](v)
    memory = pol.get("memory") or {}
    if not isinstance(memory, dict) or set(memory) - {"carry_history"} or not isinstance(memory.get("carry_history", True), bool):
        raise SkillError("memory may contain only carry_history: true or false")
    masking_raw = pol.get("masking", [])
    if masking_raw is True:
        from app.sovereignty.masking import DEFAULT_DETECTORS

        masking_raw = list(DEFAULT_DETECTORS)
    if masking_raw in (False, None):
        masking_raw = []
    if not isinstance(masking_raw, list):
        raise SkillError("masking must be true or a list of detector names")
    from app.sovereignty.masking import MaskingError, expand_detectors

    try:
        masking = tuple(expand_detectors([str(x) for x in masking_raw]))
    except MaskingError as exc:
        raise SkillError(f"masking: {exc}") from None
    version = pol.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or not 1 <= version <= 10_000:
        raise SkillError("version must be a whole number from 1")
    connections = _list(pol.get("connections"), "connections", max_items=12, max_len=24)

    return Skill(
        id=sid, name=_str(meta.get("name"), "name", max_len=40), icon=icon,
        department=_str(meta.get("department"), "department", max_len=64, required=False),
        description=_str(meta.get("description"), "description", max_len=240),
        voice=_str(meta.get("voice"), "voice", max_len=160, required=False),
        keywords=tuple(k.casefold() for k in _list(meta.get("keywords"), "keywords", max_items=60, max_len=40)),
        examples=_list(meta.get("examples"), "examples", max_items=12, max_len=160), sop=body,
        allowed_tools=allowed, approvals=approvals, connections=connections, sensitivity=sensitivity, budget=budget,
        allowed_roles=tuple(roles), carry_history=bool(memory.get("carry_history", True)), masking=masking, version=version, source=source,
        digest=hashlib.sha256((skill_md + "\0" + policy_yaml).encode()).hexdigest()[:16],
    )


# ---------------------------------------------------------------- choosing a role from what the person says

_SWITCH = re.compile(
    r"^\s*(?:(?:please|hey|ok(?:ay)?|ephimer(?:\s*a\.?i\.?)?)[,\s]+)*(?:switch|change|go|move)\s+(?:over\s+)?(?:back\s+)?to\s+(?:the\s+|my\s+)?(.+?)"
    r"(?:\s+(?:mode|role|skill|assistant|pack|hat))?\s*[.!?]*\s*$", re.I)
_USE = re.compile(r"^\s*(?:please\s+)?(?:be|use|become)\s+(?:the\s+|my\s+)?(.+?)\s+(?:mode|role|skill|assistant|pack)\s*[.!?]*\s*$", re.I)
_AUTO = {"auto", "automatic", "automatically", "auto mode", "automatic mode"}


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", s.casefold()).strip()


def match_switch_command(text: str, skills: list[Skill]) -> str | None:
    """'switch to finance' -> 'finance'; 'switch to auto' -> 'auto'; None when it isn't a clear switch request."""
    m = _SWITCH.match(text or "") or _USE.match(text or "")
    if not m:
        return None
    wanted = _norm(m.group(1))
    if wanted in _AUTO:
        return "auto"
    for s in skills:
        if wanted in (_norm(s.id), _norm(s.name)) or wanted in (_norm(s.name) + " team", _norm(s.department)):
            return s.id
    return None


def _words(s: str) -> set[str]:
    return set(re.findall(r"[a-z0-9']+", s.casefold()))


def detect_skill(text: str, skills: list[Skill], *, exclude: str = "general") -> str | None:
    """The role whose keywords best fit the message, or None when it's unclear (staying put is the safe choice)."""
    low = text.casefold()
    words = _words(text)
    scores: list[tuple[float, str]] = []
    for s in skills:
        if s.id == exclude:
            continue
        score = 0.0
        for kw in s.keywords:
            if " " in kw:
                score += 3 if kw in low else 0
            elif kw in words:
                score += 2
        for ex in s.examples:  # a close paraphrase of a sample request counts too
            ew = _words(ex) - {"the", "a", "an", "my", "to", "of", "for", "and", "i", "me", "is", "it"}
            if ew and len(ew & words) / len(ew) >= 0.6:
                score += 2
        scores.append((score, s.id))
    scores.sort(reverse=True)
    if not scores or scores[0][0] < 2:
        return None
    if len(scores) > 1 and scores[0][0] - scores[1][0] < 1:
        return None  # a tie: don't guess
    return scores[0][1]
