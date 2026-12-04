# EphimerAI Assistant

Powered by the EphimerAI Agentic Engine.

Website: [ephimerai.com](https://ephimerai.com)

A self-hosted **vision + voice** AI assistant that runs in your laptop browser and installs on your phone as an app (PWA). Point the camera at something, talk to it, and let it act in your email, social, and ERP accounts, with your approval for every action that sends, posts, or writes.

- **Any provider:** OpenAI, Anthropic, Gemini, NVIDIA NIM, or local models (Ollama / vLLM) for text and vision; Whisper / Deepgram for speech-to-text; OpenAI / ElevenLabs / Kokoro / Piper for speech; DALL-E / Flux / Gemini for images; Kie.ai / Runway for video.
- **Your accounts, your tokens:** connectors sign in with *your* OAuth tokens or credentials, stored encrypted on your machine.
- **Human in the loop:** sending email, publishing posts, and creating ERP documents always pause for an Approve / Reject tap.

## Features

**Talk to it**
- **Hold to talk** (button, or the space bar on a laptop) or **hands-free mode**, which notices when you start and stop speaking and keeps the moment before you started so your first word isn't cut off.
- **Spoken replies** that start after the first sentence, not after the whole answer. Tap or start talking to interrupt it.
- Live waveform: cyan while you talk, amber while it speaks. Choose the voice and language, or turn speech off, in Settings.

**Show it things**
- Front or rear camera with a **shutter button**: one tap sends one photo, and you ask about it ("what is this?", "read this label").
- Optional **live mode** that shares a frame every 2 seconds, with a clear "LIVE" badge. Nothing is sent unless you tap the shutter or switch live mode on.

**Create**
- **Images** ("draw a logo for…") with OpenAI, Gemini or Flux, shown in the conversation.
- **Short videos** with Kie.ai or Runway. They take a minute or two; progress shows in the feed and the video appears when ready.

**Act in your accounts** (through MCP connectors; see [docs/CONNECTORS.md](docs/CONNECTORS.md))
| Account | It can | Needs your approval |
|---|---|---|
| **Email** (Gmail, or any IMAP/SMTP mailbox) | Search mail, read threads, draft replies | Sending an email |
| **Social** (LinkedIn, X) | Draft posts, fetch mentions | Publishing a post |
| **ERP** (SAP, Odoo, ERPNext) | Look up records, check inventory and order status | Creating a document (always as a draft) |

Approval requests appear as a card on **every device you're signed in on**. You can edit the email or post text before approving, and they expire if you don't answer. ERP lookups and search results show as tables.

**Ask it what it can do**
- Ask "what can you do?" or "how do I connect Gmail?" and the assistant answers from a built-in help library, **based on what you've set up**: it names what works right now and links to the Settings section for anything that doesn't.
- A **Help** button opens every feature with its status (Ready / Set up), how to use it, and examples you can tap to try.
- The empty screen suggests a few things to try, again based on what's ready.

**Set up and stay in control**
- **Everything is configured at `/settings`**: paste and test API keys, pick which provider and model does each job (text, vision, speech-to-text, speech, images, video), connect accounts with one click, and review a log of recent actions.
- **Safety limits:** tools are off unless allowed, each session has a token and cost budget (defaults: 200,000 tokens / $2), actions are rate-limited, and every tool action is recorded in the activity log.
- **Private by design:** keys and account tokens are stored encrypted on your machine, the app is protected by an access code, and nothing is sent to anyone but the AI providers and accounts you set up.

**Works everywhere**
- Laptop browser, or installed on your phone's home screen as an app (PWA) on iPhone and Android.
- Handles phone realities: notch and home-bar safe areas, recovers when a call or app switch interrupts the mic or camera, reconnects after network drops, and keeps the screen awake in hands-free mode.

> **Status:** the assistant, documents with citations, SQL databases, OpenAPI integrations, approvals, organisations and single sign-on are built and covered by the test suites. A browser test with real speech and camera and live calls to OpenAI, Anthropic, Gemini and Kie.ai pass, and voice and camera work on a real phone over LAN HTTPS. Not yet confirmed with live Gmail, LinkedIn, X, ERP, Google Drive or OneDrive accounts; reports welcome. Charts and adding your own MCP server are not built yet. See [Roadmap](#roadmap).

---

## Quick start

### 1. Get the code
```bash
git clone https://github.com/muthsun15git/EphimerAI.git
cd EphimerAI
```

### 2. Run the setup wizard
| macOS / Linux / WSL | Windows |
|---|---|
| `./setup.sh` | `setup.bat` |

The wizard:
1. Checks for **Docker** (recommended) or **Python 3.12+ and Node.js 20+** (native mode).
2. Creates `.env` with freshly generated secrets: session key, vault encryption key, and your **access code**.
3. Optionally takes your OpenAI / Anthropic key. You can skip this and add keys later in the browser.
4. Asks how phones should reach the app over HTTPS (see below), then starts everything.

### 3. Open it
The wizard prints the URL and your access code (the *setup code*). Enter it and the assistant helps you create your account and emails you a personal key for next time (see [docs/ACCOUNTS.md](docs/ACCOUNTS.md); set `SMTP_*` in `.env` for email). Then open **Settings** to paste API keys and connect Gmail, LinkedIn, X, or your ERP. You never need to edit `.env` by hand.

Later runs: `./setup.sh start` / `setup.bat start` reuses your choices; `stop` shuts everything down.

---

## Using it on your phone (HTTPS)

Phone browsers only allow the **camera and microphone on HTTPS**. Pick one option in the wizard:

| Option | Best for | What you do |
|---|---|---|
| **tailscale** (recommended) | Your own phone, anywhere | Install [Tailscale](https://tailscale.com/download) on the computer and the phone, sign in to both, and enable *HTTPS Certificates* in the Tailscale admin console (DNS page). You get a URL like `https://my-laptop.tailnet.ts.net` with a real certificate. |
| **lan** (Docker mode) | Same Wi-Fi, no extra accounts | Caddy issues a local certificate for your LAN IP. Install its root certificate on the phone once (below). |
| **cloudflare** | Quick demo / sharing | Needs [`cloudflared`](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/). Gives a temporary public `https://*.trycloudflare.com` URL; it changes on every start. |
| **local** | This computer only | `localhost` counts as secure, so camera and mic work on the laptop. |

**Installing the Caddy root certificate (lan option):**
```bash
docker compose cp frontend:/data/caddy/pki/authorities/local/root.crt ./caddy-root.crt
```
- **iPhone:** AirDrop or email the file to yourself, open it, then go to *Settings → General → VPN & Device Management* and install it, then *Settings → General → About → Certificate Trust Settings* and enable full trust.
- **Android:** *Settings → Security → Encryption & credentials → Install a certificate → CA certificate*.

**LAN without Docker (native mode):** create a local CA and a certificate for your LAN IP, then serve HTTPS from uvicorn directly:
```bash
cd backend
python scripts/lan_cert.py 192.168.1.20          # your computer's Wi-Fi IP
PUBLIC_URL=https://192.168.1.20:8443 uvicorn app.main:app --host 0.0.0.0 --port 8443 \
  --ssl-certfile data/tls/server.crt --ssl-keyfile data/tls/server.key
```
Install `backend/data/tls/ca/ephimerai-local-ca.crt` on the phone as above, then open `https://192.168.1.20:8443`. The phone must be on the same Wi-Fi, and your firewall must allow inbound connections on port 8443. On the laptop itself, use `http://localhost:8000` rather than clicking past a certificate warning: browsers may then block the audio scripts the mic needs.

**Install as an app:** open the URL, then *Share → Add to Home Screen* (iOS Safari) or *⋮ → Install app* (Android Chrome).

### Phone troubleshooting
| Symptom | Fix |
|---|---|
| "The microphone/camera needs HTTPS" | You opened an `http://` address. Use the `https://` URL the wizard printed. |
| Permission was denied | iOS: *Settings → Safari → Camera / Microphone* (or the site's **aA** menu). Android: tap the lock icon in the address bar → *Permissions*. |
| No sound from the assistant on iPhone | Turn off silent mode (the ring/silent switch or Action button), then tap the screen once. iOS only plays web audio after a tap. |
| "The microphone/camera was interrupted" | A call, Siri or switching apps took the device away. Tap the mic or turn the camera on again. |
| Hands-free stops when the screen locks | Phones pause web apps in the background. The app keeps the screen awake while **Auto** is on; leave it in the foreground. |
| Stuck on an old version after an update | Close the installed app fully and reopen it, or pull to refresh in the browser. |

---

## Architecture

```text
 Phone / laptop browser (PWA)
   │  HTTPS + WSS (one origin)
   ▼
 Caddy (Docker) ─or─ FastAPI static (native)      ◄── Tailscale Serve / Cloudflare Tunnel
   ├── /            static Next.js export
   ├── /api/*       FastAPI REST (auth, settings, OAuth callbacks)
   └── /ws/session  realtime audio, frames, events
                      │
          Agent orchestrator ── Guardrails (allow-list, budgets, HITL, audit log)
             │            │
      Modality router   MCP client ── mcp_email / mcp_social / mcp_erp
   (text, vision, STT,                  (per-user tokens from the encrypted vault)
    TTS, image, video)
```

| Path | What lives there |
|---|---|
| `backend/app/security/vault.py` | Fernet-encrypted per-user credentials, with key rotation |
| `backend/app/security/guardrails.py` | Default-deny tool policies, session token/cost budgets, rate limits, approval gate, audit log |
| `backend/app/security/auth.py` | Signed session cookie for the UI and WebSocket |
| `backend/app/main.py` | App wiring, health checks, `/ws/session` |
| `frontend/` | Next.js 15 static export, Tailwind, PWA manifest + service worker |
| `deploy/Caddyfile` | TLS, same-origin reverse proxy, security headers |

### Configuration
All settings are documented in [`.env.example`](.env.example). Keys entered at `/settings` are stored encrypted in the database and take precedence over `.env`.

To rotate the vault key, put a new key **first** in `VAULT_KEY=new,old` and restart. Old secrets stay readable and are re-encrypted with the new key.

---

## Development

**With conda (recommended on Windows):**
```bash
conda env create -f environment.yml      # once; later: conda env update -f environment.yml --prune
conda activate claw-assistant
setup.bat            # or ./setup.sh - in native mode it installs into the active conda env
cd backend && pytest
```

**With venv:**
```bash
# backend
cd backend
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest
uvicorn app.main:app --reload --port 8000

# frontend (separate terminal)
cd frontend
npm install
NEXT_PUBLIC_BACKEND_URL=http://localhost:8000 npm run dev   # http://localhost:3000
```

### Help articles
The in-app help lives in [`backend/app/help/articles/`](backend/app/help/articles), one markdown file per feature. The header says when the feature is usable (`requires: email` or `requires: image`), and which examples to offer:
```markdown
---
title: Email
summary: Search and read your mail, draft replies, and send with your approval.
requires: email
order: 60
suggest: Summarize my unread email
examples:
  - Find the last invoice from Acme
---
- Search: ask for mail by sender, subject, date or topic.
```
`requires` takes `text`, `vision`, `stt`, `tts`, `image`, `video` (ready when a provider for it is set up) or `email`, `social`, `erp` (ready when that account is connected). When you add a feature, add or update its article; `pytest` checks that every article parses.

### Tests
| Command | What it checks | Costs money? |
|---|---|---|
| `cd backend && pytest` | Vault, guardrails, router, realtime loop, OAuth, and the MCP connectors against fake upstream APIs | No |
| `cd frontend && npm run typecheck && npm run build` | Types and the static export | No |
| `python backend/scripts/smoke_providers.py` | One real call per configured provider (add `--video` for a Kie.ai/Runway video job) | A few cents; video costs credits |
| `python backend/scripts/smoke_realtime.py` | A full voice turn against a running server | A few cents |

CI ([.github/workflows/ci.yml](.github/workflows/ci.yml)) runs the free checks on every push and pull request, lints the setup script, validates `docker-compose.yml`, and builds both Docker images.

---

## Roadmap

- [x] **Phase 0:** repo skeleton, setup wizards, Docker/native modes, HTTPS via Caddy / Tailscale / Cloudflare, PWA shell
- [x] **Phase 1:** settings, database, encrypted vault, guardrails (HITL approvals, budgets, rate limits, audit), sign-in, WebSocket handshake
- [x] **Phase 2:** modality router and provider adapters (Anthropic, OpenAI-compatible incl. NIM/Ollama/vLLM, Gemini, OpenAI/Deepgram STT, OpenAI/ElevenLabs/local TTS, OpenAI/Gemini/Flux images, Kie.ai/Runway video) and the settings API. Live check: `python backend/scripts/smoke_providers.py`
- [x] **Phase 3:** realtime voice/vision agent loop over `/ws/session`: STT → LLM with camera frame + tools → sentence-streamed TTS, barge-in, multi-device approvals, image/video tools, media store. Live check against a running server: `python backend/scripts/smoke_realtime.py`
- [x] **Phase 4:** MCP connectors (Gmail/IMAP, LinkedIn/X, SAP/Odoo/ERPNext) with per-user credentials, OAuth2 flows (PKCE, refresh, revoke), and approval-gated actions. Setup guide: [docs/CONNECTORS.md](docs/CONNECTORS.md)
- [x] **Phase 5:** Vision + Voice workspace (push-to-talk, hands-free VAD, waveform, streaming TTS, camera with manual shutter + opt-in live sampling, multimodal feed with approval cards, media and data tables) and the `/settings` page (provider keys, routing, account connections, voice, activity log)
- [x] **Phase 6:** mobile hardening (iOS safe areas, no focus zoom, recovery from mic/camera/audio interruptions, screen wake lock in hands-free mode), CI, docs
- [x] **Phase 7:** help knowledge base: `get_help` tool and `/api/help` that answer from setup-aware articles, Help panel, help cards in the conversation, suggestion chips
- [x] **Phase 8:** "Ask my documents": uploads, Drive/OneDrive/SharePoint sync, search with citations, summaries
- [x] **Structured data:** spreadsheets and CSV as documents, SQL databases (read-only unless you allow changes)
- [x] **Integrations:** any OpenAPI or Swagger REST API from Connections ([guide](docs/API_CONNECTOR.md))
- [x] **Teams and control:** [organisations, roles and invites](docs/ORGANISATIONS.md), [approvals and audit](docs/GOVERNANCE.md), [data sovereignty](docs/SOVEREIGNTY.md), [role packs](docs/SKILLS.md), [single sign-on](docs/SIGN_IN.md), usage and cost
- [x] **Field and finance work:** [invoice reading and three-way match](docs/FINANCE.md), [barcode scanning and scheduled posts](docs/SCANNING_AND_SCHEDULING.md)
- [ ] **Next:** charts over your data
- [ ] **Next:** add your own MCP server from Settings, under the same guardrails
- [ ] **Next:** lower cost per request, starting with the measurements on the usage page

## License
[MIT](LICENSE)
