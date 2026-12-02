"""Authorisation: who may do what, and the limits that apply to them. Enforced in code, never in prompts."""

from app.policy.engine import (  # noqa: F401
    ADMIN_ROLES, ROLES, Effect, Limits, Policy, PolicyError, Principal, Verdict, evaluate, limits_for, parse_policy, skill_allowed,
)
