"""Run Bifrost (github.com/maximhq/bifrost) as the gateway, with the PoC's plugin compiled in (bifrost/).

Bifrost has no policy language for this PoC's rules, so its plugin asks the policy decision point
(poc/pdp.py) about every MCP and A2A request, as agentgateway does with extAuthz:
  tools/list, tools/call, resources  -> PDP /authz/mcp-gateway (same rules as the built-in gateway)
  A2A invocation                     -> PDP /authz/a2a (approvals, 404 for hidden agents)
  token exchange                     -> the plugin, against the IdP (RFC 8693)
  transaction tokens                 -> minted by the PDP, added to the upstream request by the plugin
Bifrost lists the registry's tools once with the gateway's own service account (client_credentials);
the registry allows that account the catalog methods only.

Bifrost runs in Docker (image built by bifrost/build.sh; on Windows, Docker inside WSL with mirrored
networking so 127.0.0.1 is shared). The config lives inside the container, which is removed on stop.
"""
from __future__ import annotations

import io
import json
import os
import platform
import subprocess
import tarfile
import time
from typing import Any

from poc.common.web import http
from poc.settings import Settings

MCP_CLIENT = "registry"  # Bifrost prefixes the registry's tools with this name; the plugin hides it


def build(settings: Settings) -> dict[str, Any]:
    timeout = f"{int(settings.resource_wait_seconds) + 30}s"  # a task resource read may wait that long
    secret = settings.client_secret("agent-gateway")
    return {
        "$schema": "https://www.getbifrost.ai/schema",
        "source_of_truth": "config.json",
        "config_store": {"enabled": True, "type": "sqlite", "config": {"path": "/app/data/config.db"}},
        "client": {
            "enforce_auth_on_inference": False,  # the plugin and the PDP decide every MCP and A2A request
            "mcp_server_auth_mode": "headers",
            "enable_logging": False,             # request logs would store bodies; traces cover the PoC
            "a2a_external_client_url": settings.gateway_url,
            # Bifrost blocks private addresses (SSRF guard); the PoC runs everything on loopback
            "a2a_private_allowlist": [settings.host],
            "mcp_oauth_private_allowlist": [settings.host],  # token endpoint for client_credentials
        },
        "mcp": {
            "tool_manager_config": {"tool_execution_timeout": timeout},
            "client_configs": [{
                "name": MCP_CLIENT,
                "connection_type": "http",
                "connection_string": f"{settings.registry_url}/mcp",
                # Bifrost's own token, used only to list the registry's tools
                "auth_type": "client_credentials",
                "client_credentials": {"token_url": settings.token_endpoint, "client_id": "agent-gateway",
                                       "client_secret": secret, "auth_method": "client_secret_post",
                                       "audience": "agent-registry", "resource": ""},
                # Per request, the plugin sets these; they replace the service token on the way out
                "allowed_extra_headers": ["authorization", "txn-token", "traceparent"],
                "tools_to_execute": ["*"], "resources_to_expose": ["*"], "prompts_to_expose": ["*"],
                "allow_by_default": True,
                "tool_execution_timeout": timeout,
            }],
        },
        "agents": [{"name": agent_id, "enabled": True, "allow_by_default": True,
                    "agent_card_url": f"{settings.agent_url(agent_id)}/.well-known/agent-card.json"}
                   for agent_id in sorted(settings.agent_ports)],
        "plugins": [{"name": "pocauthz", "enabled": True, "config": {
            "pdp_url": settings.pdp_url, "token_url": settings.token_endpoint,
            "client_id": "agent-gateway", "client_secret": secret,
            "mcp_client": MCP_CLIENT, "registry_audience": "agent-registry",
        }}],
    }


def _docker(*args: str) -> list[str]:
    # On Windows, Docker runs inside WSL; mirrored networking shares 127.0.0.1 with Windows
    return ["wsl", "-e", "docker", *args] if platform.system() == "Windows" else ["docker", *args]


def container_name(settings: Settings) -> str:
    return f"a2a-poc-bifrost-{settings.gateway_port}"


def _config_tar(settings: Settings) -> bytes:
    data = json.dumps(build(settings), indent=2, ensure_ascii=False).encode("utf-8")
    (settings.var_dir / "bifrost-config.json").write_bytes(data)  # for reading; secrets are dev-only
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("config.json")
        info.size, info.uid, info.gid, info.mode, info.mtime = len(data), 1000, 0, 0o644, int(time.time())
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def start(settings: Settings, timeout: float = 90) -> subprocess.Popen:
    name = container_name(settings)
    subprocess.run(_docker("rm", "-f", name), capture_output=True)
    created = subprocess.run(_docker(
        "create", "--name", name, "--network", "host",
        "-e", f"APP_PORT={settings.gateway_port}", "-e", f"APP_HOST={settings.host}",
        "-e", "LOG_STYLE=pretty", "-e", "NO_COLOR=1",
        "-e", f"LOG_LEVEL={os.environ.get('POC_BIFROST_LOG_LEVEL', 'info')}",  # debug shows failed MCP discovery
        settings.bifrost_image), capture_output=True, text=True)
    if created.returncode != 0:
        raise RuntimeError(f"cannot create the Bifrost container ({created.stderr.strip()}); "
                           "build the image with bifrost/build.sh")
    copied = subprocess.run(_docker("cp", "-", f"{name}:/app/data"), input=_config_tar(settings), capture_output=True)
    if copied.returncode != 0:
        stop(settings, None)
        raise RuntimeError(f"cannot copy the Bifrost config: {copied.stderr.decode(errors='replace')}")
    log_path = settings.var_dir / "bifrost.log"
    with open(log_path, "ab") as log:  # the child keeps its own handle
        proc = subprocess.Popen(_docker("start", "-a", name), stdout=log, stderr=subprocess.STDOUT)
    try:
        _wait_ready(settings, proc, timeout)
    except Exception:
        stop(settings, proc)
        raise
    return proc


def _wait_ready(settings: Settings, proc: subprocess.Popen, timeout: float) -> None:
    """Up, and the registry's tools listed (Bifrost does that in the background after it starts)."""
    deadline = time.time() + timeout
    log_path = settings.var_dir / "bifrost.log"
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Bifrost exited with code {proc.returncode}; see {log_path}")
        try:
            up = http("GET", f"{settings.gateway_url}/health", timeout=1)[0] == 200
        except OSError:
            up = False
        text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
        if up and f"verification succeeded for '{MCP_CLIENT}'" in text:  # "...: discovered 5 tools"
            return
        time.sleep(0.5)
    raise RuntimeError(f"Bifrost did not become ready; see {log_path} "
                       "(POC_BIFROST_LOG_LEVEL=debug shows why it could not list the registry's tools)")


def stop(settings: Settings, proc: subprocess.Popen | None) -> None:
    subprocess.run(_docker("rm", "-f", container_name(settings)), capture_output=True)
    if proc is not None and proc.poll() is None:
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
