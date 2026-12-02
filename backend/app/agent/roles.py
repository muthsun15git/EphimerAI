"""Role switching for a conversation: which pack is active, how it is chosen, and what it changes.

Mixed into `Session`. The active role narrows the tools the model is offered (and guardrails refuse anything outside
them), adds the role's instructions to the system prompt, can lower the budgets, and can start the conversation fresh.
"""

from typing import Any

from app.policy.engine import skill_allowed
from app.skills import Skill, detect_skill, match_switch_command


class RolesMixin:
    state: Any
    principal: Any
    guest: bool

    skill: Skill | None = None
    skill_mode: str = "manual"  # "auto" picks a role from what is said; "manual" stays where the person put it
    _base_limits: Any = None

    async def available_skills(self) -> list[Skill]:
        """The role packs this person may use, default first."""
        if self.guest or self.principal is None or getattr(self.state, "skills", None) is None:
            return []
        who = self.principal
        policy = await self.state.orgs.policy(who.org_id)
        skills = [s for s in self.state.skills.all(who.org_id).values() if skill_allowed(who, s.id, s.allowed_roles, policy)]
        default = self.state.skills.default(who.org_id).id
        return sorted(skills, key=lambda s: (s.id != default, s.name.casefold()))

    async def init_skill(self) -> None:
        skills = await self.available_skills()
        if skills and self.skill is None:
            self.skill = skills[0]
            self._apply_skill_limits()

    def _apply_skill_limits(self) -> None:
        """The role may lower the person's budgets (never raise them); switching back restores them."""
        base, skill, budget = self._base_limits, self.skill, self.budget
        if base is None:
            self._base_limits = base = (budget.token_limit, budget.cost_limit_usd, self.actions_per_hour)
        tokens, cost, per_hour = base
        if skill is not None:
            tokens = int(min(tokens, skill.budget.get("session_tokens", tokens)))
            cost = float(min(cost, skill.budget.get("session_cost_usd", cost)))
            per_hour = int(min(per_hour, skill.budget.get("actions_per_hour", per_hour)))
        budget.token_limit, budget.cost_limit_usd, self.actions_per_hour = tokens, cost, per_hour

    async def skill_event(self, reason: str) -> dict[str, Any]:
        skills = await self.available_skills()
        return {"type": "skill_changed", "skill": self.skill.public() if self.skill else None, "mode": self.skill_mode,
                "reason": reason, "skills": [s.public() for s in skills]}

    async def set_skill(self, choice: str, *, reason: str = "manual") -> Skill | None:
        """Switch to a role id, or to 'auto'. Returns the active role, or None when the choice isn't available."""
        skills = await self.available_skills()
        if choice == "auto":
            self.skill_mode = "auto"
            await self.conn.send_json(await self.skill_event(reason))
            return self.skill
        target = next((s for s in skills if s.id == choice), None)
        if target is None:
            return None
        self.skill_mode = "manual"
        await self._enter(target, reason)
        return target

    async def _enter(self, target: Skill, reason: str) -> None:
        changed = self.skill is None or self.skill.id != target.id
        self.skill = target
        self._apply_skill_limits()
        if changed and not target.carry_history:
            self.history.clear()  # this role starts fresh; its instructions say nothing about the earlier conversation
        await self.conn.send_json(await self.skill_event(reason))

    async def route_by_words(self, text: str) -> str | None:
        """Handle 'switch to finance' and Auto mode before the model is called. Returns a line to say if the person
        asked for a switch (and the turn should end there), else None."""
        skills = await self.available_skills()
        if not skills:
            return None
        wanted = match_switch_command(text, skills)
        if wanted is not None:
            if wanted == "auto":
                await self.set_skill("auto", reason="command")
                return "Okay, I'll pick the right role for each request."
            await self.set_skill(wanted, reason="command")
            return f"Switched to {self.skill.name}. How can I help?"
        if self.skill_mode == "auto":
            guess = detect_skill(text, skills)
            if guess and (self.skill is None or guess != self.skill.id):
                target = next(s for s in skills if s.id == guess)
                await self._enter(target, "auto")
                await self.conn.send_json({"type": "notice", "text": f"This looks like a {target.name} task, so I switched to {target.name}."})
        return None
