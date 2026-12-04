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
    connected = set(await connectors.connected(user_id)) if connectors else set()
    docs = getattr(state, "docs", None)
    if docs is not None and await docs.has_documents(user_id):
        connected.add("documents")
    cloud = getattr(state, "cloud", None)
    if cloud is not None:
        connected |= await cloud.scopes(user_id)
    dbs = getattr(state, "dbs", None)
    if dbs is not None:
        connected |= await dbs.scopes(user_id)
    apis = getattr(state, "apis", None)
    if apis is not None:
        connected |= await apis.scopes(user_id)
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
    docs: Any = None  # DocumentService
    cloud: Any = None  # CloudService
    dbs: Any = None  # DatabaseService
    apis: Any = None  # ApiService
    scratch: dict[str, Any] = field(default_factory=dict)  # kept for this conversation (e.g. invoices that were read)
    llm_for: Any = None  # (modality) -> chat adapter honouring the conversation's sensitivity and masking
    charge: Any = None  # (tokens, cost_usd): a tool's own model calls count against the budget
    finance_config: dict[str, Any] | None = None  # the organisation's tolerances and order source
    finance_records: Any = None
    scheduler: Any = None
    timezone: str = "UTC"  # the person's IANA time zone, from their device
    local_only: bool = False  # restricted data is involved: nothing may be sent to an outside model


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
    # Rewrites the arguments before approval and execution (e.g. resolving "in an hour"); raises ValueError to refuse.
    prepare: Callable[[dict[str, Any], "ToolContext"], dict[str, Any]] | None = None


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.spec.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> set[str]:
        return set(self._tools)

    def scopes(self) -> set[str]:
        return {t.policy.scope for t in self._tools.values()}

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


# ---------------------------------------------------------------- documents


async def _search_documents(args: dict[str, Any], ctx: ToolContext) -> str:
    from app.docs.service import DocumentError

    query = str(args.get("query") or "").strip()
    if not query:
        return "Give a search query."
    top_k = max(1, min(int(args.get("max_results") or 6), 10))
    try:
        passages = await ctx.docs.search(ctx.user_id, query, top_k=top_k, source=args.get("source") or None,
                                         local_only=ctx.local_only)
    except DocumentError as exc:
        return str(exc)
    await ctx.emit({"type": "citations", "query": query, "sources": [p.public() for p in passages]})
    if not passages:
        return "No relevant passages were found in the user's documents. Say so; do not guess."
    out = []
    for p in passages:
        where = f" ({p.where})" if p.where else ""
        out.append(f"[{p.n}] {p.title}{where}\n{p.text}")
        if p.before or p.after:
            out.append(f"   (nearby: ...{p.before} | {p.after}...)")
    return "\n\n".join(out)


async def _read_document(args: dict[str, Any], ctx: ToolContext) -> str:
    from app.docs.service import DocumentError

    try:
        title, text = await ctx.docs.read(ctx.user_id, str(args.get("document") or ""), page=args.get("page"),
                                          part=int(args.get("part") or 1))
    except DocumentError as exc:
        return str(exc)
    return f"{title}" + (f" (page {args['page']})" if args.get("page") else "") + f"\n\n{text}"


SEARCH_DOCUMENTS_TOOL = Tool(
    spec=ToolSpec(
        name="search_documents",
        description=(
            "Search the user's own documents (uploaded files and connected Drive/OneDrive/folders) and get back "
            "numbered passages with their document, page and section. Use it whenever the user asks about their "
            "files, company knowledge, policies, contracts, reports or anything that may be in their documents. "
            "Search with specific terms; call it again with different wording if the first results miss."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for, phrased as a specific question or key terms."},
                "max_results": {"type": "integer", "description": "How many passages to return (1-10, default 6)."},
                "source": {"type": "string", "description": "Optional: limit to one source, e.g. 'upload', 'google_drive', 'onedrive'."},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
    policy=ToolPolicy("search_documents", scope="documents", label="Search documents"),
    handler=_search_documents,
    summarize=lambda a: str(a.get("query", ""))[:80],
    available=lambda env: "documents" in env.connected,
)

READ_DOCUMENT_TOOL = Tool(
    spec=ToolSpec(
        name="read_document",
        description=(
            "Read the whole text of one document, or one page/slide of it. Use this, not search_documents, to "
            "summarise, explain or describe a document. Identify it by title (or part of it); pass 'latest' for the "
            "document added most recently. Long documents come in parts: read every part before summarising."
        ),
        parameters={
            "type": "object",
            "properties": {
                "document": {"type": "string", "description": "Document title (or part of it), id, or 'latest'."},
                "page": {"type": "integer", "description": "Optional page or slide number."},
                "part": {"type": "integer", "description": "Which part of a long document, starting at 1."},
            },
            "required": ["document"],
            "additionalProperties": False,
        },
    ),
    policy=ToolPolicy("read_document", scope="documents", label="Read document"),
    handler=_read_document,
    summarize=lambda a: str(a.get("document", ""))[:80],
    available=lambda env: "documents" in env.connected,
)


def builtin_registry() -> ToolRegistry:
    registry = ToolRegistry()
    from app.cloud.tools import cloud_tools
    from app.apis.tools import api_tools
    from app.dbs.tools import database_tools
    from app.finance.tools import finance_tools
    from app.schedule.tools import schedule_tools

    for tool in [*cloud_tools(), *database_tools(), *api_tools(), *finance_tools(), *schedule_tools()]:
        registry.register(tool)
    registry.register(SEARCH_DOCUMENTS_TOOL)
    registry.register(READ_DOCUMENT_TOOL)
    registry.register(HELP_TOOL)
    registry.register(IMAGE_TOOL)
    registry.register(VIDEO_TOOL)
    return registry
