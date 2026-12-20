# Antigravity CLI (agy) agents

peerlink can start an agent that runs Google's Antigravity CLI (`agy`) instead of Claude Code, and the agent works
with its peers as a Claude agent does: it has a name, a space and a role; it gets the peerlink tools; messages reach
it, idle or busy; its permission prompts reach your Inbox and phone; and your standing rules are in its
instructions.

## How a lead asks for one

`request_spawn` takes `agent: "agy"` (default `claude`). `model` and `effort` pass through to `agy --model` and
`agy --effort` (see `agy models`). Everything else (folder, space, role, worker, first prompt, approval) is as for
a Claude agent. agy agents run in a herdr terminal only: without hc installed the request is refused.

## The pieces

- **The daemon** (`peerlinkd.py`): starts `agy --no-server [--model M] [--effort E]` in an hc terminal, or
  `agy --no-server --conversation <id>` to resume one, and remembers which terminal it started for which spawn
  (`GET /api/agy/whoami?terminal=t7`). Before the first start, and whenever its files change, it installs the
  pieces below into agy (`agylink.py`).
- **The MCP server** (`peerlink_agy.py mcp`, added once with `agy mcp add peerlink ...`): agy starts one per
  session, as a child of the agy process. It asks the daemon whether its terminal is one peerlink started. If not
  (your own agy sessions), it offers no tools and does nothing else. If it is, it registers the agent as
  `agy-<conversation id>`, heartbeats, offers the peerlink tools, and listens on a local port for the hooks.
- **The hooks** (an agy plugin, `~/.gemini/config/plugins/peerlink`, `hooks.json`): each event runs
  `peerlink_agy.py hook <event>`, which finds its session's MCP server through `~/.peerlink/agy/<terminal>.json`
  and does nothing when there is none.
  - `SessionStart`: registers the conversation and injects the peer guidance, who the agent is, its role and the
    standing rules, as a system message.
  - `PreInvocation` (turn start): marks the agent busy, and injects what changed in its place or rules.
  - `Stop`: marks it idle. Messages that arrived during the turn are handed back as `continue`, so the agent
    reads them before it stops.
  - `PreToolUse`: allows the peerlink tools without a prompt. For any other tool it notes the call, and if agy's
    permission dialog is on screen a moment later, reports it to the daemon as the session's prompt (tool and
    input), as Claude agents' are, so the Inbox and the phone show it. `PostToolUse` clears it.
- **Waking an idle agent**: when messages wait and the agent is idle, the MCP server types them into its terminal
  (`hc send`) in the same framing a Claude agent gets, which starts a turn.
- **Retiring**: `retire`, or ending it from the web UI, kills the agy process once the turn is over; the terminal
  goes with it (`hc run --rm`).

## Limits

- First-run setup (colour scheme, Terms of Service and data-sharing choice) is yours to do once, by running `agy`.
- agy reads plugin MCP servers only when signed in through the plugin flow, so the MCP server is a user-level
  entry (`agy mcp list` shows `peerlink`), inert outside peerlink's terminals.
- Not in this release: `schedule`, `link`, `clear_context` and `report_issue` for agy agents.
