"""Agent tool registry and the built-in media tools.

Each tool pairs a ToolSpec (what the model sees) with a ToolPolicy (what the
guardrails enforce) and an async handler. Connector tools (email, social,
ERP) are registered from their MCP servers in the same way.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.router.types import ImagePart, ToolSpec
from app.security.guardrails import Emit, ToolPolicy

if TYPE_CHECKING:
    from app.agent.jobs import VideoJobs
    from app.media import MediaStore
    from app.router.modality_router import ModalityRouter, RouterConfig


@dataclass
class ToolEnv:
    """What a user has set up right now: decides which tools the model is offered."""

    cfg: "RouterConfig"
    connected: set[str]  # connector scopes with live credentials: email, social, erp


async def tool_env(state: Any, user_id: str) -> ToolEnv:
    cfg = await state.router.config(user_id)
    connectors = getattr(state, "connectors", None)
    connected = await connectors.connected(user_id) if connectors else set()
    return ToolEnv(cfg, connected)


@dataclass
class ToolContext:
    user_id: str
    session_id: str
    router: "ModalityRouter"
    media: "MediaStore"
    video_jobs: "VideoJobs"
    emit: Emit  # events to the requesting device
    latest_frame: ImagePart | None = None
    env: ToolEnv | None = None


Handler = Callable[[dict[str, Any], ToolContext], Awaitable[str]]


@dataclass
class Tool:
    spec: ToolSpec
    policy: ToolPolicy
    handler: Handler
    # Short human summary for approval cards / tool status chips.
    summarize: Callable[[dict[str, Any]], str] = lambda _args: ""
    # Whether the tool can run for this user right now (provider configured / account connected).
    available: Callable[[ToolEnv], bool] = field(default=lambda _env: True)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.spec.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def policies(self) -> list[ToolPolicy]:
        return [t.policy for t in self._tools.values()]

    def available(self, env: ToolEnv) -> list[Tool]:
        return [t for t in self._tools.values() if t.available(env)]


# ---------------------------------------------------------------- built-in media tools


def _has(modality: str) -> Callable[[ToolEnv], bool]:
    from app.router.modality_router import PROVIDERS

    return lambda env: any(
        modality in info.modalities and env.cfg.configured(name) for name, info in PROVIDERS.items()
    )


async def _generate_image(args: dict[str, Any], ctx: ToolContext) -> str:
    reference = ctx.latest_frame if args.get("use_camera_frame") else None
    if args.get("use_camera_frame") and reference is None:
        return "No camera frame is available. Ask the user to take a snapshot first."
    generator = await ctx.router.get(ctx.user_id, "image")
    images = await generator.generate(args["prompt"], size=args.get("size", "1024x1024"), reference=reference)
    for image in images:
        ref = await ctx.media.save(ctx.user_id, image.data, image.media_type)
        await ctx.emit({
            "type": "media", "kind": "image", "url": ref.url, "media_type": ref.media_type,
            "prompt": args["prompt"], "provider": generator.provider, "model": generator.model,
        })
    return f"Generated {len(images)} image(s) with {generator.model}; they are now shown on the user's screen."


async def _generate_video(args: dict[str, Any], ctx: ToolContext) -> str:
    image = ctx.latest_frame if args.get("use_camera_frame") else None
    if args.get("use_camera_frame") and image is None:
        return "No camera frame is available. Ask the user to take a snapshot first."
    generator = await ctx.router.get(ctx.user_id, "video")
    job = await generator.submit(
        args["prompt"], image=image,
        aspect_ratio=args.get("aspect_ratio", "16:9"), duration_s=int(args.get("duration_s", 5)),
    )
    ctx.video_jobs.track(ctx.user_id, generator, job, args["prompt"])
    await ctx.emit({"type": "video_status", "job_id": job.id, "status": job.status, "prompt": args["prompt"]})
    return (
        f"Video job {job.id} started with {generator.provider}. It usually takes one to five minutes and will "
        "appear on the user's screen automatically when ready."
    )


IMAGE_TOOL = Tool(
    spec=ToolSpec(
        name="generate_image",
        description=(
            "Generate an image from a text description and show it on the user's screen. "
            "Set use_camera_frame to true to edit or restyle what the camera currently shows."
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Detailed description of the image to create."},
                "size": {"type": "string", "enum": ["1024x1024", "1536x1024", "1024x1536"], "default": "1024x1024"},
                "use_camera_frame": {"type": "boolean", "default": False},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    ),
    policy=ToolPolicy("generate_image", scope="media", label="Generate image"),
    handler=_generate_image,
    summarize=lambda a: f"Image: {a.get('prompt', '')[:80]}",
    available=_has("image"),
)

VIDEO_TOOL = Tool(
    spec=ToolSpec(
        name="generate_video",
        description=(
            "Start generating a short video from a text description (optionally animating the current camera "
            "frame). Runs in the background and appears on screen when done; it costs provider credits, so only "
            "use it when the user asks for a video."
        ),
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Description of the scene, motion and style."},
                "use_camera_frame": {"type": "boolean", "default": False},
                "aspect_ratio": {"type": "string", "enum": ["16:9", "9:16"], "default": "16:9"},
                "duration_s": {"type": "integer", "minimum": 4, "maximum": 10, "default": 5},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    ),
    policy=ToolPolicy("generate_video", scope="media", label="Generate video"),
    handler=_generate_video,
    summarize=lambda a: f"Video: {a.get('prompt', '')[:80]}",
    available=_has("video"),
)


# ---------------------------------------------------------------- help


async def _get_help(args: dict[str, Any], ctx: ToolContext) -> str:
    from app.help import help_center

    topic = str(args.get("topic") or "")
    if ctx.env is None:
        return "Help is unavailable right now."
    text, articles = help_center().answer(topic, ctx.env)
    await ctx.emit({"type": "help", "topic": topic, "articles": articles})
    return text


HELP_TOOL = Tool(
    spec=ToolSpec(
        name="get_help",
        description=(
            "Look up what this assistant can do for this user right now, how to use a feature, or how to set "
            "something up. Use it when the user asks what you can do, how something works, why a feature isn't "
            "available, or seems unsure what to ask. Results reflect which providers and accounts are set up."
        ),
        parameters={
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string",
                    "description": "What the user wants help with, e.g. 'email', 'camera', 'connect gmail'. "
                    "Leave empty for an overview of everything.",
                },
            },
            "additionalProperties": False,
        },
    ),
    policy=ToolPolicy("get_help", scope="help", label="Help"),
    handler=_get_help,
    summarize=lambda a: a.get("topic") or "overview",
)


def builtin_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(HELP_TOOL)
    registry.register(IMAGE_TOOL)
    registry.register(VIDEO_TOOL)
    return registry
