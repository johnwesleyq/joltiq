
## Zendesk (implemented)

Connect with `kind: "zendesk"`, `config: {"subdomain": "acme", "email": "agent@acme.com"}`, `secret: <API token>`
(Zendesk Admin Center → Apps and integrations → APIs → Zendesk API → add token). The worker pulls new/changed tickets every
10 minutes with the incremental cursor export (first sync backfills `backfill_days`, default 30). Public JoltIQ comments
are pushed as public Zendesk comments, internal notes as private ones; status changes map RESOLVED/CLOSED → `solved`,
AWAITING_CUSTOMER → `pending`, everything else → `open` (Zendesk closes solved tickets itself).

## Support mailbox: Gmail, Outlook / Microsoft 365, IMAP (implemented)

`kind: "mailbox"` turns a shared inbox into tickets and sends ticket replies from it.

| provider | config | secret | setup |
|---|---|---|---|
| `gmail` | `client_id`, optional `address` | OAuth client secret | Google Cloud → enable Gmail API → OAuth client (Web) with the redirect URI shown in JoltIQ → **Sign in with Google** |
| `outlook` | `client_id`, `ms_tenant` (default `common`) | OAuth client secret | Entra → App registration → Web redirect URI → client secret; delegated Mail.ReadWrite, Mail.Send, offline_access → **Sign in with Microsoft** |
| `imap` | `username`, `preset` (`gmail_app_password`, `outlook_com`, `icloud`, `yahoo`) or `imap_host`/`smtp_host`/ports | password / app password | none |

Redirect URI: `{API_PUBLIC_URL}/api/v1/integrations/mailbox/oauth/callback`. The OAuth `state` is HMAC-signed, names the
org and integration, and expires in 15 minutes. Refresh tokens are stored encrypted (rotated tokens are saved).

Behaviour: unread inbox mail is checked every minute; a message whose subject carries `[#123]` from the ticket's original
sender becomes a comment, anything else a new ticket (`external_ref = mail:<integration>:<sender>`), optionally
acknowledged with the ticket number. Messages are marked read only after the ticket/comment is written. Auto-replies,
bounces, bulk/list mail and JoltIQ's own messages (`X-JoltIQ-Sent`) are skipped, so autoresponders cannot loop. Public
comments are emailed as `Re: [#123] subject`; internal notes are never emailed. Sends go through the idempotent sync queue
(one email per comment, retried, dead-lettered with an admin alert).
