"""ClaudeIn's engine: settings, certificate, pairings, queue, runner, usage and the two servers, together.

The tray (Part B) drives this; for now `python -m claudein.engine` runs it on its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import socket
import time
from pathlib import Path
from typing import Callable

from aiohttp import web

from . import config, runs, tls
from .claudecode import ClaudeCode
from .pairing import Device, LocalToken, Pairings, WrongCodeGuard
from .runner import OpenFn, QueryFn, Runner
from .runs import Run
from .scheduler import Scheduler
from .server import Server
from .updates import Updater
from .usage import Usage, log_run, setup_logs

REMOTE_CERT = "tailscale-cert.pem"  # phase 10d: Tailscale's trusted certificate for this PC's Tailscale name
REMOTE_KEY = "tailscale-key.pem"
REMOTE_RENEW_S = 24 * 3600  # Tailscale is asked again once a day; it renews the certificate when it nears its end
CLAUDE_RECHECK_S = 15 * 60  # how often Claude Code and the account are looked at again (free, no question)
SWEEP_EVERY_S = 60  # how often finished detached runs older than an hour are dropped


class Service:
    def __init__(self, folder: Path | None = None, query_fn: QueryFn | None = None,
                 on_change: Callable[[], None] | None = None, claude: ClaudeCode | None = None,
                 updater: Updater | None = None, open_fn: OpenFn | None = None):
        self.folder = folder or config.home()
        self.settings = config.Settings.load(self.folder)
        self.log = setup_logs(self.folder)
        tls.ensure_certificate(self.folder)
        self.on_change = on_change or (lambda: None)
        self.pairings = Pairings(self.folder, on_change=self.changed)
        self.pairings.prune()
        self.token = LocalToken(self.folder, self.settings.local_port)
        self.usage = Usage(self.folder / "usage.db")
        self.guard = WrongCodeGuard()
        self.claude = claude or ClaudeCode(self.folder)
        self.claude.attach(self.settings, self.changed)
        self.runner = Runner(query_fn, claude=self.claude, open_fn=open_fn, settings=self.settings)
        self._claude_watch: asyncio.Task | None = None
        self.updates = updater or Updater(self.folder, self.settings, self.changed)
        self._update_watch: asyncio.Task | None = None
        self._sweeper: asyncio.Task | None = None
        self.runs: dict[str, Run] = {}  # runs being streamed, and detached runs until an hour after they end
        self.scheduler = Scheduler(self.settings, self.runner.execute, on_finished=self.run_finished,
                                   on_change=self.changed, over_cap=self.over_cap)
        self.server = Server(self)
        self._runners: list[web.AppRunner] = []
        self.phone_port: int | None = None
        self.local_port: int | None = None
        self.start_problems: list[str] = []  # e.g. a port in use, found when starting
        # Phase 10d: the door for API keys on the owner's other devices
        from . import tailscale

        self.tailscale_status = tailscale.status  # tests replace these two
        self.fetch_cert = tailscale.fetch_cert
        self.remote_port: int | None = None
        self.remote_address = ""  # https://<tailscale name>:<port>, while the door is open
        self.remote_problem: str | None = None  # why the door isn't open, while the switch is on
        self._remote_runner: web.AppRunner | None = None
        self._remote_ctx = None
        self._remote_renew: asyncio.Task | None = None

    async def start_safely(self) -> None:
        """start(), but a port in use becomes a problem the tray shows instead of a crash."""
        try:
            await self.start()
        except OSError as e:
            self.log.error("Could not start listening: %s", e.strerror or type(e).__name__)
            self.start_problems.append(f"A port ClaudeIn needs ({self.settings.phone_port} or "
                                       f"{self.settings.local_port}) is used by another program.")
            self.changed()

    @property
    def claude_version(self) -> str | None:
        return self.claude.version

    def changed(self) -> None:
        try:
            self.on_change()
        except Exception:  # a window's problem must never stop a run
            logging.getLogger("claudein").exception("on_change failed")

    def over_cap(self, run: Run) -> bool:
        """Phase 2: has the run's app used up today's cap? 'Check Claude Code' is never capped."""
        if run.app_id == "claudein":
            return False
        cap = self.pairings.cap(run.app_id)
        return cap is not None and self.usage.points_today(run.app_id) >= cap

    def run_finished(self, run: Run) -> None:
        self.usage.record(run)
        log_run(self.log, run)
        self.changed()

    # --- starting and stopping ----------------------------------------------------------------------------------------

    async def start(self, use_tls: bool = True, phone_port: int | None = None, local_port: int | None = None) -> None:
        """Starts listening. Port 0 picks a free port (tests). Raises OSError if a port is in use."""
        await self.claude.refresh()  # free: no question is asked; first, so a busy port can't skip it
        if self._claude_watch is None:
            self._claude_watch = asyncio.create_task(self._watch_claude())
        if self._update_watch is None:  # a minute from now, then every 12 hours, while the switch is on
            self._update_watch = asyncio.create_task(self.updates.watch())
        if self._sweeper is None:
            self._sweeper = asyncio.create_task(self._sweep_now_and_then())
        pport =self.settings.phone_port if phone_port is None else phone_port
        lport = self.settings.local_port if local_port is None else local_port
        ctx = tls.server_context(self.folder) if use_tls else None

        phone = web.AppRunner(self.server.phone_app(), access_log=None, handle_signals=False)
        await phone.setup()
        self._runners.append(phone)
        site = web.TCPSite(phone, "0.0.0.0", pport, ssl_context=ctx)
        await site.start()
        self.phone_port = site._server.sockets[0].getsockname()[1]
        try:  # IPv6 too, for names like my-pc.local; fine if this PC has no IPv6
            await web.TCPSite(phone, "::", self.phone_port, ssl_context=ctx).start()
        except OSError:
            pass

        local = web.AppRunner(self.server.local_app(), access_log=None, handle_signals=False)
        await local.setup()
        self._runners.append(local)
        lsite = web.TCPSite(local, "127.0.0.1", lport)
        await lsite.start()
        self.local_port = lsite._server.sockets[0].getsockname()[1]
        if self.local_port != self.token.port:
            self.token.port = self.local_port
            self.token.write(self.token.token)
        self.log.info("ClaudeIn %s started: phones on %s, programs on 127.0.0.1:%s, Claude Code %s (%s)",
                      config.VERSION, self.phone_port, self.local_port, self.claude_version, self.claude.state)
        if self.settings.remote_keys:
            await self.start_remote()

    async def _watch_claude(self) -> None:
        """Looks at Claude Code and the account again now and then, so an update or an expired login shows up."""
        while True:
            await asyncio.sleep(CLAUDE_RECHECK_S)
            await self.claude.refresh()

    async def _sweep_now_and_then(self) -> None:
        while True:
            await asyncio.sleep(SWEEP_EVERY_S)
            self.sweep()

    # --- detached runs (phase 8b) ---------------------------------------------------------------------------------------

    def sweep(self) -> None:
        """Drops finished detached runs kept longer than an hour (they live only in memory), and closes the Claude
        Codes kept open that nobody came back to."""
        self.runner.sweep()
        now = time.monotonic()
        for rid, run in list(self.runs.items()):
            if run.spec.detach and run.finished_mono is not None and now - run.finished_mono >= runs.KEEP_DETACHED_S:
                self.runs.pop(rid, None)

    def detached_count(self, app_id: str) -> int:
        """Detached runs of [app_id] waiting, running or kept."""
        self.sweep()
        return sum(1 for r in self.runs.values() if r.spec.detach and r.app_id == app_id)

    def _end_detached(self, device_id: str) -> None:
        """Stops the device's detached runs and drops the kept ones (nobody may read them any more)."""
        for rid, run in list(self.runs.items()):
            if run.spec.detach and run.is_phone and run.device_id == device_id:
                run.close()
                self.runs.pop(rid, None)

    def set_device_enabled(self, device_id: str, on: bool) -> None:
        """The device switch. Off: its new requests are refused and its detached runs end; its other runs (which it
        is still watching) carry on, as before."""
        self.pairings.set_enabled(device_id, on)
        if not on:
            self._end_detached(device_id)
            self.runner.drop_warm(device_id)

    # --- API keys on other devices (phase 10d) -------------------------------------------------------------------------

    async def start_remote(self) -> None:
        """Opens the HTTPS door for API keys on the owner's other devices: on the Tailscale address only, with
        Tailscale's trusted certificate. Never raises: what is missing becomes remote_problem, which the tray shows."""
        if self._remote_runner is not None:
            return
        self.remote_problem = None
        ts = await asyncio.to_thread(self.tailscale_status)
        if not ts.on:
            self.remote_problem = ("Tailscale isn't installed on this PC." if ts.state == "missing" else
                                   "Tailscale is off. Turn it on, then switch “Other devices” off and on again.")
            self.changed()
            return
        if not ts.full_name:
            self.remote_problem = "This PC has no Tailscale name yet. Turn on MagicDNS in Tailscale's admin page."
            self.changed()
            return
        cert, key = self.folder / REMOTE_CERT, self.folder / REMOTE_KEY
        problem = await asyncio.to_thread(self.fetch_cert, ts.full_name, cert, key)
        if problem is not None:
            self.remote_problem = problem
            self.log.info("API keys on other devices: no certificate")
            self.changed()
            return
        import ssl

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            ctx.load_cert_chain(cert, key)
        except (OSError, ssl.SSLError):
            self.remote_problem = "Tailscale's certificate couldn't be read. Switch “Other devices” off and on again."
            self.changed()
            return
        runner = web.AppRunner(self.server.remote_app(), access_log=None, handle_signals=False)
        await runner.setup()
        port = self.settings.remote_key_port
        try:
            first = web.TCPSite(runner, ts.addresses[0], port, ssl_context=ctx)
            await first.start()
            port = first._server.sockets[0].getsockname()[1]
            for a in ts.addresses[1:] + ts.addresses6:
                with contextlib.suppress(OSError):  # an extra address that can't be used is fine
                    await web.TCPSite(runner, a, port, ssl_context=ctx).start()
        except OSError:
            await runner.cleanup()
            self.remote_problem = f"Port {port} is used by another program, so other devices can't use API keys."
            self.changed()
            return
        self._remote_runner, self._remote_ctx, self.remote_port = runner, ctx, port
        name = ts.full_name.lower()
        self.server.remote_hosts = {f"{name}:{port}"} | {f"{a}:{port}" for a in ts.addresses} | {
            f"[{a}]:{port}" for a in ts.addresses6}
        self.remote_address = f"https://{name}:{port}"
        if self._remote_renew is None:
            self._remote_renew = asyncio.create_task(self._renew_remote(ts.full_name))
        self.log.info("API keys on other devices: on, port %s", port)
        self.changed()

    async def _renew_remote(self, full_name: str) -> None:
        """Asks Tailscale for the certificate once a day; a renewed one is used for new connections at once."""
        import ssl

        while True:
            await asyncio.sleep(REMOTE_RENEW_S)
            cert, key = self.folder / REMOTE_CERT, self.folder / REMOTE_KEY
            problem = await asyncio.to_thread(self.fetch_cert, full_name, cert, key)
            if problem is None and self._remote_ctx is not None:
                with contextlib.suppress(OSError, ssl.SSLError):
                    self._remote_ctx.load_cert_chain(cert, key)

    async def stop_remote(self) -> None:
        if self._remote_renew is not None:
            self._remote_renew.cancel()
            self._remote_renew = None
        if self._remote_runner is not None:
            await self._remote_runner.cleanup()
            self._remote_runner = None
        self.remote_port, self.remote_address, self._remote_ctx = None, "", None
        self.server.remote_hosts = set()

    async def set_remote_keys(self, on: bool) -> None:
        """The main switch "API keys on my other devices"."""
        self.settings.remote_keys = on
        self.settings.save()
        await self.stop_remote()
        self.remote_problem = None
        if on:
            await self.start_remote()
        else:
            self.log.info("API keys on other devices: off")
        self.changed()

    async def remote_rule(self):
        """The firewall rule for the door (reads only)."""
        from . import firewall

        return await asyncio.to_thread(firewall.check, self.remote_port or self.settings.remote_key_port, True)

    async def set_up_remote_rule(self) -> str:
        """Adds that rule. Windows asks the owner first. Returns "done", "cancelled" or "failed"."""
        from . import firewall

        result = await asyncio.to_thread(firewall.set_up, self.remote_port or self.settings.remote_key_port, True)
        self.log.info("API keys firewall rule set-up: %s", result)
        return result

    async def stop(self) -> None:
        await self.stop_remote()
        if self._sweeper is not None:
            self._sweeper.cancel()
        if self._claude_watch is not None:
            self._claude_watch.cancel()
        if self._update_watch is not None:
            self._update_watch.cancel()
        self.claude.cancel_sign_in()
        await self.scheduler.shutdown()
        await self.runner.shutdown()
        for r in self._runners:
            await r.cleanup()
        self._runners.clear()
        self.usage.close()
        self.log.info("ClaudeIn stopped.")

    # --- owner's actions (the tray calls these) ------------------------------------------------------------------------

    def pair(self, app_name: str, device: str) -> tuple[Device, str]:
        return self.pairings.pair(app_name, device)

    def pair_web(self, app_name: str, origin: str) -> tuple[Device, str]:
        """A website pairing (web apps). Raises ValueError for a bad name or address."""
        return self.pairings.pair_web(app_name, origin)

    def pair_key(self, app_name: str, default_model: str, priority: str = "interactive",
                 remote: bool = False, models: list[str] | None = None) -> tuple[Device, str]:
        """A new API key (phase 10a). Raises ValueError for a bad name, model or priority."""
        return self.pairings.pair_key(app_name, default_model, priority, remote, models)

    def set_key_options(self, device_id: str, default_model: str | None = None, priority: str | None = None,
                        remote: bool | None = None, models: list[str] | None = None) -> None:
        self.pairings.set_key_options(device_id, default_model, priority, remote, models)

    def forget(self, device_id: str) -> None:
        """Deletes the device's code for good; its runs stop at once."""
        self.pairings.forget(device_id)
        self.scheduler.stop_device(device_id)
        self._end_detached(device_id)
        self.runner.drop_warm(device_id)

    def status(self) -> dict:
        s = self.scheduler
        return {
            "paused": self.settings.paused,
            "working": len(s.running),
            "waiting": len(s.waiting),
            "quiet_min": s.quiet_minutes(),
            "workers": self.settings.workers,
            "claude_version": self.claude_version,
            "signed_in": self.signed_in(),
            "plan": self.plan_use(),
            "problems": self.problems(),
            "claude": self.claude_summary(),
        }

    def signed_in(self) -> bool | None:
        """From Claude Code's own `auth status` (free), and corrected by runs: True after one that worked, False when
        Claude Code said it is signed out, None when it can't be told."""
        return self.claude.signed_in

    def claude_summary(self) -> dict:
        c = self.claude
        return {"state": c.state, "version": c.version, "path": str(c.path) if c.path else None,
                "email": c.account.email if c.account else None, "plan": c.account.plan if c.account else None,
                "own_login": self.settings.own_login, "copy": self.settings.claude_copy, "suspect": c.suspect,
                "needs_setup": c.needs_setup(), "login": c.login.state, "install": c.install.state}

    def plan_use(self) -> dict | None:
        """The plan's 5-hour and 7-day use (0-1) Claude Code last reported, for the whole plan."""
        raw = self.runner.last_limits
        if raw:
            w = raw.get("unifiedWindows") or {}
            five = (w.get("five_hour") or {}).get("utilization")
            week = (w.get("seven_day") or {}).get("utilization")
            if isinstance(five, (int, float)):
                return {"five_hour": five, "seven_day": week, "resets_at": raw.get("resetsAt")}
        last = self.usage.latest_limits()
        return {"five_hour": last["five_hour"], "seven_day": last["seven_day"], "resets_at": None} if last else None

    def problems(self) -> list[str]:
        remote = [f"API keys on other devices: {self.remote_problem}"] if (
            self.settings.remote_keys and self.remote_problem) else []
        return list(self.start_problems) + remote + self.claude.problems()

    # --- phone access (phase 4) ----------------------------------------------------------------------------------------

    async def phone_access(self) -> "PhoneAccess":
        """The "Phone access" check: Tailscale, the firewall rule and port 8790. Reads only; changes nothing."""
        from . import firewall, tailscale

        port = self.phone_port or self.settings.phone_port
        ts, rule = await asyncio.gather(asyncio.to_thread(tailscale.status), asyncio.to_thread(firewall.check, port))
        return PhoneAccess(ts, rule, port, listening=self.phone_port is not None)

    async def set_up_phone_access(self) -> str:
        """Adds the firewall rule. Windows asks the owner first. Returns "done", "cancelled" or "failed"."""
        from . import firewall

        result = await asyncio.to_thread(firewall.set_up, self.phone_port or self.settings.phone_port)
        self.log.info("Phone access set-up: %s", result)
        return result

    # --- Claude Code and the account (the Claude page and the panel call these) ----------------------------------------

    async def recheck_claude(self) -> None:
        await self.claude.refresh()

    async def sign_in(self) -> bool:
        return await self.claude.sign_in()

    def cancel_sign_in(self) -> None:
        self.claude.cancel_sign_in()

    async def sign_out(self) -> None:
        self.runner.drop_warm(everything=True)  # they hold the login that is being given up
        await self.claude.sign_out()

    async def set_own_login(self, on: bool) -> None:
        """Own login: ClaudeIn keeps its Claude login apart from the terminal's. Off: it uses this PC's Claude Code login."""
        self.settings.own_login = on
        self.settings.save(self.folder)
        await self.claude.refresh()

    async def install_claude_copy(self) -> bool:
        return await self.claude.install_own_copy()

    async def use_installed_claude(self) -> None:
        await self.claude.use_installed_copy()

    async def check_claude(self) -> dict:
        """'Check Claude Code': one tiny Haiku question, through the queue like any other. Only on the owner's click."""
        from .runs import RunSpec

        spec = RunSpec(model="haiku", system="Reply with one word.", prompt="Reply with the word OK.",
                       builtin_tools=[], max_turns=1, max_budget_usd=0.2)
        self.pairings.ensure_app("claudein", "ClaudeIn")
        run = Run(spec, "claudein", "ClaudeIn", None, "ClaudeIn (this PC)", is_phone=False)
        self.scheduler.submit(run)
        await run.finished.wait()
        return run.result or {}

    def restore(self, path: Path) -> None:
        """Puts back a pairings backup. ClaudeIn must restart afterwards to use the restored certificate."""
        from . import backup

        backup.restore(self.folder, path)
        self.pairings.load()


class PhoneAccess:
    """What the "Phone access" check found, as plain lines."""

    def __init__(self, ts, rule, port: int, listening: bool):
        self.ts, self.rule, self.port, self.listening = ts, rule, port, listening

    @property
    def lines(self) -> list[tuple[bool, str]]:
        ts, rule = self.ts, self.rule
        if ts.on:
            t = (True, f"Tailscale is on. This PC is {ts.name or 'on Tailscale'} at {ts.addresses[0]}.")
        elif ts.state == "missing":
            t = (False, "Tailscale isn't installed. Phones can reach ClaudeIn only at home.")
        else:
            t = (False, "Tailscale is off. Phones can reach ClaudeIn only at home. Turn Tailscale on.")
        if rule.state == "ok":
            f = (True, f"The firewall rule is there (port {self.port}, Tailscale and home network only).")
        elif rule.state == "off":
            f = (False, "The firewall rule is turned off.")
        elif rule.state == "different":
            f = (False, f"The firewall rule needs setting up again: {rule.detail}.")
        else:
            f = (False, "The firewall rule isn't set up yet." + (f" ({rule.detail})" if rule.detail else ""))
        p = ((True, f"ClaudeIn is listening for phones on port {self.port}.") if self.listening else
             (False, f"ClaudeIn isn't listening on port {self.port}. Another program may be using it."))
        return [t, f, p]

    @property
    def needs_rule(self) -> bool:
        return self.rule.state != "ok"

    @property
    def all_ok(self) -> bool:
        return all(ok for ok, _ in self.lines)


def lan_addresses() -> list[str]:
    """This PC's addresses on home networks and Tailscale, for typing into a phone."""
    found = []
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        infos = []
    for info in infos:
        a = info[4][0]
        ip = ipaddress.ip_address(a)
        if (ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10")) and not ip.is_loopback and a not in found:
            found.append(a)
    return found
