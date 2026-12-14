# A2A Registry + Gateway PoC

**English** | [繁體中文](README.zh-TW.md)

A small, runnable proof of concept for letting AI agents from different teams work together safely. An AI assistant (the "orchestrating agent") can find expert agents owned by other teams, check whether the user is allowed to use them, hand them a task, and wait for the result. A2A (Agent2Agent) is the open protocol agents use to talk to each other. MCP (Model Context Protocol) is the protocol AI assistants use to call tools.

The core is plain Python 3.11+ standard library, with nothing to install. Two optional parts need packages (`pip install -r requirements-extras.txt`): semantic search and one agent built on the official A2A Python SDK.

## What is in it

```
Claude Code / demo runtime  (MCP client, signed in as a user)
        │  Bearer token
        ▼
Agent Gateway  :18000   one policy check point for MCP and A2A
        │               (poc/gateway.py, the agentgateway binary, or Bifrost)
        │  token exchange (the user's token is never forwarded)
        │  + a transaction token that says who started the request (Txn-Token service :18500)
        ▼
Agent Registry :18200   MCP server: search_agents, invoke_agent, provide_input,
        │               cancel_task, resource a2a-task://{agent}/{task}
        │  every A2A call goes back through the gateway
        ▼
Agent Gateway ──► A2A agents :18101-18105 (A2A 1.0, JSON-RPC; one of them runs on the official A2A SDK)
Mock IdP :18300  stands in for Keycloak (RS256 JWT, JWKS, RFC 8693 token exchange)
Keycloak :18080  optional, the real thing (keycloak/docker-compose.yml)
```

| Path | What it does |
|---|---|
| `poc/gateway.py` | Built-in gateway: decides which runtime sees which tools, who may call a tool, who may delegate to which agent, and who owns a task |
| `poc/agw_config.py` | Turns `config/policy.json` into an agentgateway config (CEL rules), so both gateways use one policy file |
| `poc/registry.py` + `poc/search.py` | Agent catalog, search (keywords, plus embeddings when installed), task correlation (SQLite), blocking task resource |
| `poc/policy.py` + `config/policy.json` | Policy rules. The file is reloaded when it changes |
| `poc/agents/` | A2A 1.0 server and four demo agents (IT helpdesk, KPI report analyst, expense approver, hidden security forensics), plus `sdk_agent.py`, a leave-request agent built on the official A2A SDK, and `consult.py`, how one agent asks another through the gateway |
| `poc/idp.py` + `config/users.json` | Fake users, groups and roles; token exchange rules |
| `poc/keycloak_realm.py` + `keycloak/` | Keycloak realm generated from the same config, and a compose file to run it |
| `poc/pdp.py` + `poc/approvals.py` + `poc/notify.py` | Policy decision point (used by every gateway), approval requests and their notifications |
| `poc/bifrost_config.py` + `bifrost/` | Bifrost as the gateway: its config, the container, and the plugin that asks the PDP (Go) |
| `poc/txn.py` | Transaction Token Service: one signed token per request that carries the user, the runtime, the purpose and the agents that delegated through every hop |
| `poc/tck_sut.py` | The PoC's A2A server set up for the official A2A TCK (compatibility test kit) |
| `poc/keycloak_delegation.py` | Keycloak delegation setup and a browser-style login for the delegation tests |
| `poc/common/trace.py` | W3C trace context across every hop, written to `var/traces.jsonl` and optionally sent over OTLP |
| `tests/` | 50 acceptance tests (search, authorization, approvals, transaction tokens, agents asking agents, async tasks, tracing, the SDK agent), 6 A2A conformance tests, 2 search tests and 6 Keycloak delegation tests |

All agent data is simulated. No real system is touched.

## Try it

```bash
python -m poc demo          # runs 12 scenarios and prints one full trace
python -m unittest -v       # about 20 seconds; tests that need optional parts or Keycloak are skipped
```

What the demo shows:

1. A plain runtime gets only `whoami`. The orchestrator runtime also gets the registry tools.
2. alice (analytics) asks for a KPI report analysis. `invoke_agent` returns at once with a task id; one resource read waits until the task is done.
3. bob asks the same thing. The agent is found but marked `denied`, so he knows the capability exists.
4. bob asks about the weather. No agent matches, which is reported differently from "no permission".
5. carol files an expense without an amount. The task goes to `INPUT_REQUIRED`, she answers, it completes.
6. dave is in finance but lacks the approver role. The gateway returns `approval_required` and an approval request id, and carol gets a notification. She approves it, dave's next try goes through, and the one after that needs a new approval.
7. The security forensics agent is hidden. bob cannot find it or call it; erin (SecOps) can.
8. The same user through a different runtime (the report agent's) is blocked by the delegation policy.
9. `cancel_task` cancels; a read that times out does not.
10. An agent error becomes `FAILED`, not a normal-looking text answer.
11. bob writes "下禮拜想休息兩天" ("I want two days off next week"). No word in it appears in any agent card, but semantic search finds the leave agent, which runs on the official A2A SDK. It asks which dates, gets them, and files the request. (Needs the optional packages.)
12. alice asks for the report but says her report account is locked. The report agent asks the IT helpdesk agent through the gateway, under the same transaction, and adds its answer to the report.

Other commands:

```bash
python -m poc up                                  # keep the stack running
python -m poc ask alice "幫我分析今天晨會報表的良率異常"
python -m poc ask carol "幫我申請差旅費報銷" --answer "12000 元 差旅"
python -m poc trace                               # tree of the latest request
python -m poc token alice                         # print a token for alice
```

## Use Claude Code as the orchestrating agent

Start the stack with `python -m poc up`, then in another terminal:

```bash
claude mcp add --transport http agent-gateway http://127.0.0.1:18000/mcp \
  --header "Authorization: Bearer $(python -m poc token alice)"
```

Ask Claude Code something like "幫我分析今天晨會報表的良率異常，用 agent-gateway 的工具". In our runs with Sonnet it called `search_agents`, `invoke_agent`, then read the task resource once; that read waited about 3 seconds and returned the finished result. Signed in as bob, it stopped at `denied` and explained that the agent exists but he lacks access. Tokens last 8 hours.

After transaction tokens were added we ran Claude Code (Sonnet, `claude -p`) again through both gateways with four requests: alice's report (completed), bob's report (stopped at `denied` without trying `invoke_agent`), bob's "下禮拜想休息兩天" (it found the leave agent by meaning and filed 12/3-12/4), and `whoami` (it reported the runtime and the transaction id). Both gateways gave the same tool calls and results.

## Swap in agentgateway

[agentgateway](https://github.com/agentgateway/agentgateway) is an open source MCP/A2A proxy (Rust, Apache-2.0, hosted by the Agentic AI Foundation). The PoC can use it in place of `poc/gateway.py`. The registry, agents and tests stay the same.

Download the Windows binary (v1.7.0 was tested) into `bin/` and check it:

```bash
gh release download v1.7.0 -R agentgateway/agentgateway -D bin -p "agentgateway-windows-amd64.exe" -p "agentgateway-windows-amd64.exe.sha256"
sha256sum bin/agentgateway-windows-amd64.exe; cat bin/agentgateway-windows-amd64.exe.sha256
```

Then set `POC_GATEWAY=agentgateway`:

```bash
POC_GATEWAY=agentgateway python -m poc demo
POC_GATEWAY=agentgateway python -m unittest -v
```

The launcher writes `var/agentgateway.yaml` from `config/policy.json` and starts the binary. When `policy.json` changes, the config is rewritten and agentgateway reloads it. Its log is `var/agentgateway.log`.

How the policy maps:

- Tool distribution and tool calls become `mcpAuthorization` CEL rules. agentgateway drops tools a caller may not use from `tools/list`, so one rule set covers both.
- Each agent gets an A2A route whose decision comes from the policy decision point (`poc/pdp.py`) through agentgateway's `extAuthz`. CEL could only allow or deny with a 403; the PDP can also start an approval, answer 404 for hidden agents, and explain refusals. The built-in gateway calls the same code in-process.
- Token exchange uses the built-in `backendAuth.oauthTokenExchange` against the IdP.
- Transaction tokens: the MCP route also calls the PDP through `extAuthz`. The PDP mints the request's Txn-Token and returns it as a response header, and `includeResponseHeaders` makes agentgateway add it to the request it sends to the registry. It replaces anything the client sent in that header.

All tests pass with both gateways. What is still different:

| Behavior | Built-in gateway | agentgateway |
|---|---|---|
| Policy change takes effect | On the next request | Tool rules: about 0.4 s later, after the config file reload. A2A decisions (PDP): next request |
| Gateway spans | In `var/traces.jsonl` | Sent by agentgateway to the OTLP collector (see Jaeger below); not in the JSONL file |
| Task ownership | Checked at the gateway and again in the agent | Only in the registry and the agent; the gateway cannot see task owners |
| Search access hints | Gateway endpoint | The registry evaluates `policy.json` itself (hints only; agentgateway makes the real decision) |
| Agent card with `If-None-Match` | `304 Not Modified` | Always the full card. agentgateway 1.7 rewrites the card body and answered `503` when the agent sent a 304, so the config drops conditional headers on A2A routes |

Claude Code also worked through agentgateway in our run: `search_agents`, `invoke_agent`, then one resource read.

## Swap in Bifrost

[Bifrost](https://github.com/maximhq/bifrost) is an open source AI gateway (Go, Apache-2.0) from Maxim AI. It started as a gateway for LLM APIs; it now also serves MCP tools and, since v2.3.0, A2A agents. The PoC can use it in place of `poc/gateway.py`. Bifrost has no policy language for these rules, so a small plugin (`bifrost/plugin/`) asks the policy decision point about every request, the way agentgateway's `extAuthz` does.

Bifrost uses cgo (for SQLite), so it is built in a Linux container. You need Docker. On Windows that means Docker inside WSL, with `networkingMode=mirrored` in `.wslconfig` so WSL and Windows share 127.0.0.1.

```bash
sh bifrost/build.sh          # on Windows: wsl -e sh bifrost/build.sh
POC_GATEWAY=bifrost python -m poc demo
POC_GATEWAY=bifrost python -m unittest -v
```

`build.sh` clones Bifrost `transports/v2.9.1`, applies `bifrost/register.patch`, compiles the plugin in, and builds the image `a2a-poc-bifrost:v2.9.1` on top of the official one. The patch is 4 lines: it registers the plugin as a built-in, because Bifrost loads outside plugins only as Linux `.so` files. The launcher writes `var/bifrost-config.json`, starts a container named `a2a-poc-bifrost-<port>` on the host network, and removes it on stop. Startup takes 10 to 20 seconds. The log is `var/bifrost.log`.

How the policy maps:

- MCP: the plugin sends each request to the PDP's `/authz/mcp-gateway` first. That endpoint applies the built-in gateway's tool rules and mints the Txn-Token. If the PDP allows the request, the plugin swaps the user's token for one to the registry and adds the Txn-Token; if not, the caller gets the PDP's answer. The plugin also cuts `tools/list` down to the tools the runtime may see.
- A2A: the same `/authz/a2a` check as agentgateway (approvals, 404 for hidden agents, reasons in the error). If allowed, the plugin swaps the token for one to that agent.
- Bifrost puts the server name in front of each tool (`registry-invoke_agent`). The plugin adds the prefix on the way in and takes it out of `tools/list`, so callers see the same names as with the other gateways. Newer MCP clients such as Claude Code repeat the tool name in an `Mcp-Name` header, so the plugin renames that too.
- Bifrost lists the registry's tools once at startup, with its own service account (`client_credentials`), not as a user. The registry lets that account call the catalog methods only (`tools/list`, `resources/templates/list` and similar), without a Txn-Token. The mock IdP got a `client_credentials` grant for this; Keycloak already had the service account.

All tests pass with the mock IdP and with Keycloak. Claude Code (Sonnet, `claude -p`) worked through Bifrost for alice's report, bob's refusal and `whoami`. Our first Claude Code run found the `Mcp-Name` problem above, which our own tests had missed; there is a test for it now.

What is different:

| Behavior | Built-in gateway | agentgateway | Bifrost |
|---|---|---|---|
| Agent route | `/agents/<id>/a2a` | `/agents/<id>/a2a` | `/agents/a2a/<id>/json-rpc` |
| Policy change takes effect | Next request | Tool rules about 0.4 s later | Next request (every rule is in the PDP) |
| Gateway spans | In `var/traces.jsonl` | Sent over OTLP | None. Bifrost passes `traceparent` on unchanged, so the trace stays whole (its OTel plugin was not tried) |
| Agent card | The agent's `max-age`; `304` works | Always the full card | Fetched and rewritten on every request, sent as `private, no-cache`; `304` works |
| Trailing slash on the A2A path | Served | Served | `308` redirect to the path without it |
| A2A request without `A2A-Version` | The agent refuses it (`-32009`) | Same | Accepted: Bifrost always speaks 1.0 to the agent |
| An error from the agent | Passed on | Passed on | Re-encoded by Bifrost's A2A library: a 401 from the agent reaches the caller as HTTP 200 with JSON-RPC `-32603` |
| One MCP tool call | One request to the registry | One request | A new MCP session to the registry each time (initialize, call, close) |
| Startup | Instant | About 1 s | 10 to 20 s |

Before using it for real:

- TCK through Bifrost: 53 MUST requirements pass and 3 fail; the agent alone and the other two gateways pass 55. Bifrost answers streaming and extended-card requests itself instead of passing on the agent's "not supported": a streaming request gets an SSE stream, and the extended card gets `-32007` instead of `-32004`. The card without `max-age` also fails a SHOULD. These tests are listed in `bifrost/tck-known-failures.txt`; CI fails this job only when the failed tests differ from that list.
- At startup Bifrost downloads an MCP server catalog from getbifrost.ai and model pricing data (about 17,000 records). We found no switch to turn this off, only a setting for the catalog URL.
- Bifrost blocks connections to private addresses. The PoC allows 127.0.0.1 with `a2a_private_allowlist` and `mcp_oauth_private_allowlist`.
- A2A needs Bifrost's SQLite config store. An MCP server's URL cannot be changed after it is created, even with `source_of_truth: config.json`; the PoC starts a new container each time.
- Bifrost's own access control (virtual keys, with tool and agent grants per key) works per key, not per user or group. Its docs list per-user access, SSO and RBAC under Bifrost Enterprise. The PoC does not use any of it: the plugin and the PDP decide.

## Approvals

An agent can require approval for some users. In `config/policy.json`, `approval_groups` says who may ask and `approvers` says who may decide. Here dave (finance, no approver role) can use the expense agent only after carol (`expense.approve`) approves:

```bash
python -m poc ask dave "幫我申請 3000 元交通費報銷"   # refused with an id like APR-1A2B3C
python -m poc approvals --as carol                    # what carol can decide
python -m poc approve APR-1A2B3C --as carol           # or --reject
python -m poc ask dave "幫我申請 3000 元交通費報銷"   # allowed once
```

Requesters cannot approve their own request, people without the approver rule cannot approve, and asking again while a request is pending returns the same id. Search results show the agent as `approval_required`, and as `allowed` while an approval is waiting to be used.

An approval covers one exact request, not the agent in general (the idea comes from agentes.chat's tool gateway):

- The approval stores a SHA-256 of the target agent, the task being continued (if any) and the content of the message, plus the text the approver sees (`summary` in `python -m poc approvals`, and in the notification). Ids that change on every send are left out, so resending the same request matches.
- Only that exact message may use it, once, within an hour. If dave is approved for "800 元 計程車" and then asks for "80000 元 計程車", that is a new request needing a new approval. The refusal names the request his approval covers, so an AI assistant that reworded it can send it again as approved.
- Answers to an agent's question need their own approval too. If the expense agent asks dave for the amount, the amount is part of what carol has to see, so dave's answer opens an approval request that names the task and the amount.
- Access is checked again when the approved message is sent, so an approval never overrides a later change: if dave loses the group that may ask for approval, or the agent is hidden from him while he waits, he is refused (or told the agent does not exist) and the approval is not used up.
- Requests nobody decides expire after 24 hours.

Notifications: when a request is opened, everyone who may decide it gets one, and the requester gets one when it is decided. They land in an inbox (`python -m poc inbox --as carol`, or `GET /notifications` on the PDP). Set `POC_APPROVAL_WEBHOOK` to a Slack or Mattermost incoming webhook URL and each one is also posted there as JSON with a `text` field. A failed post is retried up to 5 times with growing waits, so a chat outage delays a notification instead of losing it. Approvers are looked up in `config/users.json`; a real setup would ask the company directory.

## Use a real Keycloak

`keycloak/docker-compose.yml` runs Keycloak 26.8.2 on `127.0.0.1:18080` and imports realm `poc` from `keycloak/realm-poc.json`. That file is generated from `config/users.json` and `config/policy.json` (`python -m poc.keycloak_realm`), so users, groups, roles and clients match the mock IdP. Every demo user's password is `dev-password`.

```bash
docker compose -f keycloak/docker-compose.yml up -d     # with Docker in WSL: run it inside WSL
POC_IDP=keycloak python -m poc demo
POC_IDP=keycloak POC_GATEWAY=agentgateway python -m unittest -v
```

What we learned wiring it up:

- Keycloak's standard token exchange (GA) does not add an `act` claim, and the exchanged token's `azp` becomes the service that asked for it. After the first hop nothing in the token says which runtime started the request, which the delegation policy needs. Keycloak's delegation support (`token-exchange-delegation`) is still a preview feature.
- So Keycloak only issues the per-hop access tokens, and the starting runtime travels in a transaction token instead (next section). An earlier version kept it in a custom `origin_client` claim through per-runtime client scopes; agentgateway could not ask for those scopes (`scope` is not allowed in its `additionalParams`), which is part of why that approach was dropped.
- Keycloak refuses to give the registry a token for an agent (`Requested audience not available`), because only the gateway has those audiences. That is the same rule the mock IdP enforces.

All tests pass in all six combinations: mock IdP or Keycloak, with the built-in gateway, agentgateway or Bifrost. Claude Code also worked against Keycloak + agentgateway; with `whoami` it reported the identity the gateway saw.

### Keycloak delegation (`act` claims)

The compose file also turns on Keycloak's `token-exchange-delegation` preview (with `parameterized-scopes` and fine-grained admin permissions v2). `tests/test_keycloak_delegation.py` shows what it does:

```bash
POC_IDP=keycloak python -m unittest tests.test_keycloak_delegation -v
```

- A user signs in through the browser flow, asks for `delegation:client:agent-gateway` and accepts a consent screen. Their token then carries `may_act`. The test signs in the same way a person would: it fills in the login form and the consent screen.
- agent-gateway exchanges that token, sending its own service-account token as `actor_token`, and gets a token with `act: {client_id: agent-gateway}` for any audience it is allowed (the registry or an agent).
- Another client cannot use that consent. Without a delegate permission for the actor, the `may_act` claim is quietly left out and the login still succeeds.
- A token that carries `act` or `may_act` cannot be exchanged again, by standard exchange or by delegation. So `act` names one actor and cannot grow into a chain like gateway > registry > gateway > agent. Only the holder of the user's original token can mint delegated tokens.
- Standard exchange refuses a user token with `may_act`, so delegation and the PoC's per-hop standard exchange cannot be used on the same token.

So delegation fits a single hop: one agent acting directly for the user. For the multi-hop chain the PoC uses transaction tokens.

## Transaction tokens: who started this, at every hop

A request goes runtime > gateway > registry > gateway > agent. Each hop gets its own access token from the IdP, bound to that hop's audience. Those tokens say who the user is, but after the first exchange they no longer say which runtime started the request, and the delegation policy needs that. `poc/txn.py` follows the IETF draft for OAuth Transaction Tokens (draft-ietf-oauth-transaction-tokens):

- The gateway is the edge. For each MCP request from a runtime it asks the Txn-Token service for a short-lived (5 minutes) signed token with the user (`sub`), the runtime (`tctx.origin_client`), the purpose (`scope`, the MCP tool that started it) and a transaction id (`txn`).
- That token travels unchanged in a `Txn-Token` header: gateway > registry > gateway > agent. The registry and the agents refuse requests without it, and check that it belongs to the same user as the access token.
- Only the gateway may ask for one, and only with a token from outside (the service refuses a token that was minted for the registry). A runtime that sends its own `Txn-Token` header is ignored; the gateway mints a new one.
- The purpose limits what the registry may do with it. During a `search_agents` request it cannot create a task; `invoke_agent` may start one, `provide_input` may only continue one, reading a task resource may only call `GetTask`.
- Every span records the transaction id, so one id ties the audit trail together even across separate traces.

Tests cover each of these, in all six IdP/gateway combinations. The Txn-Token service here is our own small implementation of a draft standard; neither Keycloak nor agentgateway ships one yet.

## Agents asking agents

An agent can ask another agent for help on behalf of the same user (`ctx.consult(agent_id, text)` in `poc/agents/base.py`). In the demo the report agent asks the IT helpdesk when the user says their report account is locked. The call always goes through the gateway:

1. The agent swaps the token it received (audience `agent:<itself>`) for one to the gateway, as client `agent:<itself>`. Each agent has that client in the mock IdP and in the Keycloak realm, and may only swap tokens addressed to itself.
2. It calls the gateway's A2A route for the other agent with that token and the Txn-Token it received.
3. The gateway asks the Txn-Token service for a replacement token (draft section 7.4): same transaction, user and runtime, with the calling agent added to `tctx.agents`. Only the gateway may ask for replacements.
4. The policy treats the calling agent as the caller, so its own `delegation` rule applies (the report agent may ask the helpdesk; the helpdesk may ask nobody). It refuses a cycle (an agent already in the chain, counting the runtime's agent) and a chain deeper than `delegation_limits.max_agent_depth` in `config/policy.json` (2 by default: one agent asks a second, which may ask one more). The user's own rights still apply to every agent in the chain.

Every span records the chain (`agent_chain`) and the transaction id. Tests cover the full path, an agent without its own delegation rule, a cycle, the depth limit, a call without a Txn-Token, and an agent trying to get a replacement token itself. Limit: the gateway trusts the chain in the token it receives, so an agent that keeps a token from an earlier task with a shorter chain could reuse it while that token is valid (5 minutes at most).

## See whole traces in Jaeger

Every component writes spans to `var/traces.jsonl` (`python -m poc trace` prints them). To see one request across all services, including agentgateway's own spans, start Jaeger and point the PoC at it:

```bash
docker compose -f observability/docker-compose.yml up -d        # Jaeger UI at http://127.0.0.1:16686
POC_OTLP_ENDPOINT=http://127.0.0.1:4318 POC_GATEWAY=agentgateway python -m poc up
POC_OTLP_ENDPOINT=http://127.0.0.1:4318 python -m poc ask alice "幫我分析今天晨會報表的良率異常"
```

In our run one request became a single trace of 57 spans from six services (frontend, runtime, agentgateway, registry, PDP, agent) with one root and no broken links. Two things were needed for that:

- agentgateway reads the trace context from the HTTP `traceparent` header, not from MCP's `params._meta`, so the runtime sends both. With only `_meta`, every tool call started a new trace once agentgateway tracing was on.
- agentgateway sends spans in batches about every 5 seconds. A process that stops it right away loses the last batch, so the launcher waits before stopping it when an OTLP endpoint is set.

`config.tracing` is deprecated in agentgateway 1.7; the generated config uses `frontendPolicies.tracing`.

## Semantic search (optional)

With `fastembed` installed, `search_agents` combines keyword search (BM25) with embeddings from a small multilingual model (`paraphrase-multilingual-MiniLM-L12-v2`, about 220 MB, downloaded to `.cache/fastembed` on first use). Each skill and each example sentence of an agent card is embedded; the two result lists are merged by rank. `search_mode` in the result says which mode answered. `POC_SEARCH=keyword` turns it off, `hybrid` makes it required.

What it adds, measured on the demo catalog:

- "從家裡沒辦法連上公司內網" (can't reach the company network from home) shares no keyword with the VPN skill; it now finds the IT helpdesk (similarity 0.64).
- "上週出差的計程車錢要怎麼拿回來" (getting taxi money back from a trip) finds the expense agent (0.44).
- Unrelated requests (weather, lunch, stock price) stay below 0.40, under the 0.42 cut-off, so "no matching agent" still works.

Near misses do get through: "幫我訂明天下午的會議室" (book a meeting room) scores 0.52 against the leave agent, and "幫我訂高鐵票" (book a train ticket) 0.52 against expenses. The caller still sees the agent's description and decides, and the gateway still decides access. A real catalog needs its own set of test questions to set the cut-off.

## An agent on the official A2A SDK (optional)

`poc/agents/sdk_agent.py` is a leave-request agent written with the official A2A Python SDK (`a2a-sdk` 1.3.1): the SDK's agent executor, task store and JSON-RPC routes, served by uvicorn. In front of it sits a small ASGI middleware that checks the same two tokens as the other agents (the access token for `agent:hr-leave` and the Txn-Token) and passes the user to the SDK, whose task store keeps each user's tasks apart.

Nothing else had to change: the registry finds it, every gateway governs it, the trace runs through it, and Claude Code can use it. One SDK rule to know: an executor must send the Task itself before any status update, or the SDK fails the request.

## A2A compatibility (TCK)

The A2A project publishes a compatibility test kit, the [A2A TCK](https://github.com/a2aproject/a2a-tck). `poc/tck_sut.py` runs the PoC's A2A server with the behaviors the TCK asks for, and CI runs the TCK against it (JSON-RPC):

```bash
python -m poc.tck_sut --port 18199
# in a clone of a2a-tck (needs Python 3.15; uv can install it):
python run_tck.py --sut-host http://127.0.0.1:18199 --transport jsonrpc
```

The first run had 53 failures. Most came from one bug (`POST /a2a/` with a trailing slash was a 404); the rest were real gaps, now fixed:

- Parameters sent with proto field names (`history_length` instead of `historyLength`) were ignored. Proto3 JSON allows both. The gateway and the PDP now read them the same way as the agents, so `task_id` and `taskId` cannot be judged differently along the chain.
- Streaming, push notification and extended-card methods answered "method not found" (-32601) instead of "unsupported operation" (-32004) or "push notifications not supported" (-32003).
- A message part with a media type the agent does not accept was taken instead of refused with -32005.
- The agent card had no `Cache-Control` or `ETag` header.

Now: 0 failures, 55 MUST requirements passed. What is not tested: gRPC and HTTP+JSON (this server offers JSON-RPC only), streaming, and the authentication requirements (this TCK version has no automated tests for them).

The TCK also runs through each gateway (`python -m poc.tck_sut --via-gateway`, with `POC_GATEWAY` picking the gateway). That starts a full stack with the test agent behind it and real token checks. The TCK cannot send credentials, so a small test proxy adds alice's token to each request. The built-in gateway and agentgateway give the same result as the agent alone: 0 failures. Running it this way found two gaps in the built-in gateway (no route for `/a2a/` and no caching headers on the card it serves) and the agentgateway 304 problem above. Through Bifrost 3 MUST requirements fail (see Swap in Bifrost). CI runs all four: direct, built-in, agentgateway, Bifrost.

## Optional: real LLM answers

Agents use canned text by default so tests stay stable. With `POC_LLM=claude`, agents write their answers and the demo runtime picks agents through the local `claude` CLI (your Claude subscription, no API key). `POC_LLM_MODEL` picks the model, default `sonnet`.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `POC_SPEED` | `1.0` | Multiplier for simulated agent work time |
| `POC_RESOURCE_WAIT` | `20` | Max seconds one task resource read waits; keep it below your MCP client's timeout |
| `POC_OTLP_ENDPOINT` | empty | OTLP/HTTP collector for traces, e.g. `http://127.0.0.1:4318` (Jaeger) |
| `POC_SEARCH` | `auto` | `keyword`, or `hybrid` to require semantic search; `auto` uses it when `fastembed` is installed |
| `POC_APPROVAL_WEBHOOK` | empty | Where approval notifications are posted (Slack or Mattermost incoming webhook) |
| `POC_IDP` | `mock` | `keycloak` to use Keycloak on port 18080 instead of the mock IdP |
| `POC_GATEWAY` | `builtin` | `agentgateway` to use the agentgateway binary, `bifrost` to use Bifrost, instead of `poc/gateway.py` |
| `POC_AGENTGATEWAY_BIN` | `bin/agentgateway-windows-amd64.exe` | Path to the agentgateway binary |
| `POC_BIFROST_IMAGE` | `a2a-poc-bifrost:v2.9.1` | Docker image built by `bifrost/build.sh` |
| `POC_BIFROST_LOG_LEVEL` | `info` | `debug` shows why Bifrost could not list an MCP server's tools |

Ports are set in `poc/settings.py` and `config/agents.json` (gateway 18000, registry 18200, PDP 18400, Txn-Token service 18500, mock IdP 18300, Keycloak 18080, agents 18101-18105). agentgateway also opens its admin ports 15000, 15020 and 15021.

## What this PoC does not do

- The mock IdP is a stand-in. It signs RS256 tokens and publishes a JWKS like Keycloak, but logins do not check passwords and the signing key is generated into `var/`. The Keycloak setup is dev mode with fixed passwords and secrets.
- Semantic search uses a small model tuned by hand on five agents. It has not been tested on a large catalog.
- The gateway keeps task ownership in memory. After a restart, old task resources are refused until the task is recreated. The registry's correlation table survives restarts.
- No streaming, push notifications or MCP Tasks. Approvals are decided through a small HTTP API and CLI, with notifications to an inbox and a webhook; there is no approval web page.
- Transaction tokens follow an IETF draft that may still change. Replacement tokens are used only to record agents delegating; a hop cannot ask for a narrower one.
- MCP transport answers with plain JSON; there is no SSE stream.
- It runs as one process with threads (plus the agentgateway process or the Bifrost container when enabled). Each component already talks to the others over HTTP, so they can be split into separate services. If the Python process is killed instead of stopped with Ctrl+C, the agentgateway process or the Bifrost container may keep running (`docker rm -f a2a-poc-bifrost-18000`).
