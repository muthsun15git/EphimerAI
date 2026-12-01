"""Agent tools for Drive / OneDrive: browse folders and create files (with approval)."""

from typing import Any

from app.cloud.base import CloudError
from app.cloud.convert import SUPPORTED_WRITE
from app.router.types import ToolSpec
from app.security.guardrails import ToolPolicy


async def _list_cloud_files(args: dict[str, Any], ctx: Any) -> str:
    try:
        label, items = await ctx.cloud.browse(ctx.user_id, args.get("connection"), args.get("folder"))
    except CloudError as exc:
        return str(exc)
    where = f"'{args['folder']}'" if args.get("folder") else "the top level"
    if not items:
        return f"{label}: {where} is empty."
    lines = [f"{'[folder]' if i['type'] == 'folder' else '        '} {i['name']}" for i in items[:100]]
    return f"{label}, {where}:\n" + "\n".join(lines) + ("\n[... more not shown]" if len(items) > 100 else "")


async def _write_cloud_file(args: dict[str, Any], ctx: Any) -> str:
    try:
        written, label = await ctx.cloud.write(
            ctx.user_id, args.get("connection"), str(args.get("path") or ""), str(args.get("content") or ""),
            bool(args.get("overwrite")),
        )
    except CloudError as exc:
        return str(exc)
    link = f" Link: {written.web_url}" if written.web_url else ""
    return f"Saved '{written.path}' to {label} ({written.size:,} bytes).{link}"


def _tool(spec: ToolSpec, policy: ToolPolicy, handler: Any, summarize: Any, needs: str):
    from app.agent.tools import Tool

    return Tool(spec=spec, policy=policy, handler=handler, summarize=summarize, available=lambda env, n=needs: n in env.connected)


def cloud_tools() -> list:
    list_tool = _tool(
        ToolSpec(
            "list_cloud_files",
            "List the files and folders in one folder of the user's connected Google Drive or OneDrive/SharePoint, "
            "to find the right place to save something. Not needed for searching document contents; use search_documents.",
            {"type": "object", "properties": {
                "connection": {"type": "string", "description": "Which connection, by name. Optional if there is only one."},
                "folder": {"type": "string", "description": "Folder path such as 'Finance/2026'. Empty for the top level."},
            }, "additionalProperties": False},
        ),
        ToolPolicy("list_cloud_files", scope="cloud", label="List cloud files"),
        _list_cloud_files,
        lambda a: str(a.get("folder") or "top level")[:80],
        "cloud",
    )
    write_tool = _tool(
        ToolSpec(
            "write_cloud_file",
            "Create a file in the user's connected Google Drive or OneDrive/SharePoint, for example a summary, report, "
            "meeting notes or a table. The user approves each save before it happens. Write the full content yourself. "
            f"The file type follows the name's extension ({', '.join(SUPPORTED_WRITE)}): .docx takes plain text with "
            "'# ' headings, '- ' bullets and '| a | b |' tables; .xlsx takes CSV text. It will NOT replace an existing "
            "file unless overwrite is true, so only set that after the user said to replace it. It can't delete anything.",
            {"type": "object", "properties": {
                "path": {"type": "string", "description": "Where to save, relative to the connection's folder, e.g. 'Reports/Q3-summary.docx'."},
                "content": {"type": "string", "description": "The complete file contents as text."},
                "connection": {"type": "string", "description": "Which connection, by name. Optional if only one allows writing."},
                "overwrite": {"type": "boolean", "description": "Replace an existing file with the same name. Default false."},
            }, "required": ["path", "content"], "additionalProperties": False},
        ),
        ToolPolicy("write_cloud_file", scope="cloud", mutating=True, label="Save file to cloud storage"),
        _write_cloud_file,
        lambda a: f"{a.get('path', '')}" + (" (replaces existing)" if a.get("overwrite") else ""),
        "cloud_write",
    )
    return [list_tool, write_tool]
