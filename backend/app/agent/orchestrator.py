"""Realtime agent loop for one WebSocket session.

Turn flow:  utterance audio -> STT -> LLM (with latest camera frame + tools)
            -> streamed text deltas -> sentence chunks -> TTS audio frames.

Every tool call runs through Guardrails (allow-list, budget, rate limit,
HITL approval for mutating actions, audit). A new utterance or an explicit
`interrupt` cancels the running turn (barge-in) and keeps history valid.
"""

import asyncio
import base64
import binascii
import logging
import time
import uuid
from collections import deque
from typing import TYPE_CHECKING, Any
from zoneinfo import available_timezones

from app import usage
from app.agent.prompts import build_system_prompt
from app.agent.roles import RolesMixin
from app.agent.sovereign import SovereignMixin
from app.agent.tools import ToolContext, ToolRegistry, tool_env
from app.sovereignty import RESTRICTED
from app.agent.voice import SentenceChunker, pcm16_stats, pcm16_to_wav, speakable
from app.onboarding import GUEST_GREETING, Move, Onboarding, greeting_for, interpret
from app.router.providers.base import TTS_SAMPLE_RATE
from app.router.types import (
    ChatDone,
    ChatResult,
    ImagePart,
    LocalModelRequired,
    Message,
    ProviderError,
    TextDelta,
    TextPart,
    ToolCall,
    ToolResult,
    Usage,
    validate_tool_args,
)
from app.security.guardrails import ActionContext, ActionDenied, BudgetExceeded, SessionBudget

if TYPE_CHECKING:
    from app.realtime import Connection, Hub

log = logging.getLogger(__name__)

MAX_TOOL_STEPS = 6
MAX_HISTORY_MESSAGES = 40
MAX_REPLY_TOKENS = 2048
MAX_AUDIO_BYTES = 16_000 * 2 * 90  # 90 s of 16 kHz PCM16
MAX_FRAME_BYTES = 4 * 1024 * 1024
# Continuous sampling: a frame younger than this rides along with the next turn.
SAMPLED_FRAME_MAX_AGE_S = 6.0
# A guest (someone who only entered the setup code) can only run the scripted account setup, never the model.
GUEST_MESSAGES = {"ping", "settings", "greet", "onboarding", "text", "audio_start", "audio_end", "audio_cancel", "interrupt"}
GUEST_MAX_TURNS = 30  # spoken/typed replies per guest session, to cap speech-provider use


class Session(RolesMixin, SovereignMixin):
    def __init__(self, state: Any, user_id: str, conn: "Connection", hub: "Hub", *, guest: bool = False,
                 principal: Any = None, limits: Any = None):
        self.state = state
        self.principal = principal  # the organisation role and department this person acts under
        self.user_id = user_id
        self.guest = guest
        self.flow = Onboarding() if guest else None
        self.guest_turns = 0
        self.conn = conn
        self.hub = hub
        self.id = uuid.uuid4().hex
        self.actions_per_hour = limits.actions_per_hour if limits else state.settings.mutating_actions_per_hour
        self.budget = SessionBudget(limits.session_tokens if limits else state.settings.session_token_budget,
                                    limits.session_cost_usd if limits else state.settings.session_cost_budget_usd)
        self.history: list[Message] = []
        self.scratch: dict[str, Any] = {}  # tool results kept server-side for this conversation
        self.tools: ToolRegistry = state.tools

        # client preferences
        self.tts_enabled = True
        self.voice: str | None = None
        self.language: str | None = None
        self.timezone = "UTC"

        # camera
        self.frame: ImagePart | None = None
        self.frame_at = 0.0
        self.frame_is_snapshot = False
        self.frame_pending = False  # captured since the last turn

        # utterance being received
        self._audio: bytearray | None = None
        self._audio_mime = "audio/pcm"
        self._audio_rate = 16_000

        self._turn: asyncio.Task | None = None
        self._background: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- inbound

    async def on_json(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if self.guest and kind not in GUEST_MESSAGES:
            await self._error("account_required", "Please set up your account first.")
            return
        if kind == "ping":
            await self.conn.send_json({"type": "pong", "t": msg.get("t")})
        elif kind == "settings":
            self.tts_enabled = bool(msg.get("tts", self.tts_enabled))
            self.voice = msg.get("voice") or self.voice
            self.language = msg.get("language") or self.language
            if isinstance(zone := msg.get("timezone"), str) and zone in available_timezones():
                self.timezone = zone
        elif kind == "text":
            text = str(msg.get("text", "")).strip()
            if text:
                self.start_turn(text=text)
        elif kind == "audio_start":
            self._audio = bytearray()
            self._audio_mime = str(msg.get("mime", "audio/pcm"))
            self._audio_rate = int(msg.get("sample_rate", 16_000))
        elif kind == "audio_end":
            audio, self._audio = self._audio, None
            if audio:
                self.start_turn(audio=bytes(audio))
        elif kind == "audio_cancel":
            self._audio = None
        elif kind == "greet":
            self.start_scripted(self._greet(msg.get("hour"), bool(msg.get("speak", True))))
        elif kind == "onboarding":
            self.start_scripted(self._onboarding_action(str(msg.get("action", ""))))
        elif kind == "reset":
            await self.reset_conversation()
        elif kind == "skill":
            if await self.set_skill(str(msg.get("skill", ""))[:40]) is None and msg.get("skill") != "auto":
                await self._error("unknown_role", "That role isn't available to you.")
        elif kind == "frame":
            await self._on_frame(msg)
        elif kind == "interrupt":
            await self.interrupt()
        elif kind == "approval_response":
            approval_id = str(msg.get("approval_id", ""))
            edited = msg.get("params") if isinstance(msg.get("params"), dict) else None
            approved = bool(msg.get("approved"))
            guardrails = self.state.guardrails
            if guardrails.gate.is_live(approval_id):  # the turn that asked is waiting: answering is instant
                await self._answer_approval(approval_id, approved, edited)
            else:  # parked or left over from a restart: approving runs the action now, so don't block the socket
                task = asyncio.create_task(self._answer_approval(approval_id, approved, edited))
                self._background.add(task)
                task.add_done_callback(self._background.discard)
        else:
            await self._error("unsupported", f"Unsupported message type: {kind}")

    async def on_bytes(self, data: bytes) -> None:
        if self._audio is None:
            return
        if len(self._audio) + len(data) > MAX_AUDIO_BYTES:
            self._audio = None
            await self._error("audio_too_long", "That recording was too long; please keep it under 90 seconds.")
            return
        self._audio += data

    async def _on_frame(self, msg: dict[str, Any]) -> None:
        try:
            data = base64.b64decode(str(msg.get("data", "")), validate=True)
        except (binascii.Error, ValueError):
            await self._error("bad_frame", "Camera frame was not valid base64.")
            return
        if not data or len(data) > MAX_FRAME_BYTES:
            await self._error("bad_frame", "Camera frame is empty or larger than 4 MB.")
            return
        media_type = str(msg.get("mime", "image/jpeg"))
        if media_type not in ("image/jpeg", "image/png", "image/webp"):
            await self._error("bad_frame", "Camera frames must be JPEG, PNG or WebP.")
            return
        self.frame = ImagePart(data, media_type)
        self.frame_at = time.monotonic()
        self.frame_is_snapshot = msg.get("source") == "snapshot"
        self.frame_pending = True
        if self.frame_is_snapshot:
            await self.conn.send_json({"type": "frame_ack", "bytes": len(data)})

    # ---------------------------------------------------------------- turns

    def start_turn(self, *, text: str | None = None, audio: bytes | None = None) -> None:
        previous = self._turn
        turn_id = uuid.uuid4().hex[:12]
        self._turn = asyncio.create_task(self._run_turn(turn_id, previous, text, audio))

    async def interrupt(self) -> None:
        if self._turn and not self._turn.done():
            self._turn.cancel()
            await asyncio.gather(self._turn, return_exceptions=True)
        await self.conn.send_json({"type": "tts_stop"})

    async def close(self) -> None:
        if self._turn and not self._turn.done():
            self._turn.cancel()
            await asyncio.gather(self._turn, return_exceptions=True)

    async def _run_turn(self, turn_id: str, previous: asyncio.Task | None, text: str | None, audio: bytes | None) -> None:
        if previous and not previous.done():  # barge-in: the newest request wins
            previous.cancel()
            await asyncio.gather(previous, return_exceptions=True)
            await self.conn.send_json({"type": "tts_stop"})
        try:
            if self.guest:
                self.guest_turns += 1
                if self.guest_turns > GUEST_MAX_TURNS:
                    await self._error("limit", "That's enough talking for now. Please use the buttons to finish setting up.", turn_id)
                    return
            if audio is not None:
                await self._status("transcribing", turn_id)
                text = await self._transcribe(audio, turn_id)
                await self.conn.send_json({"type": "transcript", "turn_id": turn_id, "role": "user", "text": text, "final": True})
                if not text:
                    await self._status("idle", turn_id)
                    return
            else:
                await self.conn.send_json({"type": "transcript", "turn_id": turn_id, "role": "user", "text": text, "final": True, "typed": True})
            if self.guest:
                await self._guest_turn(turn_id, text or "")
            else:
                with usage.task("chat", turn_id):
                    await self._respond(turn_id, text or "")
        except asyncio.CancelledError:
            await self.conn.send_json({"type": "turn_cancelled", "turn_id": turn_id})
            raise
        except BudgetExceeded as exc:
            await self._error("budget_exceeded", str(exc), turn_id)
        except LocalModelRequired as exc:
            await self._blocked(exc, turn_id)
        except ProviderError as exc:
            await self._error("provider_error", f"{exc.provider}: {exc.message}", turn_id)
        except Exception:
            log.exception("Turn %s failed", turn_id)
            await self._error("internal", "Something went wrong handling that request.", turn_id)
        finally:
            await self._status("idle", turn_id)

    async def _answer_approval(self, approval_id: str, approved: bool, edited: dict[str, Any] | None) -> None:
        result = await self.state.guardrails.decide_parked(approval_id, self.user_id, approved, edited)
        await self.conn.send_json({"type": "approval_ack", "approval_id": approval_id, "ok": result["ok"],
                                   "status": result.get("status"), "message": result.get("message") or result.get("error")})

    # ---------------------------------------------------------------- scripted lines (greeting, account setup)

    def start_scripted(self, coro: Any) -> None:
        """Run a scripted exchange as the current turn, so it can be interrupted like any reply."""
        previous = self._turn
        self._turn = asyncio.create_task(self._run_scripted(previous, coro))

    async def _run_scripted(self, previous: asyncio.Task | None, coro: Any) -> None:
        if previous and not previous.done():
            previous.cancel()
            await asyncio.gather(previous, return_exceptions=True)
            await self.conn.send_json({"type": "tts_stop"})
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Scripted exchange failed")
            await self._error("internal", "Something went wrong handling that request.")

    async def _blocked(self, exc: LocalModelRequired, turn_id: str | None) -> None:
        """Restricted data needs a local model that isn't there. Say so, and never fall back to the cloud."""
        what = "speech recognition" if "speech-to-text" in exc.needs else "a language model"
        await self.state.guardrails.trail.write(
            user_id=self.user_id, session_id=self.id, action="sovereignty.blocked", decision="denied", status="skipped",
            params={"needs": exc.needs}, detail="Restricted data and no local model: nothing was sent to a cloud provider.")
        await self._error(
            "local_model_required",
            f"This conversation involves restricted data, which may only be handled on this server's own models. "
            f"{exc.message} " + ("Type your message instead, or ask your administrator to set up local speech recognition."
                                 if what == "speech recognition" else "Ask your administrator to set one up, or start a new conversation."),
            turn_id)

    async def _say(self, text: str, *, speak: bool = True, turn_id: str | None = None) -> None:
        """Show a fixed line from the assistant and speak it with the normal voice pipeline."""
        turn_id = turn_id or uuid.uuid4().hex[:12]
        await self.conn.send_json({"type": "assistant_delta", "turn_id": turn_id, "text": text})
        tts = TtsPipeline(self, turn_id) if speak and self.tts_enabled else None
        try:
            if tts:
                tts.feed(text)
                await tts.finish()
        except asyncio.CancelledError:
            if tts:
                await tts.cancel()
            raise
        await self.conn.send_json({
            "type": "assistant_done", "turn_id": turn_id, "text": text,
            "usage": {"tokens": 0, "cost_usd": 0.0}, "budget": self.budget.snapshot(),
        })
        await self._status("idle", turn_id)

    async def _greet(self, hour: Any, speak: bool) -> None:
        hour = hour if isinstance(hour, int) and 0 <= hour <= 23 else None
        if self.guest:
            self.flow = Onboarding()
            await self.conn.send_json({"type": "onboarding", "step": self.flow.step})
            await self._say(GUEST_GREETING, speak=speak)
            return
        profile = await self.state.accounts.profile(self.user_id)
        await self._say(greeting_for(profile["name"] if profile else None, hour), speak=speak)

    async def _apply_move(self, move: Move, turn_id: str | None = None) -> None:
        await self.conn.send_json({"type": "onboarding", "step": move.step})
        if move.command:
            await self.conn.send_json({"type": "onboarding_cmd", "cmd": move.command})
        if move.say:
            await self._say(move.say, turn_id=turn_id)

    async def _guest_turn(self, turn_id: str, text: str) -> None:
        assert self.flow is not None
        await self._apply_move(self.flow.handle(interpret(self.flow.step, text)), turn_id)

    async def _onboarding_action(self, action: str) -> None:
        if not self.guest or self.flow is None:
            return
        if action not in {"yes", "no", "skip_photo", "photo_saved", "use_photo", "retake"}:
            await self._error("bad_action", "Unknown setup action.")
            return
        await self._apply_move(self.flow.handle(action))

    async def _transcribe(self, audio: bytes, turn_id: str | None = None) -> str:
        mime = self._audio_mime
        stats = ""
        if mime in ("audio/pcm", "audio/l16", "pcm16"):
            stats = pcm16_stats(audio, self._audio_rate)
            log.info("Utterance received: %s (%d bytes)", stats, len(audio))
            if len(audio) % 2:
                # 16-bit samples can't have a half sample; gpt-4o-transcribe rejects such WAVs with a 400.
                log.warning("Utterance had an odd byte count (%d); dropping the trailing byte", len(audio))
                audio = audio[:-1]
            # OpenAI rejects clips under ~0.1 s as "corrupted"; a tap or noise blip isn't speech.
            if len(audio) < self._audio_rate * 2 * 0.25:
                return ""
            if not any(audio):
                await self._error(
                    "mic_silent",
                    "The microphone is sending pure silence. Check that it isn't muted, that no other app is using it, "
                    "and that this site is allowed to use the right microphone in your browser/OS settings.",
                    turn_id,
                )
                return ""
            audio, mime = pcm16_to_wav(audio, self._audio_rate), "audio/wav"
        stt = await self.speech_adapter("stt")  # at the restricted level this is the local speech server or nothing
        transcript = await stt.transcribe(audio, mime, language=self.language)
        # Levels only, never content: tells silent/clipped mics apart from STT trouble.
        log.info("Utterance %s -> %d chars transcribed", stats or f"{len(audio)} bytes {mime}", len(transcript.text))
        return transcript.text

    async def _respond(self, turn_id: str, text: str) -> None:
        spoken = await self.route_by_words(text)
        if spoken is not None:  # a request to change role: do it and say so, no model call needed
            await self._say(spoken, turn_id=turn_id)
            return
        tools = self.tools.available(await tool_env(self.state, self.user_id))
        if self.skill is not None:
            tools = [t for t in tools if self.skill.offers(t.policy.name, t.policy.scope)]
        specs = [t.spec for t in tools]
        system = build_system_prompt([s.name for s in specs], self.skill.prompt_section() if self.skill else "")

        user_parts: list[Any] = []
        frame = self._take_frame()
        if frame is not None:
            user_parts.append(frame)
        user_parts.append(TextPart(text))
        self.history.append(Message("user", user_parts))
        self._trim_history()

        tts = TtsPipeline(self, turn_id) if self.tts_enabled else None
        spent = Usage()
        reply: list[str] = []
        pending_calls: list[ToolCall] = []
        partial: list[str] = []
        try:
            for _step in range(MAX_TOOL_STEPS):
                self.budget.ensure_available()
                modality = "vision" if self._latest_image_index() is not None else "text"
                try:
                    llm = await self.llm_for(modality)
                except LocalModelRequired:
                    if _step == 0 and self.history and self.history[-1].role == "user":
                        self.history.pop()  # keep the conversation valid: this message was never answered
                    raise
                await self._status("thinking", turn_id)
                result: ChatResult | None = None
                partial = []
                async for event in llm.stream_chat(
                    system=system, messages=self._prepare(llm.supports_vision),
                    tools=specs or None, max_tokens=MAX_REPLY_TOKENS,
                ):
                    if isinstance(event, TextDelta):
                        partial.append(event.text)
                        await self.conn.send_json({"type": "assistant_delta", "turn_id": turn_id, "text": event.text})
                        if tts:
                            tts.feed(event.text)
                    elif isinstance(event, ChatDone):
                        result = event.result
                partial = []
                assert result is not None
                spent = spent + result.usage
                self.budget.charge(result.usage.total_tokens, result.usage.cost_usd)
                self.history.append(result.message)
                reply.append(result.message.text)

                if result.stop_reason == "refusal":
                    note = "I can't help with that one."
                    reply.append(note)
                    await self.conn.send_json({"type": "assistant_delta", "turn_id": turn_id, "text": note})
                    if tts:
                        tts.feed(note)
                    break
                if result.stop_reason != "tool_use":
                    break
                pending_calls = list(result.message.tool_calls)
                results = await self._run_tools(turn_id, pending_calls)
                self.history.append(Message("user", results))
                pending_calls = []
            else:
                note = " I stopped after several tool steps; tell me if you want me to continue."
                reply.append(note)
                await self.conn.send_json({"type": "assistant_delta", "turn_id": turn_id, "text": note})

            if tts:
                await tts.finish()
            await self.conn.send_json({
                "type": "assistant_done", "turn_id": turn_id, "text": "".join(reply),
                "usage": {"tokens": spent.total_tokens, "cost_usd": round(spent.cost_usd, 5)},
                "budget": self.budget.snapshot(),
            })
        except BaseException:
            # Keep history valid for the next turn whatever happened.
            if pending_calls:
                self.history.append(Message("user", [
                    ToolResult(c.id, c.name, "Not completed: the user interrupted.", is_error=True) for c in pending_calls
                ]))
            elif partial:
                self.history.append(Message("assistant", [TextPart("".join(partial) + " …")]))
            if tts:
                await tts.cancel()
            raise

    async def _run_tools(self, turn_id: str, calls: list[ToolCall]) -> list[ToolResult]:
        guardrails = self.state.guardrails
        env = await tool_env(self.state, self.user_id)
        scopes = {t.policy.scope for t in self.tools.available(env)}
        actx = ActionContext(
            user_id=self.user_id, session_id=self.id, budget=self.budget,
            emit=lambda event: self.hub.broadcast(self.user_id, event), enabled_scopes=scopes,
            principal=self.principal, actions_per_hour=self.actions_per_hour, skill=self.skill, sovereign=self,
        )
        tctx = ToolContext(
            user_id=self.user_id, session_id=self.id, router=self.state.router, media=self.state.media,
            video_jobs=self.state.video_jobs, emit=self.conn.send_json, latest_frame=self.frame, env=env,
            docs=getattr(self.state, "docs", None), cloud=getattr(self.state, "cloud", None), dbs=getattr(self.state, "dbs", None), apis=getattr(self.state, "apis", None),
            scratch=self.scratch, llm_for=self.llm_for, charge=self.budget.charge,
            finance_config=(await self.state.orgs.policy(self.principal.org_id)).finance if self.principal else None,
            finance_records=getattr(self.state, "invoices", None), scheduler=getattr(self.state, "scheduler", None), timezone=self.timezone,
        )
        results: list[ToolResult] = []
        for call in calls:
            tool = self.tools.get(call.name)
            summary = tool.summarize(call.arguments) if tool else ""
            await self._tool_status(turn_id, call, "running", summary)
            if tool is None:
                results.append(ToolResult(call.id, call.name, f"Unknown tool '{call.name}'.", is_error=True))
                await self._tool_status(turn_id, call, "error", "unknown tool")
                continue
            if error := validate_tool_args(tool.spec, call):
                results.append(ToolResult(call.id, call.name, f"Invalid arguments: {error}", is_error=True))
                await self._tool_status(turn_id, call, "error", error)
                continue
            arguments = call.arguments
            if tool.prepare is not None:
                try:
                    arguments = tool.prepare(arguments, tctx)
                    summary = tool.summarize(arguments)
                except (ValueError, OverflowError) as exc:
                    results.append(ToolResult(call.id, call.name, f"Invalid arguments: {exc}", is_error=True))
                    await self._tool_status(turn_id, call, "error", str(exc))
                    continue
            try:
                tctx.local_only = await self.level_for_call(tool.policy.scope) == RESTRICTED  # this call must stay on this server
                output = await guardrails.run_tool(
                    actx, call.name, arguments, lambda params, t=tool: t.handler(params, tctx), summary=summary
                )
                await self.note_result(call.name, tool.policy.scope)
                results.append(ToolResult(call.id, call.name, str(output)))
                await self._tool_status(turn_id, call, "done", summary)
                if tool.policy.scope not in ("media", "help", "documents", "database", "finance"):  # these emit their own cards
                    await self.conn.send_json({
                        "type": "tool_result", "turn_id": turn_id, "call_id": call.id, "name": call.name,
                        "content": str(output)[:20_000],
                    })
            except ActionDenied as exc:
                results.append(ToolResult(call.id, call.name, str(exc), is_error=True))
                await self._tool_status(turn_id, call, "denied", str(exc))
            except BudgetExceeded:
                raise
            except ProviderError as exc:
                results.append(ToolResult(call.id, call.name, f"{exc.provider} error: {exc.message}", is_error=True))
                await self._tool_status(turn_id, call, "error", exc.message)
            except Exception as exc:
                log.exception("Tool %s failed", call.name)
                results.append(ToolResult(call.id, call.name, f"Tool failed: {type(exc).__name__}", is_error=True))
                await self._tool_status(turn_id, call, "error", "internal error")
        return results

    # ---------------------------------------------------------------- history

    def _take_frame(self) -> ImagePart | None:
        """Attach the camera frame to this turn if the user just snapped one, or
        continuous sampling delivered a recent one."""
        if not self.frame_pending or self.frame is None:
            return None
        fresh = self.frame_is_snapshot or (time.monotonic() - self.frame_at) <= SAMPLED_FRAME_MAX_AGE_S
        self.frame_pending = False
        return self.frame if fresh else None

    def _latest_image_index(self) -> int | None:
        for i in range(len(self.history) - 1, -1, -1):
            msg = self.history[i]
            if msg.role == "user" and any(isinstance(p, ImagePart) for p in msg.parts):
                return i
        return None

    def _prepare(self, supports_vision: bool) -> list[Message]:
        """Only the most recent camera frame is sent; older ones become a placeholder."""
        keep = self._latest_image_index() if supports_vision else None
        out: list[Message] = []
        for i, msg in enumerate(self.history):
            if msg.role == "user" and i != keep and any(isinstance(p, ImagePart) for p in msg.parts):
                parts = [TextPart("[earlier camera frame omitted]") if isinstance(p, ImagePart) else p for p in msg.parts]
                msg = Message(msg.role, parts, msg.native)
            out.append(msg)
        return out

    def _trim_history(self) -> None:
        if len(self.history) <= MAX_HISTORY_MESSAGES:
            return
        cut = len(self.history) - MAX_HISTORY_MESSAGES
        # Start on a plain user turn so no tool_result is orphaned from its call.
        while cut < len(self.history) - 1 and not (
            self.history[cut].role == "user" and not any(isinstance(p, ToolResult) for p in self.history[cut].parts)
        ):
            cut += 1
        del self.history[:cut]

    # ---------------------------------------------------------------- outbound

    async def _status(self, state: str, turn_id: str) -> None:
        await self.conn.send_json({"type": "status", "state": state, "turn_id": turn_id})

    async def _tool_status(self, turn_id: str, call: ToolCall, status: str, summary: str) -> None:
        await self.conn.send_json({
            "type": "tool_status", "turn_id": turn_id, "call_id": call.id, "name": call.name,
            "status": status, "summary": summary,
        })

    async def _error(self, code: str, message: str, turn_id: str | None = None) -> None:
        await self.conn.send_json({"type": "error", "code": code, "message": message, "turn_id": turn_id})


class TtsPipeline:
    """Speaks a streamed reply sentence by sentence.

    Synthesis of the next sentence starts while the current one is still being
    sent, so there is no gap waiting on the provider between sentences.
    """

    PREFETCH = 2

    def __init__(self, session: Session, turn_id: str):
        self.session = session
        self.turn_id = turn_id
        self.chunker = SentenceChunker()
        self.sentences: asyncio.Queue[str | None] = asyncio.Queue()
        self.task = asyncio.create_task(self._run())

    def feed(self, text: str) -> None:
        for sentence in self.chunker.feed(text):
            self.sentences.put_nowait(sentence)

    async def finish(self) -> None:
        tail = self.chunker.flush()
        if tail:
            self.sentences.put_nowait(tail)
        self.sentences.put_nowait(None)
        await self.task

    async def cancel(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def _run(self) -> None:
        conn = self.session.conn
        silent_notice = False

        slots = asyncio.Semaphore(self.PREFETCH)
        order: asyncio.Queue[asyncio.Queue | None] = asyncio.Queue()
        synth_tasks: deque[asyncio.Task] = deque()

        async def synthesize(text: str, out: asyncio.Queue) -> None:
            nonlocal silent_notice
            try:
                # Resolved for each sentence: the conversation can become restricted part-way through a reply.
                tts = await self.session.speech_adapter("tts")
                if tts is None:
                    if not silent_notice:
                        silent_notice = True
                        await self.session.conn.send_json({"type": "notice", "text": "Restricted data: no local voice is set up, so I won't speak this aloud. The text is on screen."})
                    return
                async for chunk in tts.stream_speech(speakable(text), voice=self.session.voice):
                    await out.put(chunk)
            except ProviderError as exc:
                await out.put(exc)
            finally:
                await out.put(None)

        async def produce() -> None:
            while (sentence := await self.sentences.get()) is not None:
                await slots.acquire()
                out: asyncio.Queue = asyncio.Queue()
                synth_tasks.append(asyncio.create_task(synthesize(sentence, out)))
                await order.put(out)
            await order.put(None)

        producer = asyncio.create_task(produce())
        started = failed = False
        carry = b""
        try:
            while (out := await order.get()) is not None:
                while (chunk := await out.get()) is not None:
                    if isinstance(chunk, ProviderError):
                        if not failed:
                            failed = True
                            await self.session._error("tts_failed", chunk.message, self.turn_id)
                        continue
                    if not started:
                        started = True
                        await self.session._status("speaking", self.turn_id)
                        await conn.send_json({
                            "type": "tts_start", "turn_id": self.turn_id,
                            "format": "pcm16", "sample_rate": TTS_SAMPLE_RATE, "channels": 1,
                        })
                    data = carry + chunk
                    cut = len(data) - (len(data) % 2)  # keep frames 16-bit aligned
                    carry = data[cut:]
                    if cut:
                        await conn.send_bytes(data[:cut])
                slots.release()
            if started:
                await conn.send_json({"type": "tts_end", "turn_id": self.turn_id})
        finally:
            producer.cancel()
            for task in synth_tasks:
                task.cancel()
            await asyncio.gather(producer, *synth_tasks, return_exceptions=True)
