"""Catalog of connection types shown on the Connections dashboard.

Each type declares its category and the fields the user fills in. The API
validates against this and the UI renders its form from it, so adding a new
system is a data change here, not new UI code. Fields marked `secret` go only
into the encrypted vault; everything else is stored as non-secret metadata so
it can be shown back to the user.
"""

from dataclasses import dataclass, field, replace
from typing import Any, Literal

FieldKind = Literal["text", "password", "url", "number", "select", "textarea", "checkbox"]


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: FieldKind = "text"
    required: bool = False
    secret: bool = False
    placeholder: str = ""
    help: str = ""
    options: tuple[tuple[str, str], ...] = ()  # (value, label) for kind="select"
    default: str | bool | None = None
    # Show only when another field has one of these values, e.g. {"auth": ("basic",)}.
    show_if: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "key": self.key, "label": self.label, "kind": self.kind, "required": self.required,
            "secret": self.secret, "placeholder": self.placeholder, "help": self.help,
            "options": [{"value": v, "label": lbl} for v, lbl in self.options],
            "default": self.default, "show_if": {k: list(v) for k, v in self.show_if.items()},
        }


@dataclass(frozen=True)
class ConnectionType:
    id: str
    category: str
    label: str
    description: str
    fields: tuple[Field, ...]
    docs: str = ""  # where to get the credentials, shown above the form
    # Fields that name a host/URL; used for the reachability check.
    host_field: str | None = None
    port_field: str | None = None
    default_port: int | None = None
    oauth: bool = False  # after saving, the user signs in with the provider ("Connect")

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id, "category": self.category, "label": self.label, "description": self.description,
            "docs": self.docs, "fields": [f.public() for f in self.fields], "oauth": self.oauth,
        }


@dataclass(frozen=True)
class Category:
    id: str
    label: str
    description: str


CATEGORIES: tuple[Category, ...] = (
    Category("documents", "Unstructured documents", "Files the assistant can search and cite: Drive, OneDrive, SharePoint, folders."),
    Category("databases", "Databases", "Query your data. Connections are read-only unless you explicitly allow writes."),
    Category("apis", "Other systems (APIs)", "Any service that publishes an OpenAPI/Swagger description: ticketing, CRM, internal tools. The assistant reads it and uses the API with your credentials."),
    Category("erp", "ERP & business systems", "Look up records and prepare documents in your ERP, with your own credentials."),
)

_NAME = Field("label", "Connection name", required=True, placeholder="e.g. Finance warehouse",
              help="Shown in the dashboard and used when you ask the assistant about this source.")


def _db_fields(*, port: int, extra: tuple[Field, ...] = (), db_label: str = "Database name") -> tuple[Field, ...]:
    return (
        _NAME,
        Field("host", "Host", required=True, placeholder="db.example.com"),
        Field("port", "Port", "number", placeholder=str(port), default=str(port)),
        Field("database", db_label, required=True),
        Field("username", "Username", required=True),
        Field("password", "Password", "password", required=True, secret=True),
        *extra,
        Field("ssl", "Encrypt the connection (TLS)", "checkbox", default=True),
        Field("read_only", "Read-only (recommended)", "checkbox", default=True,
              help="When on, the assistant can only run SELECT queries on this database."),
    )


def _oauth_app(provider: str) -> tuple[Field, ...]:
    return (
        Field("client_id", "Client ID", required=True, help=f"From your {provider} app registration."),
        Field("client_secret", "Client secret", "password", required=True, secret=True),
    )


DOCS_FOLDER = Field("folder", "Folder to index", placeholder="Leave empty for everything",
                    help="Limit indexing to one folder: a path like Finance/2026 (or, for Drive, a folder ID). "
                         "New files the assistant creates are saved inside it too.")
ALLOW_WRITE = Field("allow_write", "Let the assistant create files here", "checkbox", default=False,
                    help="Asks for broader permission when you sign in. Every file it creates still needs your approval, "
                         "it never deletes anything, and it only replaces a file if you say so. Changing this means signing in again.")
SYNC = Field("sync", "Sync", "select", options=(("manual", "Manual only"), ("hourly", "Every hour"), ("daily", "Daily")),
             default="daily")

_TYPES: tuple[ConnectionType, ...] = (
    # ------------------------------------------------------------ any REST API
    ConnectionType(
        "openapi", "apis", "Any API (OpenAPI / Swagger)",
        "Connect any service that has an OpenAPI or Swagger description, with an API key, token, login or client credentials.",
        (
            _NAME,
            Field("spec_source", "API description", "select", default="url", options=(("url", "Download from an address"), ("paste", "Paste it here"))),
            Field("spec_url", "Address of the description", "url", required=True, show_if={"spec_source": ("url",)},
                  placeholder="https://api.example.com/openapi.json"),
            Field("spec_text", "OpenAPI / Swagger (JSON or YAML)", "textarea", required=True, secret=True, show_if={"spec_source": ("paste",)}),
            Field("base_url", "API address (optional)", "url", placeholder="https://api.example.com/v1",
                  help="Where calls are sent. Leave empty to use the address the description gives."),
            Field("auth", "Sign-in", "select", default="none", options=(
                ("none", "None"), ("api_key_header", "API key in a header"), ("api_key_query", "API key in the address"),
                ("bearer", "Bearer token"), ("basic", "User name and password"), ("oauth_cc", "OAuth client credentials"))),
            Field("auth_name", "Header / parameter name", placeholder="X-API-Key", show_if={"auth": ("api_key_header", "api_key_query")}),
            Field("api_key", "API key", "password", required=True, secret=True, show_if={"auth": ("api_key_header", "api_key_query")}),
            Field("token", "Token", "password", required=True, secret=True, show_if={"auth": ("bearer",)}),
            Field("username", "User name", required=True, secret=True, show_if={"auth": ("basic",)}),
            Field("password", "Password", "password", required=True, secret=True, show_if={"auth": ("basic",)}),
            Field("token_url", "Token address", "url", required=True, show_if={"auth": ("oauth_cc",)}, placeholder="https://auth.example.com/oauth/token"),
            Field("client_id", "Client ID", required=True, show_if={"auth": ("oauth_cc",)}),
            Field("client_secret", "Client secret", "password", required=True, secret=True, show_if={"auth": ("oauth_cc",)}),
            Field("scope", "Scope (optional)", show_if={"auth": ("oauth_cc",)}),
            Field("operations", "Operations the assistant may use", "textarea",
                  help="One operation id per line. Leave empty to allow every read-only (GET) operation. Preview the ids with the Operations button."),
            Field("allow_write", "Let the assistant change data", "checkbox", default=False,
                  help="Then operations that create, update or delete (POST, PUT, PATCH, DELETE) can be used, but only the ones you list above, "
                       "and each call shows its exact request for your approval first."),
        ),
        docs="Calls only go to public internet addresses unless your administrator has allowed an internal host. Credentials are stored "
             "encrypted and added to requests on the server; the assistant never sees them.",
        host_field="base_url",
    ),
    # ------------------------------------------------------------ documents
    ConnectionType(
        "google_drive", "documents", "Google Drive", "Index files from My Drive or a shared drive.",
        (_NAME, *_oauth_app("Google Cloud"), DOCS_FOLDER, ALLOW_WRITE, SYNC),
        docs="Create an OAuth client (Web application) in Google Cloud with the Drive API enabled. Add the redirect URL "
             "shown on this page as an authorized redirect URI, save here, then press Connect.",
        oauth=True,
    ),
    ConnectionType(
        "onedrive", "documents", "OneDrive / SharePoint", "Index files from OneDrive or a SharePoint document library.",
        (
            _NAME,
            Field("tenant_id", "Directory (tenant) ID", required=True, help="Azure portal > App registrations > Overview."),
            *_oauth_app("Microsoft Entra"),
            Field("source", "Source", "select", required=True, default="onedrive",
                  options=(("onedrive", "My OneDrive"), ("sharepoint", "SharePoint site"))),
            Field("site_url", "SharePoint site URL", "url", required=True, show_if={"source": ("sharepoint",)},
                  placeholder="https://contoso.sharepoint.com/sites/finance"),
            DOCS_FOLDER, ALLOW_WRITE, SYNC,
        ),
        docs="Register an app in Microsoft Entra (Web platform), add the redirect URL shown on this page, add delegated "
             "Microsoft Graph permissions (Files.Read.All, Sites.Read.All, plus Files.ReadWrite.All and "
             "Sites.ReadWrite.All if you allow writing) and a client secret. Save here, then press Connect.",
        oauth=True,
    ),
    ConnectionType(
        "server_folder", "documents", "Server folder", "Index a folder on the machine running the assistant.",
        (_NAME, Field("path", "Folder path", required=True, placeholder="/srv/documents"), SYNC),
    ),
    # ------------------------------------------------------------ databases
    ConnectionType("postgres", "databases", "PostgreSQL", "PostgreSQL 12+ and compatible (Aurora, Supabase, Neon).",
                   _db_fields(port=5432), host_field="host", port_field="port", default_port=5432),
    ConnectionType("mysql", "databases", "MySQL / MariaDB", "MySQL 8+, MariaDB, Aurora MySQL.",
                   _db_fields(port=3306), host_field="host", port_field="port", default_port=3306),
    ConnectionType(
        "sqlserver", "databases", "Microsoft SQL Server", "SQL Server, Azure SQL, Synapse.",
        _db_fields(port=1433, extra=(
            Field("trust_server_certificate", "Trust server certificate", "checkbox", default=False,
                  help="Only for servers with a self-signed certificate."),
        )),
        host_field="host", port_field="port", default_port=1433,
    ),
    ConnectionType(
        "oracle", "databases", "Oracle Database", "Oracle 12c+ including Autonomous Database.",
        _db_fields(port=1521, db_label="Service name"), host_field="host", port_field="port", default_port=1521,
    ),
    ConnectionType(
        "sqlite", "databases", "SQLite file", "A SQLite database file on the server.",
        (
            _NAME,
            Field("path", "File path", required=True, placeholder="/srv/data/app.db"),
            Field("read_only", "Read-only (recommended)", "checkbox", default=True),
        ),
    ),
    ConnectionType(
        "other_db", "databases", "Other database (connection URL)",
        "Any database with a SQLAlchemy driver: Snowflake, BigQuery, Redshift, ClickHouse, DB2, and more.",
        (
            _NAME,
            Field("url", "SQLAlchemy connection URL", "password", required=True, secret=True,
                  placeholder="dialect+driver://user:password@host:port/database",
                  help="Treated as a secret because it usually contains the password."),
            Field("read_only", "Read-only (recommended)", "checkbox", default=True),
        ),
    ),
    # ------------------------------------------------------------ ERP
    ConnectionType(
        "sap", "erp", "SAP", "S/4HANA (on-premise or Cloud) and ECC through OData services.",
        (
            _NAME,
            Field("system", "System", "select", required=True, default="s4_cloud",
                  options=(("s4_cloud", "S/4HANA Cloud"), ("s4_onprem", "S/4HANA on-premise"), ("ecc", "ECC / Business Suite"))),
            Field("base_url", "Host URL", "url", required=True, placeholder="https://my123456-api.s4hana.cloud.sap"),
            Field("odata_root", "OData service root", default="/sap/opu/odata/sap", placeholder="/sap/opu/odata/sap",
                  help="Appended to the host URL. Use the default for standard S/4HANA and ECC OData services."),
            Field("sap_client", "SAP client", placeholder="100", show_if={"system": ("s4_onprem", "ecc")}),
            Field("auth", "Authentication", "select", required=True, default="basic",
                  options=(("basic", "Username and password"), ("oauth_client", "OAuth 2.0 client credentials"))),
            Field("username", "Username", required=True, show_if={"auth": ("basic",)}),
            Field("password", "Password", "password", required=True, secret=True, show_if={"auth": ("basic",)}),
            Field("token_url", "Token URL", "url", required=True, show_if={"auth": ("oauth_client",)}),
            Field("client_id", "Client ID", required=True, show_if={"auth": ("oauth_client",)}),
            Field("client_secret", "Client secret", "password", required=True, secret=True,
                  show_if={"auth": ("oauth_client",)}),
            Field("inventory_entity", "Stock lookup entity (optional)", placeholder="API_MATERIAL_STOCK_SRV/A_MatlStkInAcctMod", help="Override if your system uses a different service for stock levels."),
            Field("order_entity", "Order lookup entity (optional)", placeholder="API_SALES_ORDER_SRV/A_SalesOrder", help="Override if your system uses a different service for sales orders."),
            Field("allow_create", "Allow drafting documents (always needs your approval)", "checkbox", default=False),
        ),
        docs="Use a dedicated communication user with only the OData services you need. Business-user roles decide what "
             "the assistant can see.",
        host_field="base_url",
    ),
    ConnectionType(
        "oracle_fusion", "erp", "Oracle Fusion Cloud (ERP)", "Fusion Applications through the REST API.",
        (
            _NAME,
            Field("base_url", "Instance URL", "url", required=True, placeholder="https://xxxx.fa.us2.oraclecloud.com"),
            Field("api_version", "REST API version", default="11.13.18.05", placeholder="11.13.18.05"),
            Field("auth", "Authentication", "select", required=True, default="basic",
                  options=(("basic", "Username and password"), ("oauth_jwt", "OAuth 2.0 (Oracle IDCS / IAM)"))),
            Field("username", "Username", required=True, show_if={"auth": ("basic",)}),
            Field("password", "Password", "password", required=True, secret=True, show_if={"auth": ("basic",)}),
            Field("token_url", "Token URL", "url", required=True, show_if={"auth": ("oauth_jwt",)},
                  placeholder="https://idcs-xxxx.identity.oraclecloud.com/oauth2/v1/token"),
            Field("client_id", "Client ID", required=True, show_if={"auth": ("oauth_jwt",)}),
            Field("client_secret", "Client secret", "password", required=True, secret=True,
                  show_if={"auth": ("oauth_jwt",)}),
            Field("scope", "Scope", show_if={"auth": ("oauth_jwt",)}, placeholder="urn:opc:resource:consumer::all"),
            Field("inventory_entity", "Stock lookup entity (optional)", placeholder="inventoryOnhandBalances", help="Override if your system uses a different service for stock levels."),
            Field("order_entity", "Order lookup entity (optional)", placeholder="salesOrdersForOrderHub", help="Override if your system uses a different service for sales orders."),
            Field("allow_create", "Allow drafting documents (always needs your approval)", "checkbox", default=False),
        ),
        docs="Create an integration user with the roles for the REST resources you need (for example Accounts Payable "
             "Inquiry). Basic auth is fine for a trial; production tenants usually require OAuth.",
        host_field="base_url",
    ),
    ConnectionType(
        "dynamics365", "erp", "Microsoft Dynamics 365", "Dataverse (Sales, Customer Service), Finance & Operations, Business Central.",
        (
            _NAME,
            Field("product", "Product", "select", required=True, default="dataverse",
                  options=(("dataverse", "Dataverse / CE (Sales, Service)"), ("finops", "Finance & Operations"),
                           ("business_central", "Business Central"))),
            Field("environment_url", "Environment URL", "url", required=True,
                  placeholder="https://yourorg.crm.dynamics.com",
                  help="Dataverse: your org URL. Finance & Operations: your environment URL. "
                       "Business Central: https://api.businesscentral.dynamics.com"),
            Field("tenant_id", "Directory (tenant) ID", required=True),
            Field("client_id", "Application (client) ID", required=True),
            Field("client_secret", "Client secret", "password", required=True, secret=True),
            Field("bc_environment", "Business Central environment", default="production",
                  show_if={"product": ("business_central",)}),
            Field("bc_company", "Company ID or name", show_if={"product": ("business_central",)}),
            Field("inventory_entity", "Stock lookup entity (optional)", placeholder="Required for Finance & Operations", help="Override if your system uses a different service for stock levels."),
            Field("order_entity", "Order lookup entity (optional)", placeholder="SalesOrderHeadersV2", help="Override if your system uses a different service for sales orders."),
            Field("allow_create", "Allow drafting documents (always needs your approval)", "checkbox", default=False),
        ),
        docs="Register an app in Microsoft Entra, add a client secret, and create an application user in the Dynamics "
             "environment with a security role that limits what the assistant can reach.",
        host_field="environment_url",
    ),
    ConnectionType(
        "odoo", "erp", "Odoo", "Odoo 14+ (JSON-RPC) with your own API key.",
        (
            _NAME,
            Field("base_url", "Base URL", "url", required=True, placeholder="https://yourcompany.odoo.com"),
            Field("database", "Database", required=True),
            Field("username", "Username (login email)", required=True),
            Field("api_key", "API key", "password", required=True, secret=True,
                  help="Profile > Preferences > Account Security > New API Key."),
            Field("allow_create", "Allow drafting documents (always needs your approval)", "checkbox", default=False),
        ),
        host_field="base_url",
    ),
    ConnectionType(
        "erpnext", "erp", "ERPNext / Frappe", "ERPNext through its REST API with your own API key and secret.",
        (
            _NAME,
            Field("base_url", "Base URL", "url", required=True, placeholder="https://erp.yourcompany.com"),
            Field("api_key", "API key", required=True),
            Field("api_secret", "API secret", "password", required=True, secret=True,
                  help="User > Settings > API Access > Generate Keys."),
            Field("allow_create", "Allow drafting documents (always needs your approval)", "checkbox", default=False),
        ),
        host_field="base_url",
    ),
)

SENSITIVITY = Field(
    "sensitivity", "How sensitive is this data?", "select", default="internal",
    options=(("public", "Public"), ("internal", "Internal (default)"), ("restricted", "Restricted: only the local model may see it")),
    help="Restricted data is never sent to a cloud model. Once the assistant reads it, the conversation stays on the local "
         "model (and no outside image or video services) until you start a new one. If a local model isn't set up, the "
         "assistant will refuse instead. Note: documents are turned into searchable form with OpenAI when they are indexed, "
         "so keep truly restricted files out of the index unless a local model handles embeddings.")
# Every kind of connection can be marked, so an organisation can say "this ERP / this database / this folder is restricted".
TYPES: tuple[ConnectionType, ...] = tuple(replace(t, fields=(*t.fields, SENSITIVITY)) for t in _TYPES)

TYPES_BY_ID: dict[str, ConnectionType] = {t.id: t for t in TYPES}


def clean_values(ctype: ConnectionType, values: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """Normalise submitted values and return (cleaned, errors). Hidden fields are dropped."""
    errors: dict[str, str] = {}
    cleaned: dict[str, Any] = {}
    for f in ctype.fields:
        if any(str(values.get(k, _default(ctype, k))) not in allowed for k, allowed in f.show_if.items()):
            continue
        raw = values.get(f.key)
        if f.kind == "checkbox":
            cleaned[f.key] = bool(raw) if raw is not None else bool(f.default)
            continue
        text = "" if raw is None else str(raw).strip()
        if not text and f.default is not None and f.kind == "select":
            text = str(f.default)
        if not text:
            if f.required:
                errors[f.key] = f"{f.label} is required."
            continue
        if f.kind == "url" and not text.startswith(("http://", "https://")):
            errors[f.key] = f"{f.label} must start with http:// or https://."
        elif f.kind == "number" and not text.isdigit():
            errors[f.key] = f"{f.label} must be a number."
        elif f.kind == "select" and text not in {v for v, _ in f.options}:
            errors[f.key] = f"{f.label}: choose one of the listed options."
        cleaned[f.key] = text.rstrip("/") if f.kind == "url" else text
    return cleaned, errors


def _default(ctype: ConnectionType, key: str) -> str:
    for f in ctype.fields:
        if f.key == key:
            return "" if f.default is None else str(f.default)
    return ""
