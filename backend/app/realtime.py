"""/ws/session: authenticated realtime channel between a device and its agent session.

Client -> server
  JSON:   settings, text, audio_start{mime,sample_rate}, audio_end, audio_cancel,
          frame{data(base64),mime,source:"snapshot"|"sample"}, interrupt,
          approval_response{approval_id,approved,params?}, ping
  binary: audio chunks between audio_start and audio_end (PCM16 mono by default)

Server -> client
  JSON:   ready, status{state}, transcript, assistant_delta, assistant_done,
          tool_status, tool_result, media, video_status, approval_required, approval_expired,
          approval_ack, frame_ack, tts_start{sample_rate}, tts_end, tts_stop,
          turn_cancelled, error, pong
  binary: TTS audio (PCM16 mono at tts_start.sample_rate)
"""

import asyncio
import json
import logging
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.agent.orchestrator import Session
from app.agent.tools import tool_env
from app.router.modality_router import PROVIDERS
from app.security.auth import allowed_user_id, websocket_identity

log = logging.getLogger(__name__)
router = APIRouter()


class Connection:
    """Serializes writes so concurrent tasks never interleave frames."""

    def __init__(self, websocket: WebSocket):
        self.ws = websocket
        self._lock = asyncio.Lock()
        self.closed = False

    async def send_json(self, event: dict[str, Any]) -> None:
        if self.closed:
            return
        async with self._lock:
            try:
                await self.ws.send_text(json.dumps(event, default=str))
            except Exception:
                self.closed = True

    async def send_bytes(self, data: bytes) -> None:
        if self.closed:
            return
        async with self._lock:
            try:
                await self.ws.send_bytes(data)
            except Exception:
                self.closed = True


class Hub:
    """All live connections per user, for events every device should see."""

    def __init__(self) -> None:
        self._conns: dict[str, set[Connection]] = defaultdict(set)

    def add(self, user_id: str, conn: Connection) -> None:
        self._conns[user_id].add(conn)

    def remove(self, user_id: str, conn: Connection) -> None:
        self._conns[user_id].discard(conn)
        if not self._conns[user_id]:
            self._conns.pop(user_id, None)

    async def broadcast(self, user_id: str, event: dict[str, Any]) -> None:
        await asyncio.gather(*(c.send_json(event) for c in list(self._conns.get(user_id, ()))))


@router.websocket("/ws/session")
async def ws_session(websocket: WebSocket) -> None:
    ident = websocket_identity(websocket)
    if ident is None:
        await websocket.close(code=4401, reason="Not signed in")
        return
    user_id = allowed_user_id(websocket.app.state.settings, ident)
    guest = False
    if user_id is None:
        if ident.kind != "guest":  # a pre-accounts cookie: sign in again
            await websocket.close(code=4401, reason="Not signed in")
            return
        user_id, guest = ident.user_id, True  # may only run the scripted account setup
    elif await websocket.app.state.orgs.is_suspended(user_id):
        await websocket.close(code=4403, reason="Access suspended")
        return
    await websocket.accept()

    state = websocket.app.state
    hub: Hub = state.hub
    conn = Connection(websocket)
    who = None if guest else await state.orgs.principal(user_id)
    limits = None if guest else await state.orgs.limits(who)
    session = Session(state, user_id, conn, hub, guest=guest, principal=who, limits=limits)
    await session.init_skill()
    hub.add(user_id, conn)

    env = await tool_env(state, user_id)
    cfg = env.cfg
    profile = None if guest else await state.accounts.profile(user_id)
    # Looked up before `ready` goes out so no database work is left in flight if the device disconnects right away.
    open_approvals = [] if guest else await state.guardrails.gate.pending_for_user(user_id)
    await conn.send_json({
        "type": "ready",
        "session_id": session.id,
        "guest": guest,
        "account": {"registered": not guest, "name": profile["name"] if profile else None, "photo": bool(profile and profile["photo"])},
        "budget": session.budget.snapshot(),
        "skill": session.skill.public() if session.skill else None,
        "skill_mode": session.skill_mode,
        "sensitivity": await session.level(),
        "skills": [s.public() for s in await session.available_skills()],
        "tools": [] if guest else [t.spec.name for t in state.tools.available(env)],
        "connected": [] if guest else sorted(env.connected),
        "providers": {
            modality: [p for p, info in PROVIDERS.items() if modality in info.modalities and cfg.configured(p)]
            for modality in ("text", "vision", "stt", "tts", "image", "video")
        },
    })
    for pending in open_approvals:
        await conn.send_json(pending.event())

    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                await session.on_bytes(message["bytes"])
            elif message.get("text") is not None:
                try:
                    payload = json.loads(message["text"])
                except json.JSONDecodeError:
                    await conn.send_json({"type": "error", "code": "bad_json", "message": "Message was not valid JSON."})
                    continue
                if isinstance(payload, dict):
                    await session.on_json(payload)
    except WebSocketDisconnect:
        pass
    finally:
        conn.closed = True
        hub.remove(user_id, conn)
        await session.close()
