"""Finding this PC on Tailscale (plan phase 4): its Tailscale address and name, and whether Tailscale is on.

It only asks the Tailscale program installed on this PC (`tailscale status --json`). Nothing goes to the internet, and
nothing is changed.

Phase 10d: for API keys on the owner's other devices, Tailscale also gives this PC a certificate every device trusts,
for its Tailscale name (`tailscale cert`). Tailscale gets it from Let's Encrypt, so the name appears in the public list
of certificates (only the name; nobody can reach the PC with it). Tailscale keeps it and renews it when it nears its end.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass
class Tailscale:
    state: str  # "on", "off" (installed but not connected) or "missing" (not installed)
    name: str = ""  # the PC's Tailscale name, such as my-pc
    full_name: str = ""  # with the tailnet, such as my-pc.example.ts.net
    addresses: list[str] = field(default_factory=list)  # IPv4 only: what a person types into a phone
    addresses6: list[str] = field(default_factory=list)  # IPv6, for listening on (phase 10d)

    @property
    def on(self) -> bool:
        return self.state == "on" and bool(self.addresses)


def find_exe() -> Path | None:
    found = shutil.which("tailscale")
    if found:
        return Path(found)
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base and (p := Path(base) / "Tailscale" / "tailscale.exe").is_file():
            return p
    return None


def parse(text: str) -> Tailscale:
    """Reads the answer of `tailscale status --json`."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return Tailscale("off")
    if not isinstance(data, dict) or data.get("BackendState") != "Running":
        return Tailscale("off")
    me = data.get("Self") or {}
    full = str(me.get("DNSName") or "").rstrip(".")
    name = full.split(".", 1)[0] if full else str(me.get("HostName") or "")
    addresses, addresses6 = [], []
    for a in me.get("TailscaleIPs") or []:
        try:
            ip = ipaddress.ip_address(a)
        except ValueError:
            continue
        if ip.version == 4 and ip in TAILSCALE_V4:
            addresses.append(str(ip))
        elif ip.version == 6 and ip in TAILSCALE_V6:
            addresses6.append(str(ip))
    return Tailscale("on" if addresses else "off", name, full, addresses, addresses6)


def status(timeout: float = 5.0) -> Tailscale:
    exe = find_exe()
    if exe is None:
        return Tailscale("missing")
    try:
        out = subprocess.run([str(exe), "status", "--json"], capture_output=True, text=True, timeout=timeout,
                             creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError):
        return Tailscale("off")
    return parse(out.stdout)


def is_tailscale(address: str) -> bool:
    try:
        return ipaddress.ip_address(address) in TAILSCALE_V4
    except ValueError:
        return False


# --- the trusted certificate (phase 10d) ---------------------------------------------------------------------------------

def fetch_cert(full_name: str, cert_file: Path, key_file: Path, timeout: float = 120.0) -> str | None:
    """Asks Tailscale for this PC's certificate (a fresh one when it nears its end). None when it worked, else a plain
    reason. The files are written by Tailscale itself."""
    exe = find_exe()
    if exe is None:
        return "Tailscale isn't installed on this PC."
    if not full_name:
        return "This PC has no Tailscale name yet. Turn on MagicDNS in Tailscale's admin page."
    try:
        out = subprocess.run([str(exe), "cert", "--cert-file", str(cert_file), "--key-file", str(key_file), full_name],
                             capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW,
                             encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return "Tailscale took too long to give the certificate. ClaudeIn will try again later."
    except (OSError, subprocess.SubprocessError):
        return "Tailscale couldn't be asked for the certificate."
    if out.returncode == 0 and cert_file.is_file() and key_file.is_file():
        return None
    said = " ".join((out.stderr or out.stdout or "").split())[:300]
    if "https" in said.lower() and ("enable" in said.lower() or "not enabled" in said.lower()):
        return "HTTPS certificates are switched off in Tailscale. Turn on “HTTPS Certificates” in Tailscale's admin page."
    if "access denied" in said.lower():
        return "Tailscale refused to give the certificate to this Windows account (access denied)."
    return "Tailscale couldn't give the certificate" + (f": {said}" if said else ".")


def cert_ends(cert_file: Path) -> dt.datetime | None:
    """When the certificate in [cert_file] stops being valid (UTC), or None if there is none to read."""
    try:
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
    except (OSError, ValueError):
        return None
    return cert.not_valid_after_utc
