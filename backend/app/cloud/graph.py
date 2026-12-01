"""Microsoft Graph client for OneDrive and SharePoint document libraries."""

from typing import Any
from urllib.parse import quote, urlparse

import httpx

from app.cloud.base import MAX_SYNC_FILE_BYTES, CloudError, CloudFile, clean_path, raise_for
from app.docs.extract import SUPPORTED

BASE = "https://graph.microsoft.com/v1.0"
SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024  # Graph's single-request upload ceiling


class Graph:
    def __init__(self, token: str, site_url: str | None = None, transport: httpx.AsyncBaseTransport | None = None):
        self._http = httpx.AsyncClient(timeout=60, transport=transport, follow_redirects=True,
                                       headers={"Authorization": f"Bearer {token}"})
        self._site_url = site_url
        self._drive: str | None = None

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _req(self, method: str, url: str, what: str, **kw: Any) -> httpx.Response:
        try:
            resp = await self._http.request(method, url if url.startswith("http") else BASE + url, **kw)
        except httpx.HTTPError as exc:
            raise CloudError("Couldn't reach Microsoft 365.") from exc
        raise_for(resp, what)
        return resp

    async def whoami(self) -> str:
        data = (await self._req("GET", "/me", "read the account", params={"$select": "userPrincipalName,displayName"})).json()
        return data.get("userPrincipalName") or data.get("displayName") or "Microsoft account"

    async def _drive_root(self) -> str:
        """'/me/drive' for OneDrive, or the default document library of a SharePoint site."""
        if self._drive:
            return self._drive
        if not self._site_url:
            self._drive = "/me/drive"
        else:
            u = urlparse(self._site_url)
            site = (await self._req("GET", f"/sites/{u.hostname}:{u.path.rstrip('/') or '/'}", "find the SharePoint site")).json()
            self._drive = f"/sites/{site['id']}/drive"
        return self._drive

    @staticmethod
    def _enc(path: str) -> str:
        return quote(path, safe="/")

    async def _children(self, url: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        next_url: str | None = url
        params: dict[str, Any] | None = {"$top": 200}
        while next_url:
            data = (await self._req("GET", next_url, "list files", params=params)).json()
            out += data.get("value", [])
            next_url, params = data.get("@odata.nextLink"), None
        return out

    async def _folder_url(self, folder: str | None) -> str:
        drive = await self._drive_root()
        folder = (folder or "").strip().strip("/")
        if not folder:
            return f"{drive}/root/children"
        return f"{drive}/root:/{self._enc(clean_path(folder))}:/children"

    # ---------------------------------------------------------------- read

    async def list_files(self, folder: str | None, limit: int) -> list[CloudFile]:
        drive = await self._drive_root()
        queue, files = [(await self._folder_url(folder), "")], []
        while queue and len(files) < limit:
            url, prefix = queue.pop(0)
            for item in await self._children(url):
                if "folder" in item:
                    queue.append((f"{drive}/items/{item['id']}/children", f"{prefix}{item['name']}/"))
                elif "file" in item and item["name"].lower().endswith(SUPPORTED):
                    files.append(CloudFile(
                        item["id"], item["name"], f"{prefix}{item['name']}", item["file"].get("mimeType", ""),
                        int(item.get("size") or 0), item.get("eTag") or item.get("lastModifiedDateTime", ""),
                        item.get("webUrl", ""),
                    ))
                    if len(files) >= limit:
                        break
        return files

    async def browse(self, folder: str | None) -> list[dict[str, Any]]:
        return [{"name": i["name"], "type": "folder" if "folder" in i else "file", "size": int(i.get("size") or 0)}
                for i in await self._children(await self._folder_url(folder))]

    async def download(self, f: CloudFile) -> bytes:
        if f.size > MAX_SYNC_FILE_BYTES:
            raise CloudError(f"{f.name} is larger than {MAX_SYNC_FILE_BYTES // 1024 // 1024} MB.")
        return (await self._req("GET", f"{await self._drive_root()}/items/{f.id}/content", "download a file")).content

    # ---------------------------------------------------------------- write

    async def write(self, path: str, data: bytes, *, overwrite: bool, base_folder: str | None = None) -> CloudFile:
        if len(data) > SIMPLE_UPLOAD_LIMIT:
            raise CloudError("OneDrive/SharePoint writes are limited to 4 MB per file here.")
        full = clean_path("/".join(p for p in ((base_folder or "").strip("/"), path) if p))
        behaviour = "replace" if overwrite else "fail"
        try:
            resp = await self._http.put(
                f"{BASE}{await self._drive_root()}/root:/{self._enc(full)}:/content",
                params={"@microsoft.graph.conflictBehavior": behaviour}, content=data,
                headers={"Content-Type": "application/octet-stream"},
            )
        except httpx.HTTPError as exc:
            raise CloudError("Couldn't reach Microsoft 365.") from exc
        if resp.status_code == 409:
            raise CloudError(f"'{path}' already exists. Ask the user whether to overwrite it, or choose another name.")
        raise_for(resp, "write the file")
        item = resp.json()
        return CloudFile(item["id"], item["name"], path, item.get("file", {}).get("mimeType", ""), len(data),
                         item.get("eTag") or item.get("lastModifiedDateTime", ""), item.get("webUrl", ""))
