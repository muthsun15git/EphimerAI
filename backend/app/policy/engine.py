"""The policy engine: pure functions over a person's role and the organisation's rules.

`evaluate(principal, tool, policy)` answers allow / require_approval / deny for one action. `limits_for` gives the
budgets that apply to a person: the most specific rule wins (department, then role, then the organisation default) and
the server-wide settings are always a ceiling that no rule can raise.

Rules live in `Organization.policy` as plain JSON, validated by `parse_policy` so a typo is rejected when an admin saves
rather than silently ignored when it matters:

    {"budgets": {"roles": {"member": {"session_tokens": 50000, "session_cost_usd": 0.5, "actions_per_hour": 5}},
                 "departments": {"Finance": {"session_cost_usd": 3}}},
     "tools":   [{"match": "scope:erp", "roles": ["member"], "effect": "require_approval"},
                 {"match": "send_email", "departments": ["Sales"], "effect": "deny"}]}

A tool rule applies when `match` fits the tool (a tool name, `scope:<scope>` or `*`) and the person's role and department
are listed (an empty or missing list means everyone). Several rules can apply: deny beats require_approval beats allow.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

ROLES = ("owner", "admin", "member")
ADMIN_ROLES = ("owner", "admin")
BUDGET_KEYS = {"session_tokens": int, "session_cost_usd": float, "actions_per_hour": int}
MAX_RULES = 100


class PolicyError(ValueError):
    pass


class Effect(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


_RANK = {Effect.ALLOW: 0, Effect.REQUIRE_APPROVAL: 1, Effect.DENY: 2}


@dataclass(frozen=True)
class Principal:
    user_id: str
    org_id: str
    role: str = "member"
    department: str = ""

    @property
    def is_admin(self) -> bool:
        return self.role in ADMIN_ROLES


@dataclass(frozen=True)
class Limits:
    session_tokens: int
    session_cost_usd: float
    actions_per_hour: int


@dataclass(frozen=True)
class Verdict:
    effect: Effect
    reason: str = ""
    # Reserved for later phases (mask PII, local model only); carried now so callers already handle them.
    obligations: tuple[str, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.effect is not Effect.DENY


@dataclass
class Policy:
    budgets_roles: dict[str, dict[str, float]] = field(default_factory=dict)
    budgets_departments: dict[str, dict[str, float]] = field(default_factory=dict)
    tools: list[dict[str, Any]] = field(default_factory=list)
    # Who may use which role pack: {skill id: {"enabled": bool, "roles": [...], "departments": [...]}}
    skills: dict[str, dict[str, Any]] = field(default_factory=dict)


def _budget(raw: Any, where: str) -> dict[str, float]:
    if not isinstance(raw, dict):
        raise PolicyError(f"{where} must be an object")
    out: dict[str, float] = {}
    for key, value in raw.items():
        if key not in BUDGET_KEYS:
            raise PolicyError(f"{where}: unknown limit '{key}' (use {', '.join(BUDGET_KEYS)})")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise PolicyError(f"{where}.{key} must be a number of zero or more")
        out[key] = BUDGET_KEYS[key](value)
    return out


def _names(raw: Any, where: str, allowed: tuple[str, ...] | None = None) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(x, str) and 0 < len(x) <= 64 for x in raw):
        raise PolicyError(f"{where} must be a list of names")
    if allowed and (bad := [x for x in raw if x not in allowed]):
        raise PolicyError(f"{where}: unknown {', '.join(bad)} (use {', '.join(allowed)})")
    return raw


def parse_policy(raw: Any) -> Policy:
    """Validate stored or submitted rules. Raises PolicyError with a message an admin can act on."""
    if raw in (None, {}):
        return Policy()
    if not isinstance(raw, dict):
        raise PolicyError("The policy must be an object")
    if extra := set(raw) - {"budgets", "tools", "skills"}:
        raise PolicyError(f"Unknown section: {', '.join(sorted(extra))}")
    policy = Policy()
    budgets = raw.get("budgets") or {}
    if not isinstance(budgets, dict) or set(budgets) - {"roles", "departments"}:
        raise PolicyError("budgets may contain only 'roles' and 'departments'")
    for role, limits in (budgets.get("roles") or {}).items():
        if role not in ROLES:
            raise PolicyError(f"budgets.roles: unknown role '{role}' (use {', '.join(ROLES)})")
        policy.budgets_roles[role] = _budget(limits, f"budgets.roles.{role}")
    for dept, limits in (budgets.get("departments") or {}).items():
        if not isinstance(dept, str) or not 0 < len(dept) <= 64:
            raise PolicyError("budgets.departments: names must be 1 to 64 characters")
        policy.budgets_departments[dept.casefold()] = _budget(limits, f"budgets.departments.{dept}")
    skills = raw.get("skills") or {}
    if not isinstance(skills, dict) or len(skills) > MAX_RULES:
        raise PolicyError("skills must be an object keyed by role-pack id")
    for sid, rule in skills.items():
        where = f"skills.{sid}"
        if not isinstance(rule, dict) or set(rule) - {"enabled", "roles", "departments"}:
            raise PolicyError(f"{where} may contain only enabled, roles, departments")
        if not isinstance(rule.get("enabled", True), bool):
            raise PolicyError(f"{where}.enabled must be true or false")
        policy.skills[str(sid)] = {
            "enabled": rule.get("enabled", True), "roles": _names(rule.get("roles"), f"{where}.roles", ROLES),
            "departments": [d.casefold() for d in _names(rule.get("departments"), f"{where}.departments")],
        }
    rules = raw.get("tools") or []
    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise PolicyError(f"tools must be a list of at most {MAX_RULES} rules")
    for i, rule in enumerate(rules, 1):
        where = f"tools[{i}]"
        if not isinstance(rule, dict) or set(rule) - {"match", "roles", "departments", "effect"}:
            raise PolicyError(f"{where} may contain only match, roles, departments, effect")
        match = rule.get("match")
        if not isinstance(match, str) or not (match == "*" or match.removeprefix("scope:")):
            raise PolicyError(f"{where}.match must be a tool name, scope:<name> or *")
        try:
            effect = Effect(rule.get("effect"))
        except ValueError:
            raise PolicyError(f"{where}.effect must be allow, require_approval or deny") from None
        policy.tools.append({
            "match": match, "effect": effect.value, "roles": _names(rule.get("roles"), f"{where}.roles", ROLES),
            "departments": [d.casefold() for d in _names(rule.get("departments"), f"{where}.departments")],
        })
    return policy


def dump_policy(policy: Policy) -> dict[str, Any]:
    return {"budgets": {"roles": policy.budgets_roles, "departments": policy.budgets_departments}, "tools": policy.tools, "skills": policy.skills}


def _applies(rule: dict[str, Any], who: Principal, tool: str, scope: str) -> bool:
    match = rule["match"]
    if not (match == "*" or match == tool or (match.startswith("scope:") and match[6:] == scope)):
        return False
    if rule["roles"] and who.role not in rule["roles"]:
        return False
    return not rule["departments"] or who.department.casefold() in rule["departments"]


def evaluate(who: Principal, tool: str, scope: str, policy: Policy, *, skill: str | None = None) -> Verdict:
    """Decide whether `who` may run `tool`. `skill` is accepted now so the skills engine can narrow it later."""
    verdict = Verdict(Effect.ALLOW)
    for rule in policy.tools:
        if not _applies(rule, who, tool, scope):
            continue
        effect = Effect(rule["effect"])
        if _RANK[effect] > _RANK[verdict.effect]:
            reason = ("Your organisation doesn't allow this action for your role or department."
                      if effect is Effect.DENY else "Your organisation requires your approval for this action.")
            verdict = Verdict(effect, reason)
    return verdict


def skill_allowed(who: Principal, skill_id: str, pack_roles: tuple[str, ...], policy: Policy) -> bool:
    """May this person use this role pack? The pack's own allowed_roles and the organisation's rule must both agree."""
    if who.role not in pack_roles:
        return False
    rule = policy.skills.get(skill_id)
    if rule is None:
        return True
    if not rule["enabled"] or (rule["roles"] and who.role not in rule["roles"]):
        return False
    return not rule["departments"] or who.department.casefold() in rule["departments"]


def limits_for(who: Principal, policy: Policy, ceiling: Limits) -> Limits:
    """The budgets for this person: department rule over role rule over the ceiling, never above the ceiling."""
    merged: dict[str, float] = {}
    merged.update(policy.budgets_roles.get(who.role, {}))
    merged.update(policy.budgets_departments.get(who.department.casefold(), {}))
    return Limits(
        session_tokens=int(min(merged.get("session_tokens", ceiling.session_tokens), ceiling.session_tokens)),
        session_cost_usd=float(min(merged.get("session_cost_usd", ceiling.session_cost_usd), ceiling.session_cost_usd)),
        actions_per_hour=int(min(merged.get("actions_per_hour", ceiling.actions_per_hour), ceiling.actions_per_hour)),
    )
