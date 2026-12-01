"""A tiny fake Gmail + ERPNext HTTP API for connector integration tests."""

import base64
import json
import socket
import threading
import time
from email import message_from_bytes, policy

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

ERP_TOKEN = "token key1:secret1"
GMAIL_TOKEN = "Bearer gmail-token"


def build_app(log: list) -> FastAPI:
    app = FastAPI()

    def erp_auth(request: Request):
        if request.headers.get("authorization") != ERP_TOKEN:
            return JSONResponse({"exception": "AuthenticationError"}, status_code=401)
        return None

    @app.get("/api/method/frappe.auth.get_logged_user")
    async def whoami(request: Request):
        return erp_auth(request) or {"message": "alice@corp.example"}

    @app.get("/api/resource/{doctype}")
    async def list_docs(doctype: str, request: Request):
        if denied := erp_auth(request):
            return denied
        log.append(("GET", doctype, dict(request.query_params)))
        if doctype == "Bin":
            return {"data": [
                {"item_code": "ITEM-1", "warehouse": "Stores", "actual_qty": 12, "projected_qty": 10},
                {"item_code": "ITEM-1", "warehouse": "Finished", "actual_qty": 3, "projected_qty": 3},
            ]}
        return {"data": [{"name": f"{doctype}-1"}]}

    @app.post("/api/resource/{doctype}")
    async def create_doc(doctype: str, request: Request):
        if denied := erp_auth(request):
            return denied
        body = await request.json()
        log.append(("POST", doctype, body))
        if doctype == "Payroll Entry":
            return JSONResponse({"exception": "frappe.exceptions.PermissionError"}, status_code=403)
        return {"data": {"name": "QTN-0001", "docstatus": body.get("docstatus")}}

    def gmail_auth(request: Request):
        if request.headers.get("authorization") != GMAIL_TOKEN:
            return JSONResponse({"error": {"code": 401}}, status_code=401)
        return None

    @app.get("/gmail/v1/users/me/profile")
    async def profile(request: Request):
        return gmail_auth(request) or {"emailAddress": "me@gmail.com"}

    @app.get("/gmail/v1/users/me/messages")
    async def messages(request: Request):
        if denied := gmail_auth(request):
            return denied
        log.append(("GMAIL_SEARCH", request.query_params.get("q")))
        return {"messages": [{"id": "m1", "threadId": "t1"}]}

    @app.get("/gmail/v1/users/me/messages/{mid}")
    async def message(mid: str, request: Request):
        return gmail_auth(request) or {
            "id": mid, "threadId": "t1", "snippet": "Invoice &amp; receipt", "labelIds": ["UNREAD"],
            "payload": {"headers": [{"name": "From", "value": "Bob <bob@x.com>"}, {"name": "Subject", "value": "Invoice"}]},
        }

    @app.get("/gmail/v1/users/me/threads/{tid}")
    async def thread(tid: str, request: Request):
        body = base64.urlsafe_b64encode(b"Hello, here is the invoice.").decode()
        return gmail_auth(request) or {"messages": [{
            "id": "m1", "payload": {
                "headers": [{"name": "From", "value": "bob@x.com"}, {"name": "Message-ID", "value": "<abc@x.com>"},
                            {"name": "Subject", "value": "Invoice"}],
                "mimeType": "multipart/alternative",
                "parts": [{"mimeType": "text/plain", "body": {"data": body}}],
            },
        }]}

    @app.post("/gmail/v1/users/me/messages/send")
    async def send(request: Request):
        if denied := gmail_auth(request):
            return denied
        payload = await request.json()
        msg = message_from_bytes(base64.urlsafe_b64decode(payload["raw"]), policy=policy.default)
        log.append(("GMAIL_SEND", {"to": msg["To"], "subject": msg["Subject"], "in_reply_to": msg["In-Reply-To"],
                                   "thread": payload.get("threadId"), "body": msg.get_content().strip()}))
        return {"id": "sent-1", "threadId": payload.get("threadId") or "t-new"}

    return app


class FakeUpstream:
    def __init__(self):
        self.log: list = []
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(build_app(self.log), port=self.port, log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "FakeUpstream":
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("fake upstream did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *_exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)

    def find(self, kind: str):
        return [entry for entry in self.log if entry[0] == kind]


def dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True)
