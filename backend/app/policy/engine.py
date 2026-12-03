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

from app.sovereignty.levels import LEVELS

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
    # Data sovereignty: sensitivity per kind of source, a floor for everyone, and masking for cloud models.
    sources: dict[str, str] = field(default_factory=dict)
    floor: str = "public"
    masking: dict[str, Any] = field(default_factory=dict)
    finance: dict[str, Any] = field(default_factory=dict)  # three-way match tolerances and where orders are read from


def _parse_sovereignty(raw: Any, policy: "Policy") -> None:
    from app.sovereignty.levels import LEVELS
    from app.sovereignty.masking import MAX_CUSTOM_PATTERNS, MaskingError, check_custom_pattern, expand_detectors

    if not isinstance(raw, dict) or set(raw) - {"sources", "floor", "masking"}:
        raise PolicyError("sovereignty may contain only sources, floor and masking")
    sources = raw.get("sources") or {}
    if not isinstance(sources, dict) or any(not isinstance(k, str) or v not in LEVELS for k, v in sources.items()):
        raise PolicyError(f"sovereignty.sources must map a source (documents, database, erp, cloud, email, social) to {', '.join(LEVELS)}")
    policy.sources = dict(sources)
    floor = raw.get("floor", "public")
    if floor not in LEVELS:
        raise PolicyError(f"sovereignty.floor must be one of {', '.join(LEVELS)}")
    policy.floor = floor
    masking = raw.get("masking") or {}
    if not isinstance(masking, dict) or set(masking) - {"enabled", "detectors", "patterns"}:
        raise PolicyError("sovereignty.masking may contain only enabled, detectors, patterns")
    if not isinstance(masking.get("enabled", False), bool):
        raise PolicyError("sovereignty.masking.enabled must be true or false")
    dets = masking.get("detectors")
    patterns = masking.get("patterns") or []
    try:
        if dets is not None:
            if not isinstance(dets, list) or not all(isinstance(d, str) for d in dets):
                raise MaskingError("detectors must be a list of names")
            expand_detectors(dets)
        if not isinstance(patterns, list) or len(patterns) > MAX_CUSTOM_PATTERNS:
            raise MaskingError(f"patterns must be a list of at most {MAX_CUSTOM_PATTERNS}")
        for p in patterns:
            if not isinstance(p, dict) or set(p) - {"name", "regex"}:
                raise MaskingError("each pattern needs a name and a regex")
            check_custom_pattern(p.get("name", ""), p.get("regex", ""))
    except MaskingError as exc:
        raise PolicyError(f"sovereignty.masking: {exc}") from None
    policy.masking = {"enabled": bool(masking.get("enabled", False)), **({"detectors": dets} if dets is not None else {}),
                      "patterns": patterns}


def _parse_finance(raw: Any, policy: "Policy") -> None:
    from app.dbs.validate import SqlRejected, check_read

    if not isinstance(raw, dict) or set(raw) - {"tolerances", "source"}:
        raise PolicyError("finance may contain only tolerances and source")
    tolerances = raw.get("tolerances") or {}
    if not isinstance(tolerances, dict) or set(tolerances) - {"price_pct", "qty_pct", "amount_abs"} or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in tolerances.values()):
        raise PolicyError("finance.tolerances may contain price_pct, qty_pct, amount_abs as numbers of zero or more")
    if any(tolerances.get(k, 0) > 25 for k in ("price_pct", "qty_pct")):
        raise PolicyError("finance.tolerances: percentages above 25 would approve almost anything")
    source = raw.get("source")
    if source is not None:
        if not isinstance(source, dict) or set(source) - {"connection", "po_sql", "grn_sql"}:
            raise PolicyError("finance.source may contain only connection, po_sql, grn_sql")
        if not isinstance(source.get("connection", ""), str):
            raise PolicyError("finance.source.connection must be a connection name")
        for key in ("po_sql", "grn_sql"):
            sql = source.get(key)
            if not isinstance(sql, str) or "{po_number}" not in sql or len(sql) > 4000:
                raise PolicyError(f"finance.source.{key} must be a query containing {{po_number}}")
            if "'{po_number}'" in sql or '"{po_number}"' in sql:
                raise PolicyError(f"finance.source.{key}: write {{po_number}} without quotes; they are added for you")
            try:
                check_read(sql.replace("{po_number}", "'X'"), None)
            except SqlRejected as exc:
                raise PolicyError(f"finance.source.{key}: {exc}") from None
    if tolerances or source:
        policy.finance = {"tolerances": tolerances, **({"source": source} if source else {})}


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
    if extra := set(raw) - {"budgets", "tools", "skills", "sovereignty", "finance"}:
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
        if not isinstance(rule, dict) or set(rule) - {"enabled", "roles", "departments", "sensitivity"}:
            raise PolicyError(f"{where} may contain only enabled, roles, departments")
        if "sensitivity" in rule and rule["sensitivity"] not in LEVELS:
            raise PolicyError(f"{where}.sensitivity must be one of {', '.join(LEVELS)}")
        if not isinstance(rule.get("enabled", True), bool):
            raise PolicyError(f"{where}.enabled must be true or false")
        policy.skills[str(sid)] = {
            **({"sensitivity": rule["sensitivity"]} if "sensitivity" in rule else {}),
            "enabled": rule.get("enabled", True), "roles": _names(rule.get("roles"), f"{where}.roles", ROLES),
            "departments": [d.casefold() for d in _names(rule.get("departments"), f"{where}.departments")],
        }
    _parse_sovereignty(raw.get("sovereignty") or {}, policy)
    _parse_finance(raw.get("finance") or {}, policy)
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
    return {"budgets": {"roles": policy.budgets_roles, "departments": policy.budgets_departments}, "tools": policy.tools, "skills": policy.skills,
            "sovereignty": {"sources": policy.sources, "floor": policy.floor, "masking": policy.masking},
            "finance": policy.finance}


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
