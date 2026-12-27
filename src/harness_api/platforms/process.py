"""The isolation launcher owns the OS sandbox. No unsandboxed provider fallback."""

import asyncio
import contextlib
import os
import signal

from ..common import Fault, encode, parse, require

# The WSL controller's memory_mib argument sets RLIMIT_AS (virtual mappings).
# V8 reserves a large inaccessible region even for a single small calculation.
SEARCH_ADDRESS_MIB = 16 * 1024


class Process:
    process = None
    job = None

    async def launch(self, cfg, workspace, provider, mode, argv, *, mcp_tools=None, search_mode="disabled"):
        profile = cfg.execution_profile
        isolation = cfg.isolation
        policy = dict(
            version=1,
            profile=profile,
            provider=provider,
            mode=mode,
            access="read_only" if mode in ("plan", "image") else "workspace",
            workspace=str(workspace),
            session_home=str(workspace.parent / "sessions" / provider),
            credential_ref=cfg.harnesses[provider].credential_ref,
            memory_mib=isolation.memory_mib,
            cpu_cores=isolation.cpu_cores,
            processes=isolation.processes,
            tool_timeout=cfg.limits.tool,
            tool_network="deny",
            host_mounts=[],
            max_workspace=cfg.limits.max_workspace,
        )
        search = provider == "codex" and search_mode != "disabled"
        if provider == "codex":
            policy["web_search"] = search_mode
            if search:
                require(profile == "wsl2", 503, "search_mode_unsupported")
                require(cfg.web_search.code_mode_host_sha256, 503, "search_host_unverified")
                policy["code_mode_host_sha256"] = cfg.web_search.code_mode_host_sha256
                policy["memory_mib"] = max(isolation.memory_mib, SEARCH_ADDRESS_MIB)
        if mcp_tools is not None:
            policy["mcp_tools"] = mcp_tools
        env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
        if os.name == "posix":
            env.update(PATH="/usr/bin:/bin", LANG="C.UTF-8")
        args = [isolation.launcher[profile], "--policy", encode(policy), "--", *argv]
        if profile == "wsl2":
            from .linux import Group

            self.job = Group(isolation)
            if search:
                args = self.job.confine_search(isolation.memory_mib, args)
            args = self.job.wrap(args)
        self.process = await asyncio.create_subprocess_exec(
            *args,
            cwd=cfg.runtime_root,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=cfg.limits.max_image * 2,
            close_fds=True,
            start_new_session=os.name == "posix",
        )
        if os.name == "nt":
            from .windows import Job

            self.job = Job(isolation.memory_mib, isolation.processes)
            self.job.attach(self.process.pid)
            # The approved launcher must wait for this handshake before spawning children.
            await self.send({"start_isolation": True})
        receipt = await self.receive()
        if provider == "codex":
            require(
                receipt.get("web_search") == search_mode
                and receipt.get("code_mode_host_sha256") == policy.get("code_mode_host_sha256"),
                503,
                "search_attestation_failed",
                "The isolated controller did not confirm search policy.",
            )
        require(
            receipt.get("sandbox_ready") is True
            and receipt.get("profile") == profile
            and receipt.get("access") == policy["access"],
            503,
            "isolation_failed",
            "Isolation launcher did not confirm the requested restrictions.",
        )

    async def send(self, packet):
        self.process.stdin.write(encode(packet).encode() + b"\n")
        await self.process.stdin.drain()

    async def receive(self):
        line = await self.process.stdout.readline()
        if not line:
            raise Fault(502, "worker_exited", "Provider exited before completing the exchange.")
        try:
            value = parse(line)
            require(isinstance(value, dict))
            return value
        except Fault:
            raise Fault(502, "protocol_error", "Invalid provider protocol.") from None

    async def shutdown(self, grace):
        proc = self.process
        if proc is None:
            if self.job:
                self.job.close()
                self.job = None
            return
        if proc.stdin:
            proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), grace)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                if os.name == "posix":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            await asyncio.wait_for(proc.wait(), 10)
        finally:
            if self.job:
                self.job.close()
                self.job = None
