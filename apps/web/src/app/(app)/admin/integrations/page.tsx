"use client";
import { useState, useSyncExternalStore } from "react";
import { Badge, Empty, ErrorNote, PageHead } from "@/components/ui";
import { api, fmtDate } from "@/lib/api";
import { useAct, useApi } from "@/lib/hooks";
type I = { id: string; kind: string; name: string; status: string; config: Record<string, unknown>; credential: { fingerprint: string } | null;
  last_test_result: { ok: boolean; detail: string } | null; last_sync_at: string | null;
  history: { id: string; direction: string; entity: string; status: string; attempts: number; error: string | null; conflict: unknown; at: string }[] };
type MB = { redirect_uri: string; oauth: boolean; presets: string[] };
const PROVIDER_HELP: Record<string, string> = {
  gmail: "Create an OAuth client (type: Web application) in Google Cloud Console with the Gmail API enabled, and add the redirect URI below.",
  outlook: "Register an app in Microsoft Entra (App registrations), add the redirect URI below as a Web platform, and create a client secret. Use tenant 'common' for any account, or your tenant ID to restrict to your organization.",
  imap: "Use any IMAP + SMTP account. For Gmail, turn on 2-Step Verification and create an app password.",
};
const PULLS = ["freshdesk", "zendesk", "mailbox"];
type Cat = { implemented: string[]; slack_mock_available?: boolean; teams_mock_available?: boolean; extension_points: { kind: string }[] };
const EVENTS = [["approval_requested", "Approval requested"], ["approval_reminder", "Reminder before expiry"], ["approval_outcome", "Approval outcome"]] as const;
const LABEL: Record<string, string> = { mailbox: "Support mailbox (Gmail / Outlook / IMAP)", zendesk: "Zendesk", freshdesk: "Freshdesk", generic_webhook: "Outgoing webhook", generic_rest: "Incoming REST API", email_intake: "Email to ticket",
  slack: "Slack approval alerts", teams: "Microsoft Teams approval alerts" };

function ConnectorSettings({ integration }: { integration: I }) {
  const [channel, setChannel] = useState(String(integration.config.channel ?? ""));
  const [events, setEvents] = useState<string[]>((integration.config.events as string[]) ?? []);
  const path = integration.kind === "slack" ? "slack" : "teams";
  const save = useAct(() => api(`/integrations/${integration.id}/${path}`, { method: "PATCH", json: { ...(path === "slack" ? { channel } : {}), events } }), [["integrations"]]);
  return <div className="mt-3 space-y-2 border-t border-line pt-3" data-testid={`${path}-settings`}>
    {path === "slack" && <label className="field max-w-xs"><span className="text-xs font-semibold">Slack channel</span><input className="input" value={channel} onChange={(event) => setChannel(event.target.value)} /></label>}
    <div className="flex flex-wrap gap-3 text-sm">{EVENTS.map(([key, label]) => <label key={key} className="flex items-center gap-1">
      <input type="checkbox" aria-label={`${integration.kind === "slack" ? "Slack" : "Teams"} event ${label}`} checked={events.includes(key)}
        onChange={(event) => setEvents(event.target.checked ? [...events, key] : events.filter((value) => value !== key))} />{label}</label>)}</div>
    <button className="btn btn-ghost" onClick={() => save.mutate(undefined)}>Save {integration.kind === "slack" ? "Slack" : "Teams"} settings</button>
    {save.isSuccess && <span className="text-sm text-verify">Settings saved</span>}<ErrorNote error={save.error} />
  </div>;
}
export default function Integrations() {
  const list = useApi<I[]>(["integrations"], "/integrations");
  const cat = useApi<Cat>(["icat"], "/integrations/catalog");
  const [kind, setKind] = useState("freshdesk"); const [name, setName] = useState(""); const [domain, setDomain] = useState(""); const [secret, setSecret] = useState(""); const [url, setUrl] = useState("");
  const [hook, setHook] = useState(""); const [token, setToken] = useState(""); const [channel, setChannel] = useState(""); const [useMock, setUseMock] = useState(false);
  const [events, setEvents] = useState<string[]>(EVENTS.map(([key]) => key));
  const [shown, setShown] = useState<string | null>(null);
  const [zdEmail, setZdEmail] = useState(""); const [provider, setProvider] = useState("gmail"); const [clientId, setClientId] = useState("");
  const [msTenant, setMsTenant] = useState("common"); const [preset, setPreset] = useState("gmail_app_password"); const [username, setUsername] = useState("");
  const [imapHost, setImapHost] = useState(""); const [smtpHost, setSmtpHost] = useState(""); const [address, setAddress] = useState(""); const [ack, setAck] = useState(true);
  // Hydration-safe read of ?mailbox_connected / ?mailbox_error set by the OAuth callback redirect.
  const search = useSyncExternalStore(() => () => {}, () => window.location.search, () => "");
  const q = new URLSearchParams(search);
  const flash = q.get("mailbox_connected") ? "Mailbox connected. New email will become tickets within a minute."
    : q.get("mailbox_error") ? `Mailbox sign-in failed: ${q.get("mailbox_error")}` : null;
  const inv = [["integrations"]];
  const connect = useAct(() => api<I & { generated_secret?: string }>("/integrations", { json: { kind, name: name || LABEL[kind], secret: secret || undefined,
    config: kind === "freshdesk" ? { domain } : kind === "generic_webhook" ? { url }
      : kind === "zendesk" ? { subdomain: domain, email: zdEmail }
      : kind === "mailbox" ? { provider, address: address || undefined, auto_acknowledge: ack,
          ...(provider === "imap" ? { preset: preset || undefined, username, imap_host: imapHost || undefined, smtp_host: smtpHost || undefined }
            : { client_id: clientId, ...(provider === "outlook" ? { ms_tenant: msTenant } : {}) }) }
      : kind === "slack" ? { webhook_url: hook || undefined, bot_token: token || undefined, channel: channel || undefined, events, use_mock: useMock || undefined }
      : kind === "teams" ? { webhook_url: hook || undefined, events, use_mock: useMock || undefined } : {} } }), inv);
  const test = useAct((id: string) => api(`/integrations/${id}/test`, { method: "POST" }), inv);
  const sync = useAct((id: string) => api(`/integrations/${id}/sync`, { method: "POST" }), inv);
  const revoke = useAct((id: string) => api(`/integrations/${id}/revoke`, { method: "POST" }), inv);
  const signIn = useAct((id: string) => api<{ url: string }>(`/integrations/${id}/mailbox/oauth/start`, { method: "POST" }).then((r) => { window.location.href = r.url; }), inv);
  const retry = useAct((v: { i: string; j: string }) => api(`/integrations/${v.i}/sync-jobs/${v.j}/retry`, { method: "POST" }), inv);
  return <div><PageHead title="Integrations" description="Connect ticket sources and optional approval alerts. Credentials are encrypted and never shown again." />
    <form className="panel mb-6 grid gap-3 p-4 md:grid-cols-[180px_1fr_1fr_auto] md:items-end" onSubmit={(e) => { e.preventDefault(); connect.mutate(undefined, { onSuccess: (r) => { setShown(r.generated_secret ?? null); setSecret(""); } }); }}>
      <label className="field"><span className="text-sm font-semibold">Connect</span><select className="input" value={kind} onChange={(e) => setKind(e.target.value)}>{cat.data?.implemented.map((k) => <option key={k} value={k}>{LABEL[k] ?? k}</option>)}</select></label>
      <label className="field"><span className="text-sm font-semibold">Name</span><input className="input" value={name} onChange={(e) => setName(e.target.value)} placeholder={LABEL[kind]} /></label>
      {kind === "zendesk" ? <div className="grid grid-cols-3 gap-2" data-testid="zendesk-connect"><label className="field"><span className="text-sm font-semibold">Subdomain</span><input className="input" required placeholder="acme" value={domain} onChange={(e) => setDomain(e.target.value)} /></label>
        <label className="field"><span className="text-sm font-semibold">Agent email</span><input className="input" type="email" required value={zdEmail} onChange={(e) => setZdEmail(e.target.value)} /></label>
        <label className="field"><span className="text-sm font-semibold">API token</span><input className="input" type="password" required value={secret} onChange={(e) => setSecret(e.target.value)} /></label></div>
       : kind === "mailbox" ? <div className="grid gap-2" data-testid="mailbox-connect">
        <div className="grid grid-cols-2 gap-2"><label className="field"><span className="text-sm font-semibold">Email provider</span><select className="input" value={provider} onChange={(e) => setProvider(e.target.value)}>
          <option value="gmail">Gmail / Google Workspace (sign in)</option><option value="outlook">Outlook / Microsoft 365 (sign in)</option><option value="imap">Other (IMAP + SMTP)</option></select></label>
          <label className="field"><span className="text-sm font-semibold">Support address</span><input className="input" type="email" placeholder="support@yourcompany.com" value={address} onChange={(e) => setAddress(e.target.value)} /></label></div>
        <p className="text-xs text-slate">{PROVIDER_HELP[provider]}</p>
        {provider === "imap" ? <div className="grid grid-cols-2 gap-2">
          <label className="field"><span className="text-sm font-semibold">Preset</span><select className="input" value={preset} onChange={(e) => setPreset(e.target.value)}>
            <option value="gmail_app_password">Gmail (app password)</option><option value="outlook_com">Outlook.com</option><option value="icloud">iCloud Mail</option><option value="yahoo">Yahoo Mail</option><option value="">Custom servers</option></select></label>
          <label className="field"><span className="text-sm font-semibold">Username</span><input className="input" required value={username} onChange={(e) => setUsername(e.target.value)} /></label>
          {!preset && <><label className="field"><span className="text-sm font-semibold">IMAP server</span><input className="input" required value={imapHost} onChange={(e) => setImapHost(e.target.value)} /></label>
            <label className="field"><span className="text-sm font-semibold">SMTP server</span><input className="input" required value={smtpHost} onChange={(e) => setSmtpHost(e.target.value)} /></label></>}
          <label className="field col-span-2"><span className="text-sm font-semibold">Password / app password</span><input className="input" type="password" required value={secret} onChange={(e) => setSecret(e.target.value)} /></label></div>
        : <div className="grid grid-cols-2 gap-2"><label className="field"><span className="text-sm font-semibold">OAuth client ID</span><input className="input" required value={clientId} onChange={(e) => setClientId(e.target.value)} /></label>
          <label className="field"><span className="text-sm font-semibold">OAuth client secret</span><input className="input" type="password" required value={secret} onChange={(e) => setSecret(e.target.value)} /></label>
          {provider === "outlook" && <label className="field"><span className="text-sm font-semibold">Tenant</span><input className="input" value={msTenant} onChange={(e) => setMsTenant(e.target.value)} /></label>}</div>}
        <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />Email customers a ticket number when their message arrives</label></div>
       : kind === "freshdesk" ? <div className="grid grid-cols-2 gap-2"><label className="field"><span className="text-sm font-semibold">Subdomain</span><input className="input" required placeholder="acme" value={domain} onChange={(e) => setDomain(e.target.value)} /></label>
        <label className="field"><span className="text-sm font-semibold">API key</span><input className="input" type="password" required value={secret} onChange={(e) => setSecret(e.target.value)} /></label></div>
       : kind === "generic_webhook" ? <label className="field"><span className="text-sm font-semibold">URL</span><input className="input" type="url" required value={url} onChange={(e) => setUrl(e.target.value)} /></label>
       : kind === "slack" ? <div className="grid gap-2" data-testid="slack-connect">
          <label className="field"><span className="text-sm font-semibold">Incoming webhook URL</span><input className="input" type="password" value={hook} onChange={(event) => setHook(event.target.value)} /></label>
          <label className="field"><span className="text-sm font-semibold">Bot token (optional)</span><input className="input" type="password" value={token} onChange={(event) => setToken(event.target.value)} /></label>
          <label className="field"><span className="text-sm font-semibold">Channel</span><input className="input" value={channel} onChange={(event) => setChannel(event.target.value)} placeholder="#it-approvals" /></label>
          {cat.data?.slack_mock_available && <label className="flex items-center gap-2 text-sm text-stop"><input type="checkbox" checked={useMock} onChange={(event) => setUseMock(event.target.checked)} />Use local MOCK Slack (development only)</label>}
        </div>
       : kind === "teams" ? <div className="grid gap-2" data-testid="teams-connect">
          <label className="field"><span className="text-sm font-semibold">Teams webhook URL</span><input className="input" type="password" value={hook} onChange={(event) => setHook(event.target.value)} /></label>
          {cat.data?.teams_mock_available && <label className="flex items-center gap-2 text-sm text-stop"><input type="checkbox" aria-label="Use local MOCK Teams (dev only)" checked={useMock} onChange={(event) => setUseMock(event.target.checked)} />Use local MOCK Teams (development only)</label>}
        </div>
       : kind === "email_intake" ? <label className="field"><span className="text-sm font-semibold">Shared secret for your mail relay</span><input className="input" type="password" value={secret} onChange={(e) => setSecret(e.target.value)} placeholder="leave blank to generate" /></label> : <span className="text-sm text-slate">A secret is generated for you.</span>}
      <button className="btn btn-primary">Connect</button>
      <div className="md:col-span-4"><ErrorNote error={connect.error || test.error || sync.error || revoke.error || signIn.error} />
        {flash && <p className="rounded bg-jolt-soft p-2 text-sm">{flash}</p>}
        {shown && <p className="rounded bg-jolt-soft p-2 text-sm">Copy this secret now; it won&apos;t be shown again: <code className="break-all">{shown}</code></p>}</div></form>
    {!list.data?.length ? <Empty>No integrations yet.</Empty> : <div className="space-y-4">{list.data.map((i) => <div key={i.id} className="panel p-4">
      <div className="flex flex-wrap items-center gap-2"><b>{i.name}</b><span className="text-sm text-slate">{LABEL[i.kind] ?? i.kind}</span><Badge value={i.status} />
        {i.credential && <span className="text-xs text-slate">key ••••{i.credential.fingerprint.slice(-4)}</span>}
        <span className="ml-auto flex gap-2">{i.status !== "revoked" && <><button className="btn btn-ghost px-2 py-1 text-xs" onClick={() => test.mutate(i.id)}>{["slack", "teams"].includes(i.kind) ? "Send test message" : "Test"}</button>
          {i.kind === "mailbox" && (i as I & { mailbox?: MB }).mailbox?.oauth && <button className="btn btn-primary px-2 py-1 text-xs" onClick={() => signIn.mutate(i.id)}>{i.status === "connected" ? "Sign in again" : `Sign in with ${i.config.provider === "gmail" ? "Google" : "Microsoft"}`}</button>}
          {PULLS.includes(i.kind) && <button className="btn btn-ghost px-2 py-1 text-xs" disabled={i.status !== "connected"} onClick={() => sync.mutate(i.id)}>{i.kind === "mailbox" ? "Check mail now" : "Sync now"}</button>}
          <button className="btn btn-ghost px-2 py-1 text-xs" onClick={() => confirm("Revoke this integration?") && revoke.mutate(i.id)}>Revoke</button></>}</span></div>
      {i.last_test_result && <p className={i.last_test_result.ok ? "mt-1 text-sm text-verify" : "mt-1 text-sm text-stop"}>{i.last_test_result.detail}</p>}
      {["slack", "teams"].includes(i.kind) && <><p className="mt-1 text-xs text-slate">{i.config.use_mock ? `MOCK ${i.kind === "slack" ? "Slack" : "Teams"} · development only` : "Production connector"}. Approval decisions still happen inside JoltIQ.</p>
        {i.status !== "revoked" && <ConnectorSettings integration={i} />}</>}
      {i.kind === "mailbox" && <p className="mt-1 text-xs text-slate">{String(i.config.address ?? "")} · checked every minute · public replies are emailed to the customer, internal notes never are.
        {(i as I & { mailbox?: MB }).mailbox?.oauth && <> Redirect URI for your OAuth app: <code className="break-all">{(i as I & { mailbox?: MB }).mailbox?.redirect_uri}</code></>}</p>}
      {i.kind === "generic_rest" && <p className="mt-1 text-xs text-slate">POST /api/v1/integrations/inbound/{i.id}/tickets with header Authorization: Bearer &lt;secret&gt;</p>}
      {i.kind === "email_intake" && <p className="mt-1 text-xs text-slate">Forward raw messages to POST /api/v1/integrations/email/inbound/{i.id}</p>}
      {i.history.length > 0 && <details className="mt-2 text-sm"><summary className="cursor-pointer">Sync history (last sync {fmtDate(i.last_sync_at)})</summary>
        <table className="table mt-1"><tbody>{i.history.map((h) => <tr key={h.id}><td>{h.direction} {h.entity}</td><td><Badge value={h.status === "ok" ? "VERIFIED" : h.status === "conflict" ? "PARTIAL" : "FAILED"} label={h.status} /></td>
          <td className="text-xs text-slate">{h.error ?? (h.conflict ? "changed in the other system" : "")}</td><td className="text-slate">{fmtDate(h.at)}</td>
          <td>{["failed", "dead", "conflict"].includes(h.status) && <button className="btn btn-ghost px-2 py-0.5 text-xs" onClick={() => retry.mutate({ i: i.id, j: h.id })}>Retry</button>}</td></tr>)}</tbody></table></details>}
    </div>)}</div>}
    <h2 className="mb-2 mt-8 text-lg font-bold">Not available yet</h2>
    <p className="text-sm text-slate">{cat.data?.extension_points.map((e) => e.kind.replaceAll("_", " ")).join(", ")}. These connectors are planned and documented, but not built.</p>
  </div>;
}
