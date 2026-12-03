"""Per-conversation data sovereignty: the highest sensitivity seen so far, and which model may be used because of it.

Mixed into `Session`. The level only goes up during a conversation (restricted data can't be "forgotten" by the model),
until the person starts a new one. At the restricted level only the local model is used for chat, camera frames, speech
in and speech out, and tools that would send content to an outside service are refused. If the local model isn't there
the turn is refused with an explanation; it is never quietly sent to the cloud.
"""

from typing import Any

from app.router.types import LocalModelRequired
from app.sovereignty import INTERNAL, PUBLIC, RESTRICTED, MaskedLLM, Masker, higher
from app.sovereignty.masking import MaskingError

EGRESS_SCOPES = frozenset({"media"})  # tools whose input is sent to an outside generation service


class SovereignMixin:
    state: Any
    principal: Any
    guest: bool

    taint: str = PUBLIC
    _masker: Masker | None = None
    _masker_key: Any = None
    _announced: str = ""

    async def _policy(self) -> Any:
        return await self.state.orgs.policy(self.principal.org_id)

    async def level(self) -> str:
        """The sensitivity this conversation has to be treated at right now."""
        if self.guest or self.principal is None:
            return INTERNAL
        policy = await self._policy()
        return higher(higher(policy.floor, self.state.sovereignty.skill_level(self.skill, policy)), self.taint)

    async def level_for_call(self, scope: str) -> str:
        """The level for one tool call: the conversation's level, or the source's own if that is higher (so the call
        itself already stays local when it will read restricted data)."""
        if self.guest or self.principal is None:
            return INTERNAL
        policy = await self._policy()
        return higher(await self.level(), await self.state.sovereignty.source_level(self.user_id, scope, policy))

    async def note_result(self, tool_name: str, scope: str) -> None:
        """A tool returned data: if its source is more sensitive than the conversation so far, the conversation now is."""
        if self.guest or self.principal is None:
            return
        policy = await self._policy()
        src = await self.state.sovereignty.source_level(self.user_id, scope, policy)
        if src != RESTRICTED or self.taint == RESTRICTED:  # only restricted data changes what the conversation may do
            return
        self.taint = src
        await self.state.guardrails.trail.write(
            user_id=self.user_id, session_id=self.id, action="sovereignty.taint", decision="auto", status="ok",
            params={"level": src, "tool": tool_name}, detail="Conversation now holds data at this level.")
        await self._announce_level()

    async def _announce_level(self) -> None:
        """Tell the person (once per change) when the conversation becomes, or stops being, local-only."""
        level = await self.level()
        local, was_local = level == RESTRICTED, self._announced == RESTRICTED
        self._announced = level
        if local == was_local:
            return
        await self.conn.send_json({
            "type": "sensitivity", "level": level, "local_only": local,
            "text": ("This conversation now holds restricted data, so I'll only use the local model and no outside services."
                     if local else "")})

    async def reset_conversation(self) -> None:
        self.history.clear()
        self.scratch.clear()
        self.taint, self._masker, self._masker_key = PUBLIC, None, None
        await self._announce_level()

    # ---------------------------------------------------------------- choosing the model

    async def _masker_for(self) -> Masker | None:
        cfg = self.state.sovereignty.masking_config(await self._policy(), self.skill)
        if cfg is None:
            return None
        key = repr(cfg)
        if self._masker is None or self._masker_key != key:
            try:
                self._masker, self._masker_key = Masker(*cfg), key
            except MaskingError:
                self._masker = None  # an invalid stored rule must not take the assistant down; masking stays off and is logged
                return None
        return self._masker

    async def llm_for(self, modality: str) -> Any:
        """The chat adapter that may be used for this turn. Raises LocalModelRequired at the restricted level when no
        local model can serve it."""
        router, level = self.state.router, await self.level()
        await self._announce_level()
        if level == RESTRICTED:
            return await router.get(self.user_id, modality, local_only=True)
        llm = await router.get(self.user_id, modality)
        masker = await self._masker_for()
        if masker is not None and masker.active and llm.provider != "local":
            return MaskedLLM(llm, masker)
        return llm

    async def speech_adapter(self, modality: str) -> Any | None:
        """STT or TTS honouring the level. None means "don't speak" (restricted and no local voice)."""
        if await self.level() == RESTRICTED:
            try:
                return await self.state.router.get(self.user_id, modality, local_only=True)
            except LocalModelRequired:
                if modality == "stt":
                    raise
                return None
        return await self.state.router.get(self.user_id, modality)
