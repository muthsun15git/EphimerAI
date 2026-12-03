# Sign in with Google (and Microsoft)

Personal access keys keep working. Once a provider is configured, the sign-in page also shows **Sign in with …**.

## Google Workspace setup
1. In [Google Cloud console](https://console.cloud.google.com/apis/credentials), choose or create a project.
2. **OAuth consent screen:** User type **Internal** (only accounts in your Workspace). Scopes: `openid`, `email`, `profile`.
3. **Credentials > Create credentials > OAuth client ID > Web application.** Authorized redirect URI, exactly:
   `https://YOUR-DOMAIN/api/auth/oidc/google/callback`
4. Put these in the server's `.env` (don't send the secret to anyone), then restart:
```
OIDC_GOOGLE_CLIENT_ID=...
OIDC_GOOGLE_CLIENT_SECRET=...
OIDC_ALLOWED_DOMAINS=yourcompany.com
```
`PUBLIC_URL` must be your public https address, because the redirect URL is built from it.

**First time for people who already have a key:** existing accounts have not yet proven their email address, so Google sign-in asks them to sign in with the key once and press **Settings > Other ways to sign in > Link Google**. (Accounts whose key is emailed from now on, and then used, are recognised automatically.)

## Who gets in
1. A sign-in already linked to an account goes to that account. It is matched by the provider's permanent ID for the person, not by email.
2. Otherwise an account with the same email is used **only if that account has proven the address** (a key sent there was used to sign in). If not, the person is asked to link from Settings. Without this, someone who registered with another person's address would receive that person's sign-in.
3. Otherwise a new account is created **only** when the email's domain is in `OIDC_ALLOWED_DOMAINS` and Google says it is a Workspace account of that domain. They join as a member (the very first person becomes owner), without an invite. Leave the setting empty to allow only existing accounts.
4. Anyone else is refused and nothing is created.

Suspended members can't get in this way either. A person created this way has no key; *Lost your key?* emails one.

`OIDC_GROUP_DEPARTMENTS=group-id:Finance,group-id:Sales` sets a new person's department from the provider's `groups` claim. Groups never grant a role. (Google's sign-in token carries no groups; this applies to Microsoft Entra.)

## Microsoft Entra
Register a Web app with redirect URI `https://YOUR-DOMAIN/api/auth/oidc/microsoft/callback`, then set `OIDC_MICROSOFT_CLIENT_ID`, `OIDC_MICROSOFT_CLIENT_SECRET` and `OIDC_MICROSOFT_TENANT_ID`. A specific tenant ID is required; `common` is not accepted. Entra sends no "email verified" flag, so the address is trusted as far as your own directory is.

## Safety
Authorization code flow with PKCE; `state` is single-use and bound to the browser by a signed cookie; the ID token's signature (RS256/ES256 only), issuer, audience, expiry and nonce are checked against the provider's published keys. Attempts are rate-limited and written to the audit trail. Error messages are fixed text, never what the provider sent.

## Not included, and limits
- Verified with a stand-in provider that signs real tokens (tests and a real browser). **Not yet verified against Google or Microsoft.**
- Not built: using the sign-in to call other APIs on your behalf (delegated tokens / On-Behalf-Of), cloud secret stores such as Azure Key Vault, and AWS/GCP identity.
- Signing out of Google doesn't sign you out here; sessions last `SESSION_MAX_AGE_DAYS`. Suspend the member to cut access at once.
- Removing someone from your Workspace stops new Google sign-ins but not their key or current session: suspend them too.
- Pending sign-ins are held in memory: one server process.
