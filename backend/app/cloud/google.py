"""Google Drive (REST v3) client."""

import json
import re
from typing import Any

import httpx

from app.cloud.base import MAX_SYNC_FILE_BYTES, MAX_WRITE_BYTES, CloudError, CloudFile, clean_path, raise_for, split_path
from app.docs.extract import SUPPORTED

API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
FOLDER = "application/vnd.google-apps.folder"
FIELDS = "id,name,mimeType,size,modifiedTime,md5Checksum,webViewLink"

# Google-native files have no bytes of their own; export them to an Office format we can read.
EXPORTS = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
}
MIME_BY_EXT = {
    ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv", ".json": "application/json",
    ".html": "text/html", ".docx": EXPORTS["application/vnd.google-apps.document"][0],
    ".xlsx": EXPORTS["application/vnd.google-apps.spreadsheet"][0],
}


def _q(text: str) -> str:
    return text.replace("\\", "\\\\").replace("'", "\\'")


class GoogleDrive:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(timeout=60, transport=transport, headers={"Authorization": f"Bearer {token}"})

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _req(self, method: str, url: str, what: str, **kw: Any) -> httpx.Response:
        try:
            resp = await self._http.request(method, url, **kw)
        except httpx.HTTPError as exc:
            raise CloudError("Couldn't reach Google Drive.") from exc
        raise_for(resp, what)
        return resp

    async def whoami(self) -> str:
        data = (await self._req("GET", f"{API}/about", "read the account", params={"fields": "user(emailAddress)"})).json()
        return data.get("user", {}).get("emailAddress", "Google account")

    # ---------------------------------------------------------------- folders

    async def _children(self, folder_id: str, extra: str = "") -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        token = None
        while True:
            params = {
                "q": f"'{_q(folder_id)}' in parents and trashed=false{extra}",
                "fields": f"nextPageToken,files({FIELDS})", "pageSize": 200,
                "supportsAllDrives": "true", "includeItemsFromAllDrives": "true",
                **({"pageToken": token} if token else {}),
            }
            data = (await self._req("GET", f"{API}/files", "list files", params=params)).json()
            out += data.get("files", [])
            token = data.get("nextPageToken")
            if not token:
                return out

    async def _find_folder(self, parent: str, name: str) -> str | None:
        found = await self._children(parent, f" and mimeType='{FOLDER}' and name='{_q(name)}'")
        return found[0]["id"] if found else None

    async def _resolve_folder(self, spec: str | None, *, create: bool = False) -> str:
        spec = (spec or "").strip().strip("/")
        if not spec:
            return "root"
        if "/" not in spec and re.fullmatch(r"[\w-]{20,}", spec):  # a pasted folder ID
            return spec
        current = "root"
        for part in clean_path(spec).split("/"):
            nxt = await self._find_folder(current, part)
            if nxt is None:
                if not create:
                    raise CloudError(f"Folder '{spec}' wasn't found in Google Drive.")
                nxt = (await self._req("POST", f"{API}/files", "create a folder", params={"supportsAllDrives": "true"},
                                       json={"name": part, "mimeType": FOLDER, "parents": [current]})).json()["id"]
            current = nxt
        return current

    # ---------------------------------------------------------------- read

    async def list_files(self, folder: str | None, limit: int) -> list[CloudFile]:
        """Every readable file under `folder`, recursively (skips unsupported types)."""
        root = await self._resolve_folder(folder)
        queue, files = [(root, "")], []
        while queue and len(files) < limit:
            fid, prefix = queue.pop(0)
            for item in await self._children(fid):
                if item["mimeType"] == FOLDER:
                    queue.append((item["id"], f"{prefix}{item['name']}/"))
                    continue
                f = self._file(item, prefix)
                if f is not None:
                    files.append(f)
                    if len(files) >= limit:
                        break
        return files

    async def browse(self, folder: str | None) -> list[dict[str, Any]]:
        fid = await self._resolve_folder(folder)
        return [{"name": i["name"], "type": "folder" if i["mimeType"] == FOLDER else "file",
                 "size": int(i.get("size") or 0)} for i in await self._children(fid)]

    @staticmethod
    def _file(item: dict[str, Any], prefix: str) -> CloudFile | None:
        name, mime = item["name"], item["mimeType"]
        if mime in EXPORTS:
            ext = EXPORTS[mime][1]
            name = name if name.lower().endswith(ext) else name + ext
        elif not name.lower().endswith(SUPPORTED):
            return None
        return CloudFile(
            id=item["id"], name=name, path=f"{prefix}{name}", mime=mime, size=int(item.get("size") or 0),
            version=item.get("md5Checksum") or item.get("modifiedTime", ""), web_url=item.get("webViewLink", ""),
        )

    async def download(self, f: CloudFile) -> bytes:
        if f.size > MAX_SYNC_FILE_BYTES:
            raise CloudError(f"{f.name} is larger than {MAX_SYNC_FILE_BYTES // 1024 // 1024} MB.")
        if f.mime in EXPORTS:
            resp = await self._req("GET", f"{API}/files/{f.id}/export", "export a file", params={"mimeType": EXPORTS[f.mime][0]})
        else:
            resp = await self._req("GET", f"{API}/files/{f.id}", "download a file", params={"alt": "media", "supportsAllDrives": "true"})
        return resp.content

    # ---------------------------------------------------------------- write

    async def write(self, path: str, data: bytes, *, overwrite: bool, base_folder: str | None = None) -> CloudFile:
        if len(data) > MAX_WRITE_BYTES:
            raise CloudError(f"That file is larger than the {MAX_WRITE_BYTES // 1024 // 1024} MB write limit.")
        folder, name = split_path(clean_path(path))
        parent = await self._resolve_folder("/".join(p for p in (base_folder or "", folder) if p), create=True)
        existing = [c for c in await self._children(parent, f" and name='{_q(name)}'") if c["mimeType"] != FOLDER]
        ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        mime = MIME_BY_EXT.get(ext, "application/octet-stream")
        if existing:
            if not overwrite:
                raise CloudError(f"'{path}' already exists. Ask the user whether to overwrite it, or choose another name.")
            resp = await self._req("PATCH", f"{UPLOAD}/files/{existing[0]['id']}", "update the file",
                                   params={"uploadType": "media", "supportsAllDrives": "true", "fields": FIELDS},
                                   content=data, headers={"Content-Type": mime})
        else:
            boundary = "ephimerboundary7f3a"
            meta = json.dumps({"name": name, "parents": [parent], "mimeType": mime}).encode()
            body = (f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode() + meta
                    + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode() + data + f"\r\n--{boundary}--".encode())
            resp = await self._req("POST", f"{UPLOAD}/files", "create the file",
                                   params={"uploadType": "multipart", "supportsAllDrives": "true", "fields": FIELDS},
                                   content=body, headers={"Content-Type": f"multipart/related; boundary={boundary}"})
        item = resp.json()
        return CloudFile(item["id"], item["name"], path, item.get("mimeType", mime), len(data),
                         item.get("md5Checksum") or item.get("modifiedTime", ""), item.get("webViewLink", ""))
