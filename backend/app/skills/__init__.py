"""Role packs ("skills"): a SKILL.md (what the role is and how it works) plus a policy.yaml (what it may do)."""

from app.skills.manifest import (  # noqa: F401
    ALWAYS_ALLOWED, Skill, SkillError, detect_skill, match_switch_command, parse_pack,
)
from app.skills.registry import SkillRegistry  # noqa: F401
