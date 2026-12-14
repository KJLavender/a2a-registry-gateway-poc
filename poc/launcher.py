"""Start the whole stack (IdP, agents, registry, gateway) in one process.

With POC_GATEWAY=agentgateway the gateway is the agentgateway binary instead of poc/gateway.py;
with POC_GATEWAY=bifrost it is Bifrost with the PoC's plugin, in Docker (poc/bifrost_config.py).
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http.server import ThreadingHTTPServer

from poc import agw_config, bifrost_config
from poc.agents.base import A2AAgent
from poc.agents.consult import make_consult
from poc.agents.demo import build_agents
from poc.common import trace
from poc.common.identity import TokenExchanger, make_verifier
from poc.common.web import http, serve
from poc.gateway import AgentGateway
from poc.idp import IdentityProvider, make_app
from poc.approvals import ApprovalStore
from poc.notify import Notifier
from poc.pdp import PolicyDecisionPoint
from poc.policy import PolicyStore
from poc.registry import AgentRegistry
from poc.settings import Settings
from poc.txn import TxnTokenService, TxnVerifier

log = logging.getLogger("poc.launcher")


@dataclass
class Stack:
    settings: Settings
    servers: list[ThreadingHTTPServer]
    agents: list[A2AAgent]
    registry: AgentRegistry
    gateway: AgentGateway | None
    agentgateway: subprocess.Popen | None = None
    bifrost: subprocess.Popen | None = None
    _stop: threading.Event = field(default_factory=threading.Event)

    def close(self) -> None:
        self._stop.set()
        if self.agentgateway is not None and self.settings.otlp_endpoint:
            time.sleep(6)  # agentgateway batches spans (~5 s); a hard stop on Windows would drop them
        _stop_process(self.agentgateway)
        if self.bifrost is not None:
            bifrost_config.stop(self.settings, self.bifrost)
        _close_servers(self.servers)


def _stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def _close_servers(servers: list[ThreadingHTTPServer]) -> None:
    for server in servers:
        server.shutdown()
        server.server_close()


def _wait_healthy(url: str, proc: subprocess.Popen, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"agentgateway exited with code {proc.returncode}; see var/agentgateway.log")
        try:
            if http("GET", url, timeout=1)[0] == 200:
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise RuntimeError("agentgateway did not become healthy; see var/agentgateway.log")


def _require_keycloak(settings: Settings) -> None:
    try:
        status = http("GET", f"{settings.issuer}/.well-known/openid-configuration", timeout=3)[0]
    except OSError:
        status = 0
    if status != 200:
        raise RuntimeError(f"Keycloak realm not reachable at {settings.issuer}. Start it with: "
                           "docker compose -f keycloak/docker-compose.yml up -d")


def _start_agentgateway(settings: Settings) -> subprocess.Popen:
    if not settings.agentgateway_bin.exists():
        raise FileNotFoundError(f"agentgateway binary not found at {settings.agentgateway_bin}")
    config = agw_config.write(settings)
    with open(settings.var_dir / "agentgateway.log", "ab") as log:  # the child keeps its own handle
        proc = subprocess.Popen([str(settings.agentgateway_bin), "-f", config], stdout=log, stderr=subprocess.STDOUT)
    try:
        _wait_healthy(f"{settings.gateway_url}/healthz", proc)
    except Exception:
        _stop_process(proc)
        raise
    return proc


def _regenerate_on_policy_change(stack: Stack) -> None:
    """Keep agentgateway's CEL rules in sync with policy.json (agentgateway reloads its config file)."""
    path = stack.settings.config_dir / "policy.json"
    last: int | None = None
    while not stack._stop.wait(0.2):
        try:
            mtime = path.stat().st_mtime_ns
            if last is not None and mtime != last:
                agw_config.write(stack.settings)  # raises on invalid JSON: keep the last good config
            last = mtime
        except (OSError, ValueError, KeyError) as e:
            log.warning("policy.json not applied to agentgateway yet: %s", e)


def _start_sdk_agent(settings: Settings, verify, verify_txn, servers: list) -> None:
    """hr-leave runs on the official A2A SDK (optional dependency, see poc/agents/sdk_agent.py)."""
    if "hr-leave" not in settings.agent_ports:
        return
    try:
        from poc.agents import sdk_agent
    except ImportError as e:
        log.info("hr-leave not started (needs a2a-sdk[http-server] and uvicorn): %s", e)
        return
    app = sdk_agent.build_app(settings.agent_url("hr-leave"), verify, verify_txn, settings.speed)
    servers.append(sdk_agent.SdkAgentServer(app, settings.host, settings.agent_ports["hr-leave"]))


def start_stack(settings: Settings) -> Stack:
    servers: list[ThreadingHTTPServer] = []
    try:
        return _start(settings, servers)
    except Exception:
        _close_servers(servers)  # a gateway process that failed to start is stopped where it was started
        raise


def _start(settings: Settings, servers: list[ThreadingHTTPServer]) -> Stack:
    settings.var_dir.mkdir(parents=True, exist_ok=True)
    trace.configure(settings.trace_file, settings.otlp_endpoint)
    if settings.idp_impl == "keycloak":
        _require_keycloak(settings)
    else:
        servers.append(serve(make_app(IdentityProvider(settings)), settings.host, settings.idp_port))
    verify = make_verifier(settings)
    servers.append(serve(TxnTokenService(settings, verify), settings.host, settings.txn_port))

    verify_txn = TxnVerifier(settings).verify
    agents = build_agents(verify, settings.speed, verify_txn, make_consult(settings))
    for agent in agents:
        agent.base_url = settings.agent_url(agent.agent_id)
        servers.append(serve(agent, settings.host, settings.agent_ports[agent.agent_id]))
    _start_sdk_agent(settings, verify, verify_txn, servers)

    registry = AgentRegistry(settings, verify, TokenExchanger(settings, "agent-registry"))
    servers.append(serve(registry, settings.host, settings.registry_port))
    registry.catalog.sync()

    policy = PolicyStore(settings.config_dir / "policy.json")
    approvals = ApprovalStore(settings.var_dir / "approvals.db")
    notifier = Notifier(settings, policy, settings.var_dir / "approvals.db")
    servers.append(serve(PolicyDecisionPoint(settings, policy, approvals, verify, notifier), settings.host,
                         settings.pdp_port))

    if settings.gateway_impl == "agentgateway":
        stack = Stack(settings, servers, agents, registry, None, _start_agentgateway(settings))
        threading.Thread(target=_regenerate_on_policy_change, args=(stack,), daemon=True).start()
    elif settings.gateway_impl == "bifrost":
        # Every rule lives in the PDP, so a policy change needs no config reload
        stack = Stack(settings, servers, agents, registry, None, bifrost=bifrost_config.start(settings))
    else:
        gateway = AgentGateway(settings, policy, verify, TokenExchanger(settings, "agent-gateway"), approvals,
                               notifier)
        servers.append(serve(gateway, settings.host, settings.gateway_port))
        stack = Stack(settings, servers, agents, registry, gateway)
    # Started last: if anything above fails, no worker is left polling approvals.db
    threading.Thread(target=notifier.run, args=(stack._stop,), name="approval-notifications", daemon=True).start()
    return stack
