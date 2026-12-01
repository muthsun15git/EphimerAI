"""In-memory fakes of the Google Drive v3 and Microsoft Graph APIs (plus their OAuth token endpoints).

Used through httpx.MockTransport, so the real client and service code runs end to end
without any network or accounts.
"""

import json
import re
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import httpx

FOLDER = "application/vnd.google-apps.folder"
GDOC = "application/vnd.google-apps.document"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class FakeCloud:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_forms: list[dict[str, str]] = []
        self.valid_code = "good-code"
        self.expires_in = 3600
        self.refresh_fails = False
        self.revoked = False  # every API call answers 401
        self.counter = 0
        # --- Google: id -> item
        self.g: dict[str, dict[str, Any]] = {}
        # --- Microsoft: path ("a/b/c.txt") -> item; folders end with "/"
        self.m: dict[str, dict[str, Any]] = {}
        self.sharepoint_sites = {"contoso.sharepoint.com:/sites/finance": "site-1"}

    def _id(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}{self.counter:04d}"

    # ------------------------------------------------------------ seeding helpers

    def g_folder(self, name: str, parent: str = "root") -> str:
        fid = self._id("gf")
        self.g[fid] = {"id": fid, "name": name, "mimeType": FOLDER, "parents": [parent]}
        return fid

    def g_file(self, name: str, data: bytes | str, parent: str = "root", mime: str = "application/octet-stream") -> str:
        fid = self._id("gx")
        data = data.encode() if isinstance(data, str) else data
        self.g[fid] = {"id": fid, "name": name, "mimeType": mime, "parents": [parent], "data": data,
                       "md5Checksum": f"md5-{self.counter}-{len(data)}", "modifiedTime": f"2026-01-{self.counter % 28 + 1:02d}T00:00:00Z"}
        return fid

    def g_edit(self, fid: str, data: bytes | str) -> None:
        self.g[fid]["data"] = data.encode() if isinstance(data, str) else data
        self.counter += 1
        self.g[fid]["md5Checksum"] = f"md5-{self.counter}"

    def m_file(self, path: str, data: bytes | str) -> None:
        self.counter += 1
        data = data.encode() if isinstance(data, str) else data
        self.m[path] = {"id": f"mx{self.counter:04d}", "name": path.rsplit("/", 1)[-1], "data": data, "eTag": f'"e{self.counter}"'}

    # ------------------------------------------------------------ dispatch

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = urlparse(str(request.url))
        host, path = url.hostname, unquote(url.path)
        if host == "oauth2.googleapis.com" or (host == "login.microsoftonline.com" and path.endswith("/token")):
            return self._token(request)
        if host == "www.googleapis.com":
            return self._google(request, url, path)
        if host == "graph.microsoft.com":
            return self._graph(request, url, path)
        return httpx.Response(404, json={"error": f"unexpected host {host}"})

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_forms.append(form)
        if form["grant_type"] == "refresh_token":
            if self.refresh_fails or form["refresh_token"] != "rt-1":
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Token revoked"})
            return httpx.Response(200, json={"access_token": f"at-refreshed-{len(self.token_forms)}", "expires_in": self.expires_in})
        if form.get("code") != self.valid_code or not form.get("code_verifier"):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad code"})
        return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-1", "expires_in": self.expires_in})

    def _unauth(self, request: httpx.Request) -> httpx.Response | None:
        if self.revoked or not request.headers.get("authorization", "").startswith("Bearer at-"):
            return httpx.Response(401, json={"error": {"message": "Invalid Credentials"}})
        return None

    # ------------------------------------------------------------ Google Drive

    def _google(self, request: httpx.Request, url, path: str) -> httpx.Response:
        if denied := self._unauth(request):
            return denied
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        method = request.method
        if path == "/drive/v3/about":
            return httpx.Response(200, json={"user": {"emailAddress": "ada@gmail.com"}})
        if path == "/drive/v3/files" and method == "GET":
            return self._g_list(q)
        if path == "/drive/v3/files" and method == "POST":
            body = json.loads(request.content)
            fid = self.g_folder(body["name"], body["parents"][0])
            return httpx.Response(200, json=self._g_public(self.g[fid]))
        if m := re.fullmatch(r"/drive/v3/files/([^/]+)/export", path):
            item = self.g.get(m.group(1))
            return httpx.Response(200, content=item["data"]) if item else httpx.Response(404, json={"error": {"message": "nf"}})
        if m := re.fullmatch(r"/drive/v3/files/([^/]+)", path):
            item = self.g.get(m.group(1))
            if not item:
                return httpx.Response(404, json={"error": {"message": "File not found"}})
            return httpx.Response(200, content=item["data"])
        if path == "/upload/drive/v3/files" and method == "POST":
            return self._g_upload_create(request)
        if m := re.fullmatch(r"/upload/drive/v3/files/([^/]+)", path) and method == "PATCH":
            item = self.g[re.fullmatch(r"/upload/drive/v3/files/([^/]+)", path).group(1)]
            self.g_edit(item["id"], request.content)
            return httpx.Response(200, json=self._g_public(item))
        return httpx.Response(404, json={"error": {"message": f"unhandled {method} {path}"}})

    def _g_list(self, q: dict[str, str]) -> httpx.Response:
        query = q["q"]
        parent = re.search(r"'((?:[^'\\]|\\.)*)' in parents", query).group(1)
        items = [i for i in self.g.values() if parent in i["parents"]]
        if "mimeType='" + FOLDER + "'" in query:
            items = [i for i in items if i["mimeType"] == FOLDER]
        if m := re.search(r" name='((?:[^'\\]|\\.)*)'", query):
            name = m.group(1).replace("\\'", "'").replace("\\\\", "\\")
            items = [i for i in items if i["name"] == name]
        return httpx.Response(200, json={"files": [self._g_public(i) for i in items]})

    @staticmethod
    def _g_public(item: dict[str, Any]) -> dict[str, Any]:
        out = {k: item[k] for k in ("id", "name", "mimeType") if k in item}
        if "data" in item:
            out["size"] = str(len(item["data"]))
            out["md5Checksum"] = item.get("md5Checksum")
            out["modifiedTime"] = item.get("modifiedTime")
            out["webViewLink"] = f"https://drive.google.com/file/d/{item['id']}"
        return out

    def _g_upload_create(self, request: httpx.Request) -> httpx.Response:
        boundary = re.search(r"boundary=(\S+)", request.headers["content-type"]).group(1).encode()
        parts = [p for p in request.content.split(b"--" + boundary) if p.strip(b"\r\n-")]
        meta = json.loads(parts[0].split(b"\r\n\r\n", 1)[1].strip())
        data = parts[1].split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")
        fid = self.g_file(meta["name"], data, meta["parents"][0], meta.get("mimeType", "application/octet-stream"))
        return httpx.Response(200, json=self._g_public(self.g[fid]))

    # ------------------------------------------------------------ Microsoft Graph

    def _graph(self, request: httpx.Request, url, path: str) -> httpx.Response:
        if denied := self._unauth(request):
            return denied
        path = path.removeprefix("/v1.0")
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if path == "/me":
            return httpx.Response(200, json={"userPrincipalName": "ada@contoso.com", "displayName": "Ada"})
        drive = re.match(r"(/me/drive|/sites/[^/]+/drive)(/|$)", path)
        if not drive and (m := re.fullmatch(r"/sites/(.+)", path)):
            site = self.sharepoint_sites.get(m.group(1))
            return httpx.Response(200, json={"id": site}) if site else httpx.Response(404, json={"error": {"message": "Site not found"}})
        if not drive:
            return httpx.Response(404, json={"error": {"message": f"unhandled {path}"}})
        rest = path[len(drive.group(1)):]
        if rest == "/root/children":
            return self._m_children("")
        if m := re.fullmatch(r"/root:/(.+):/children", rest):
            return self._m_children(m.group(1))
        if m := re.fullmatch(r"/items/([^/]+)/children", rest):
            folder = next((p for p, i in self.m.items() if i.get("id") == m.group(1) and p.endswith("/")), None)
            return self._m_children(folder.rstrip("/")) if folder else httpx.Response(404, json={"error": {"message": "nf"}})
        if m := re.fullmatch(r"/items/([^/]+)/content", rest):
            item = next((i for i in self.m.values() if i.get("id") == m.group(1)), None)
            return httpx.Response(200, content=item["data"]) if item else httpx.Response(404, json={"error": {"message": "nf"}})
        if m := re.fullmatch(r"/root:/(.+):/content", rest) and request.method == "PUT":
            target = re.fullmatch(r"/root:/(.+):/content", rest).group(1)
            if target in self.m and q.get("@microsoft.graph.conflictBehavior") == "fail":
                return httpx.Response(409, json={"error": {"message": "nameAlreadyExists"}})
            self.m_file(target, request.content)
            item = self.m[target]
            return httpx.Response(201, json={"id": item["id"], "name": item["name"], "eTag": item["eTag"],
                                             "file": {"mimeType": "application/octet-stream"}, "webUrl": f"https://contoso.example/{target}"})
        return httpx.Response(404, json={"error": {"message": f"unhandled {request.method} {rest}"}})

    def _m_children(self, folder: str) -> httpx.Response:
        prefix = folder + "/" if folder else ""
        seen, value = set(), []
        for p, item in list(self.m.items()):
            if not p.startswith(prefix) or p == prefix:
                continue
            first = p[len(prefix):].split("/", 1)
            if len(first) == 2 or p.endswith("/"):  # inside a subfolder
                name = first[0]
                if name in seen:
                    continue
                seen.add(name)
                fid = self.m.get(prefix + name + "/", {}).get("id")
                if fid is None:
                    self.counter += 1
                    fid = f"mf{self.counter:04d}"
                    self.m[prefix + name + "/"] = {"id": fid, "name": name}
                value.append({"id": fid, "name": name, "folder": {}})
            else:
                value.append({"id": item["id"], "name": item["name"], "file": {"mimeType": "application/octet-stream"},
                              "size": len(item["data"]), "eTag": item["eTag"], "webUrl": f"https://contoso.example/{p}"})
        return httpx.Response(200, json={"value": value})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)
