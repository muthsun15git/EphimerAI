# Connecting your accounts

The assistant acts in your email, social, and ERP accounts **as you**, using your own sign-in. You set up each connection once in **Settings → Connections**. Tokens and passwords are encrypted on your server and are never shared between users.

Sending an email, publishing a post, or creating an ERP document always shows an **Approve / Reject** card first.

| Connection | What the assistant can do | Needs approval |
|---|---|---|
| Gmail (OAuth) or any IMAP/SMTP mailbox | Search mail, read threads, draft and send email | Sending |
| LinkedIn | Draft and publish posts | Publishing |
| X (Twitter) | Draft and publish posts, read mentions | Publishing |
| SAP (OData) / Odoo / ERPNext | Look up records, stock, and order status; create draft documents | Creating documents |

> **Your redirect URL.** Gmail, LinkedIn, and X send you back to the app after you sign in. Settings shows the exact URL to register for each one: `{PUBLIC_URL}/api/auth/<provider>/callback`. It must match **exactly**, including `https`, the hostname, and no trailing slash. If you change how you reach the app (for example, switching to Tailscale), update the URL in each provider's console.

---

## Gmail

1. Open the [Google Cloud console](https://console.cloud.google.com/), create a project, and enable the **Gmail API** (*APIs & Services → Library*).
2. Configure the **OAuth consent screen**:
   - Choose *External* and fill in the app name and your email.
   - Under **Test users**, add the Gmail addresses that will connect.
   - Add the scopes `gmail.readonly` and `gmail.send`.
3. Go to *Credentials → Create credentials → OAuth client ID*, choose **Web application**, and add the redirect URL shown in Settings under *Authorized redirect URIs*.
4. In the app, paste the **Client ID** and **Client secret** under Gmail, then click **Connect Gmail**.

Notes:
- While the consent screen is in *Testing* mode, Google expires the connection after **7 days**. Reconnect when Settings asks, or publish the app. Gmail scopes are "restricted", so publishing for other people requires Google's verification.
- `http://localhost:8000` is accepted as a redirect URL. Any other host must use `https`.

## LinkedIn

1. Create an app at [LinkedIn Developers](https://www.linkedin.com/developers/apps). It must be linked to a LinkedIn Page; your own page is fine.
2. Under **Products**, add **Sign In with LinkedIn using OpenID Connect** and **Share on LinkedIn**.
3. Under **Auth**, add the redirect URL shown in Settings, and copy the **Client ID** and **Primary Client Secret**.
4. Paste them in Settings and click **Connect LinkedIn**.

Notes:
- LinkedIn tokens last 60 days and most apps don't get refresh tokens, so reconnect when Settings asks.
- LinkedIn has no API for reading a personal account's mentions.

## X (Twitter)

1. In the [X developer portal](https://developer.x.com/en/portal/dashboard), create a project and an app.
2. Open **User authentication settings**:
   - **App permissions:** *Read and write*
   - **Type of app:** *Web App, Automated App or Bot* (a confidential client)
   - **Callback URI:** the redirect URL shown in Settings
   - **Website URL:** any URL you control
3. Copy the **OAuth 2.0 Client ID and Client Secret**. The consumer keys are a different set and won't work here.
4. Paste them in Settings and click **Connect X**.

Notes:
- What you can do depends on your X API plan. Posting works on the free tier within its limits. Reading mentions needs a paid plan (Basic or higher), and otherwise returns a clear "access tier" error.

## IMAP / SMTP mailbox (alternative to Gmail OAuth)

Use this for any provider that supports IMAP, or for Gmail without setting up OAuth. The connection is tested before it's saved.

| Provider | IMAP | SMTP | Password |
|---|---|---|---|
| Gmail | `imap.gmail.com:993` | `smtp.gmail.com:465` | An [App Password](https://myaccount.google.com/apppasswords) (requires 2-Step Verification) |
| Fastmail | `imap.fastmail.com:993` | `smtp.fastmail.com:465` | An app password |
| iCloud | `imap.mail.me.com:993` | `smtp.mail.me.com:587` | An app-specific password |
| Self-hosted / other | Your provider's host, port 993 | Your provider's host, port 465 (SSL) or 587 (STARTTLS) | Your mailbox password |

Microsoft 365 and Outlook.com accounts often have IMAP password login disabled by the tenant; use another option for those.

## Company ERP

The assistant calls your ERP with **your own** credentials, so the ERP's role permissions decide what it can see and create. If your role can't do something, the assistant says so. It never uses a shared service account.

### Odoo
- **Base URL:** `https://yourcompany.odoo.com`
- **Database:** your database name (shown in the URL or on the database selector)
- **Username:** your login email
- **API key:** *Your profile → Preferences → Account Security → New API Key*

### ERPNext / Frappe
- **Base URL:** `https://erp.yourcompany.com`
- **API key and secret:** *User → (your user) → Settings → API Access → Generate Keys*

New documents are saved as drafts (`docstatus 0`), so a person still submits them in ERPNext.

### SAP S/4HANA / SAP BTP (OData)
- **Base URL:** the OData root, for example `https://<host>/sap/opu/odata/sap`
- **Authentication:**
  - **Basic:** your own SAP user and password.
  - **Bearer:** an OAuth access token issued to *you* through your identity provider or BTP (principal propagation).
  - Avoid technical communication users: they bypass per-user authorizations.
- **SAP client** (optional), for example `100`.
- **Entity paths:**
  - The defaults use the standard S/4HANA APIs: `API_SALES_ORDER_SRV/A_SalesOrder` for order status and `API_MATERIAL_STOCK_SRV/A_MatlStkInAcctMod` for stock. They must be activated in `/IWFND/MAINT_SERVICE`.
  - Override them in the connection form if your system uses different services.
- Write requests fetch a CSRF token automatically. Whether a new record starts as a draft depends on the OData service.

---

## Without the UI (API)

Everything in Settings is also available over the API (signed in with your session cookie):

| Endpoint | Purpose |
|---|---|
| `GET /api/connectors` | Status, redirect URLs, connected accounts |
| `PUT /api/connectors/apps/{google\|linkedin\|x}` | `{client_id, client_secret}` for your OAuth app |
| `GET /api/auth/{google\|linkedin\|x}/start` | Open in the browser to connect |
| `PUT /api/connectors/imap` | `{imap_host, imap_port, smtp_host, smtp_port, username, password, from_address}`. Tested before saving. |
| `PUT /api/connectors/erp` | `{kind: sap\|odoo\|erpnext, base_url, ...}`. Tested before saving. |
| `DELETE /api/connectors/{google\|linkedin\|x\|imap\|erp}` | Disconnect. OAuth tokens are revoked where the provider supports it. |


---

## Documents: Google Drive, OneDrive and SharePoint

Set up on the **Connections** page (Unstructured documents). The assistant indexes the files so you can ask about them
and get answers with the document and page. Each connection can also let the assistant **create files**
(summaries, reports, notes, tables); every save shows an **Approve / Reject** card first and you can edit the content
there. It never deletes anything, and it only replaces an existing file when you tell it to.

One redirect URL serves every Drive and OneDrive connection: **`{PUBLIC_URL}/api/connections/oauth/callback`**
(shown on the Connections page). Register it exactly, including `https` and no trailing slash.

### Google Drive
1. In the [Google Cloud console](https://console.cloud.google.com/), create a project and enable the **Google Drive API**.
2. Configure the OAuth consent screen (External; add yourself under **Test users**).
3. *Credentials → Create credentials → OAuth client ID → Web application*; add the redirect URL above.
4. On the Connections page choose **Google Drive**, paste the Client ID and secret, optionally a folder (a path like
   `Finance/2026`, or a folder ID), then **Save and test** and press **Connect**.

Notes:
- Reading asks only for `drive.readonly`. Turning on **Let the assistant create files** asks for the broader `drive`
  scope, so you sign in again after changing it.
- In *Testing* mode Google expires the sign-in after 7 days; press **Reconnect** when asked, or publish the app.
  `drive` is a restricted scope, so publishing for other people requires Google's verification.
- Google Docs, Sheets and Slides are exported to Word, Excel and PowerPoint and indexed.

### OneDrive / SharePoint
1. In the [Microsoft Entra admin center](https://entra.microsoft.com/), *App registrations → New registration*.
   Choose *Web* and add the redirect URL above.
2. Copy the **Application (client) ID** and **Directory (tenant) ID**; under *Certificates & secrets* add a client secret.
3. Under *API permissions → Microsoft Graph → Delegated*, add `Files.Read.All`, `Sites.Read.All` and `User.Read`
   (plus `Files.ReadWrite.All` and `Sites.ReadWrite.All` if you allow creating files). Some tenants need an admin to
   grant consent.
4. Choose **OneDrive / SharePoint**, pick *My OneDrive* or *SharePoint site* (paste the site URL, which uses its default
   document library), then **Save and test** and press **Connect**.

Notes: writes are limited to 4 MB per file. Files sync on the schedule you choose (manual, hourly or daily) or when you
press **Sync now**; at most 200 files per connection are indexed, so point it at a folder if you have more.

