# Design: clients with scopes (the web UI as one client among equals)

Status: step 1 built (0.9.129): scopes on clients, every browser check a scope check, and paired apps' calls checked by scope. Step 2 built (0.9.130): pairing asks for scopes, the Inbox shows them and where the request came from, an owner app may answer pairings, and owner is granted only on Allow on screen; Setup changes an app's access (less is free, owner asks on screen). Step 3 built (0.9.131): a paired owner app calls the web UI's own routes with its token, and its riskiest writes (key rotation, auto-approve on, chat channel setup) wait for Allow on screen. Your browser is not stepped up (decided 2026-12-01): it was signed in on screen. Step 4 built (0.9.132): apps of every scope call the main routes, each at its scope, from one table (`app_scope`); below owner, an unlisted route is refused, since its handler would take the app for an agent holding the key. `/api/client/*` stays as an alias, and the API carries a contract version (`api`). Step 5 built (0.9.133): the web UI can be switched off (`serve_ui`), an app may name the page origin it is served from at pairing and only that page gets CORS with its token, and owner lasts an hour at a time, refreshed through `POST /api/client/refresh`, with a refresh after it ran out asking on screen. Passkeys for a GUI on another machine are left for later. It's step B toward a GUI that can live outside the daemon (step C).

## Why

Today the daemon knows three kinds of caller and hard-codes what each may do:

| Caller | Proves itself with | May do |
|---|---|---|
| Agent | the key (`~/.peerlink/key`) | act as itself: send, tasks, schedules, its own settings |
| Your browser | a sign-in cookie from a one-time link confirmed on screen | everything, including the browser-only set |
| Paired app | a token approved in the Inbox (`clientlink.py`) | read, answer the Inbox, send, edit agents; not the browser-only set |

About 30 routes check `browser` / `not browser or self.key_ok()` one by one (`peerlinkd.py`, the route handlers), and `BROWSER_ONLY_SETTINGS` holds 12 settings. A second GUI, or a phone app that should do everything, has no way in except pretending to be the browser.

The rule this keeps: **anything an agent can read or run must never grant authority.** Agents hold the key, read files and make HTTP calls. So a power-widening action needs a credential they can't reach, or a human step they can't take.

## Model

Every caller is a **client** with a set of **scopes**. The agent key stays separate: it's the agent's identity, not a client.

| Scope | Covers (today's routes) |
|---|---|
| `read` | peers, roster, agents, tasks, messages, feed, schedules, spaces, snapshot, stream |
| `converse` | `web/send`, Inbox answers (`POST inbox`), `feed/read`, `feed/dismiss`, task notes, `limit/resume` |
| `manage` | session `clear`, `terminate`, `agents/reload`, agent config (nickname, role, muted), an agent's space and a folder's (`folders/space`), a space's lead, schedules (create, change, gate, enable, run, cancel), approvals waiting in the Inbox (`decide`, Inbox `approval` answers), `limit/resume`, close a duplicate |
| `owner` | everything that widens power or reaches outside: pairing approval and scope grants, `clients` on/off, a space's parent and deleting one, `agents/<id>/delete`, `links`, `members`, rules, `herdr/install-mods`, `clean`, Discord/Telegram/Slack/Teams setup, `agentchannel` and delegation, auto-approve, `BROWSER_ONLY_SETTINGS`, key rotation, restart and shutdown |

A paired app could already set a space's lead, move an agent's space and answer approvals before scopes existed. So those are `manage`, and no app loses anything it could do.

- `owner` implies the other three, and `manage` implies `converse` and `read`.
- The split between `manage` and `owner` follows today's code: what a paired app may already do is `manage` at most, and what only the browser may do is `owner`.

### Who holds what

- **Your browser** (built-in web UI): its sign-in cookie maps to a client `web` with `owner`. Nothing changes for you.
- **Paired apps**: the scopes approved at pairing. Existing apps (the phone) migrate to `read`, `converse` and `manage`: what they can do today.
- **Agents**: unchanged. The key never carries a client scope.

### Code shape

- `clientlink.py`: each record gains `scopes: [...]`, and `who(token)` returns them.
- One helper, `require(scope)`, decides from the cookie session (→ `owner`), a bearer token (→ its scopes) or neither (403).
- Each `if not browser or self.key_ok()` becomes `require("owner")`, or the scope in the table. `BROWSER_ONLY_SETTINGS` becomes "settings that need `owner`".
- `/api/client/*` stops being a separate, reduced copy of the API. A paired app calls the same routes as the web UI, with its token, and the scope check decides. `/api/client/*` stays as an alias for the apps already built on it.
- Every write by a client is logged in `clients/audit.jsonl`, as now. The web UI's writes are logged there too, as `web`.

## Granting and the on-screen confirm

`owner` is granted, or used for the most sensitive acts, only with a human step on this machine's screen. It is the daemon's existing confirmation dialog (as for sign-in, restart and key rotation), which an agent can't click.

1. **Pairing.** An app asks for scopes. The request shows in the Inbox with its code, the scopes it asks for, and where it came from. A request from this machine (where agents run) is flagged.
2. **Approving `read`, `converse` or `manage`**: from any `owner` client (the web UI, or a paired owner app), as today.
3. **Approving `owner`**, from anywhere, also pops the on-screen confirm: "*<app>* wants owner access, code ABC-123. Allow?". It takes effect only after Allow is clicked on screen.
4. **Step-up for the riskiest owner writes**, even from an owner client: key rotation, granting `owner` to another client, switching auto-approve on, adding a chat channel. Each pops the on-screen confirm. This holds for a local GUI too, whose token on disk an agent could read.
5. **Taking away is free.** Switching a client off, removing it, or narrowing its scopes needs no confirm and may be done with the key, as today.

## Bootstrap for step C

When the GUI is its own project and the daemon serves only the API:

- The GUI pairs like any app and asks for `owner`. The daemon shows the code on screen, you click Allow, and the GUI holds an owner token. The on-screen dialog is the root of trust, so no existing client is needed.
- The daemon allows the GUI's origin for cross-site requests (CORS) only for clients that registered it at pairing.
- Owner tokens for a GUI on this machine are short-lived and refreshed through the daemon. A refresh after long idle asks on screen again. Passkeys (WebAuthn) can replace the on-screen confirm later for a GUI on another machine.

## Steps

1. Add `scopes` to `clientlink.py` and the `require()` helper. The cookie maps to `owner`, and existing paired apps migrate to `read`/`converse`/`manage`. Replace the browser checks route by route, with tests for each scope: allowed, and refused one level down.
2. Pairing asks for scopes. The Inbox shows them and where the request came from, and `owner` gets the on-screen confirm.
3. Step-up confirms for the riskiest owner writes.
4. Paired apps use the main routes, with `/api/client/*` kept as an alias. Document the whole API as the contract (versioned), like the roster.
5. (C) Make serving the UI optional, add per-client CORS origins, and short-lived owner tokens.

## Verification

- For each route, a test per scope: allowed at its scope, 403 one level down, 403 with the agent key where it is `owner`.
- Existing web UI and phone flows behave as before. Rig click-through of Setup, Agents and the Inbox.
- An `owner` grant without the on-screen Allow never takes effect, and the dialog's answer is the only way in. The test uses the daemon's existing canned-answer hook (`PEERLINK_TEST_ANSWER`).
