"""Existing TAP lifecycle with explicit profile paths and macOS operations.

Preserves launchd KeepAlive, raised fd limit, start/arm/probe, and
disarm-before-stop. See docs/runtime.md for deliberate failure-path changes.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import secrets
import socket
import ssl
import subprocess
import time
from urllib.parse import urlsplit

BACKEND_VERSION = "12.2.3"
HTTPS_TRUST_PROBE_URL = "https://example.com/"


def certificate_common_name(path):
    try:
        certificate = ssl._ssl._test_decode_cert(str(path))
    except (OSError, ValueError, ssl.SSLError) as error:
        raise TapError(f"Cannot decode profile CA: {error}") from error
    for relative_name in certificate.get("subject", ()):
        for name, value in relative_name:
            if name == "commonName" and value:
                return value
    raise TapError("Profile CA has no common name")
ADDON = Path(__file__).with_name("capture.py").resolve()
NS = "/usr/sbin/networksetup"
OFF_DRAIN_SECONDS = 10


def off_drain_seconds():
    """Grace window (seconds) for the post-off CONNECT drain (#176); 0 disables.

    Overridable via TAP_OFF_DRAIN_SECONDS so an operator can restore the old
    instant-stop behavior (0) or widen the window; a bad value falls back to the
    default rather than failing `off`.
    """
    raw = os.environ.get("TAP_OFF_DRAIN_SECONDS")
    if raw is None:
        return OFF_DRAIN_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        return OFF_DRAIN_SECONDS


def stamped(message):
    """Prefix a log line with an ISO-8601 UTC timestamp (millisecond precision).

    The controller and background host inherit their launchd log fd, so their
    own lines carry no time. This makes "when did the Hub restart / this task
    run" answerable from the log alone (see docs/managed-components.md).
    """
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    return f"{now.strftime('%Y-%m-%dT%H:%M:%S')}.{now.microsecond // 1000:03d}Z {message}"


class TapError(Exception):
    pass


class StartupError(TapError):
    """Startup mutated the profile job; Lifecycle must recover before cleanup."""


def atomic_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


@dataclass
class Profile:
    root: Path
    backend: str
    port: int
    routing: str
    probe_url: str
    addons: list
    version: int = 1
    bridge: dict = None
    components: dict = None
    capture: dict = None
    passthrough: list = None

    def __post_init__(self):
        self.root = self.root.expanduser().resolve()
        if self.version != 1 or self.routing not in ("explicit", "system"):
            raise TapError("Unsupported profile version or routing mode")
        if type(self.port) is not int or not 1024 <= self.port <= 65535:
            raise TapError("Profile port must be between 1024 and 65535")
        url = urlsplit(self.probe_url)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
            raise TapError("Probe must be an HTTP(S) URL without credentials")
        if not Path(self.backend).is_absolute():
            raise TapError("Backend must be an explicit absolute path")
        if not isinstance(self.addons, list) or not all(isinstance(p, str) and Path(p).is_absolute() for p in self.addons):
            raise TapError("Additional addons must be explicit absolute paths")

        if self.bridge is not None:
            from .bridge import configuration
            configuration(self.bridge)
            if self.bridge['hub_port'] == self.port:
                raise TapError('Bridge Hub and proxy must use different ports')
        if self.components is not None:
            from .components import configuration
            configuration(self.components, self)
        if self.capture is not None:
            from .capture import capture_limits
            try:
                self.capture = capture_limits(self.capture)
            except ValueError as error:
                raise TapError(str(error)) from error
            if self.capture.get('live_routes') and (not self.bridge or not self.bridge['enabled'] or self.components is None):
                raise TapError('Live capture requires an enabled managed bridge/Hub')
        from .passthrough import configuration as passthrough_configuration
        try:
            self.passthrough = passthrough_configuration(self.passthrough)
        except ValueError as error:
            raise TapError(str(error)) from error

    @property
    def label(self):
        return "com.tap.core." + hashlib.sha256(str(self.root).encode()).hexdigest()[:16]

    @property
    def plist(self):
        return Path.home() / "Library/LaunchAgents" / (self.label + ".plist")

    @property
    def snapshot(self):
        return self.root / "state/proxy-before.json"

    def save(self):
        if self.bridge is not None:
            from .bridge import configuration, read_scripts
            configuration(self.bridge)
            if self.bridge['hub_port'] == self.port:
                raise TapError('Bridge Hub and proxy must use different ports')
        from .pack_store import PackStore
        effective_bridge = PackStore(self.root).effective_bridge(self.bridge)
        if effective_bridge is not None and effective_bridge['enabled']:
            from .bridge import read_scripts
            read_scripts(effective_bridge)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        (self.root / ".metadata_never_index").touch(exist_ok=True)
        for directory in ("data", "state", "certificates", "logs"):
            path = self.root / directory
            if path.is_symlink():
                raise TapError(f"Profile-owned directory must not be a symlink: {directory}")
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.chmod(0o700)
        if self.bridge is not None:
            from .bridge import token_file, read_token
            path = token_file(self.root)
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                read_token(self.root)
            else:
                with os.fdopen(descriptor, 'w') as handle:
                    handle.write(secrets.token_hex(24) + '\n')
        if self.components is not None:
            from .components import prepare
            prepare(self)
        data = asdict(self)
        del data["root"]
        atomic_json(self.root / "profile.json", data)

    @classmethod
    def load(cls, root):
        try:
            return cls(root=root, **json.loads((root / "profile.json").read_text()))
        except (OSError, ValueError, TypeError) as error:
            raise TapError(f"Cannot load profile: {error}") from error


@contextmanager
def profile_lock(root, *, busy_message="Another command is changing this profile", wait_seconds=0,
                 shared=False):
    """Acquire a profile lease, optionally waiting for a bounded drain.

    Ordinary commands keep fail-fast semantics. Safety operations such as
    network recovery may restore the host first and then wait briefly for a
    running command to release the profile before process cleanup. A shared
    lease coexists with other shared holders and is refused only while an
    exclusive one is held; an exclusive lease is refused while any holder exists.
    """
    if type(wait_seconds) not in (int, float) or wait_seconds < 0:
        raise ValueError("Lock wait must be a non-negative number of seconds")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    operation = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB
    with (root / "command.lock").open("a") as lock:
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                fcntl.flock(lock, operation)
                break
            except BlockingIOError as error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TapError(busy_message) from error
                time.sleep(min(0.05, remaining))
        yield lock


def command_execution_lock(root, *, busy_message="A command from this profile is still running", key=None,
                           shared=False):
    """Lease installed command execution without blocking profile lifecycle.

    Running a command takes the lease shared: commands of one pack, whether
    dispatched from the CLI or by the background controller, run concurrently
    and a pack that must not run two writers keeps its own lock. Pack mutation
    takes the lease exclusive (the default) and is refused while any command of
    that pack runs. The lease is inherited by a provider child so mutation
    cannot remove the selected version after the dispatcher exits.
    Capture/network lifecycle deliberately uses the independent profile lease.
    key scopes the lease to one pack id: a running command then blocks only
    mutation of its own pack, never operations on unrelated packs.
    """
    directory = Path(root) / "state/command-execution"
    if key is not None:
        directory = directory / ("pack-" + hashlib.sha256(key.encode()).hexdigest()[:24])
    return profile_lock(directory, busy_message=busy_message, shared=shared)


class MacOS:
    """All OS operations live here; lifecycle tests provide controlled adapters."""
    def run(self, args, *, check=True, timeout=15):
        try:
            result = subprocess.run([str(arg) for arg in args], text=True, capture_output=True,
                                    timeout=timeout, env={**os.environ, "LC_ALL": "C"})
        except (OSError, subprocess.TimeoutExpired) as error:
            raise TapError(f"Cannot run {args[0]}: {error}") from error
        if check and result.returncode:
            raise TapError(f"{args[0]} failed: {result.stderr.strip() or result.stdout.strip()}")
        return result

    def backend_version(self, profile):
        output = self.run([profile.backend, "--version"]).stdout
        if not re.search(r"^Mitmproxy: " + re.escape(BACKEND_VERSION) + r"(?:\s|$)", output, re.M):
            raise TapError(f"This checkout requires mitmproxy {BACKEND_VERSION}; got {output.strip()}")
        for path in [ADDON, *map(Path, profile.addons)]:
            if not path.is_file():
                raise TapError(f"Missing addon: {path}")
        return BACKEND_VERSION

    def target(self, profile):
        return f"gui/{os.getuid()}/{profile.label}"

    def service_info(self, profile):
        result = self.run(["/bin/launchctl", "print", self.target(profile)], check=False)
        if result.returncode == 0:
            return result.stdout
        if result.returncode == 113 and f'Could not find service "{profile.label}"' in result.stderr:
            return None
        raise TapError(f"Cannot inspect profile service: {result.stderr.strip() or result.stdout.strip() or result.returncode}")

    def service_pid(self, profile):
        info = self.service_info(profile)
        if info is None:
            return None
        match = re.search(r"^\s*pid = (\d+)\s*$", info, re.M)
        return int(match[1]) if match else None

    def service_loaded(self, profile):
        return self.service_info(profile) is not None

    def port_open(self, profile):
        try:
            with socket.create_connection(("127.0.0.1", profile.port), timeout=0.3):
                return True
        except ConnectionRefusedError:
            return False
        except OSError as error:
            raise TapError(f"Cannot inspect listener: {error}") from error

    def owns_port(self, profile):
        pid = self.service_pid(profile)
        if not pid:
            return False
        result = self.run(["/usr/sbin/lsof", "-nP", f"-iTCP:{profile.port}", "-sTCP:LISTEN", "-t"], check=False)
        if result.returncode == 1 and not result.stdout and not result.stderr:
            return False
        if result.stderr or result.returncode != 0:
            raise TapError(f"Cannot inspect listener ownership: {result.stderr.strip() or result.stdout.strip() or result.returncode}")
        owners = result.stdout.split()
        if not owners or not all(owner.isdigit() for owner in owners):
            raise TapError("Unrecognized listener ownership output")
        return set(owners) == {str(pid)}

    def write_plist(self, profile):
        from .routing import select_routing
        from .capture import capture_limits, mitm_size
        limits = capture_limits(profile.capture)
        from .pack_store import PackStore
        store = PackStore(profile.root)
        limits = store.effective_capture(limits)
        store.publish_subscriptions()
        args = [profile.backend, *select_routing(profile, self).backend_args(),
                "--set", "confdir=" + str(profile.root / "certificates"),
                "--set", f"stream_large_bodies={mitm_size(limits['stream_large_bodies'])}",
                "-s", str(ADDON),
                "-s", str(Path(__file__).with_name("session_observation.py").resolve())]
        if profile.bridge is not None:
            args.extend(['-s', str(Path(__file__).with_name('bridge.py').resolve())])
        for addon in profile.addons:
            args.extend(["-s", addon])
        # Preserve the legacy shell ulimit wrapper; quote argv, never interpolate
        # raw paths into shell code. plistlib handles XML-sensitive characters.
        plist = {"Label": profile.label,
                 "ProgramArguments": ["/bin/bash", "-c", "ulimit -n 65536 || exit; exec " + shlex.join(args)],
                 "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 3,
                 "WorkingDirectory": str(profile.root),
                 "EnvironmentVariables": {"TAP_CORE_DATA": str(profile.root / "data"),
                                          "TAP_CORE_STATE": str(profile.root / "state"),
                                          "TAP_CORE_PROFILE": str(profile.root),
                                          "TAP_CORE_CAPTURE": json.dumps(limits, separators=(",", ":"))},
                 "StandardOutPath": str(profile.root / "logs/capture.log"),
                 "StandardErrorPath": str(profile.root / "logs/capture.log")}
        # `on` makes the profile authoritative again: drop a policy handed to a
        # previous proxy by `tap capture reload` (#247).
        from .capture import POLICY_FILE
        (profile.root / "state" / POLICY_FILE).unlink(missing_ok=True)
        profile.plist.parent.mkdir(parents=True, exist_ok=True)
        temporary = profile.plist.with_suffix(".tmp")
        temporary.write_bytes(plistlib.dumps(plist))
        temporary.chmod(0o600)
        temporary.replace(profile.plist)

    def wait(self, predicate, seconds=15):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if predicate():
                return True
            time.sleep(0.25)
        return predicate()

    def start(self, profile):
        if self.owns_port(profile) and self.port_open(profile):
            return
        if self.port_open(profile):
            raise TapError(f"Port {profile.port} is occupied; its owner will not be stopped")
        if self.service_loaded(profile):
            self.stop(profile)
        try:
            self.write_plist(profile)
            self.run(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", profile.plist])
            if not self.wait(lambda: self.owns_port(profile) and self.port_open(profile)):
                raise TapError(f"Profile service did not acquire port {profile.port}; see {profile.root / 'logs/capture.log'}")
        except (TapError, OSError) as error:
            # Do not stop here: an earlier session may still have armed routing.
            raise StartupError(str(error)) from error

    def stop(self, profile):
        # Remove autoload first, but still attempt bootout if removal fails.
        errors = []
        for path in (profile.plist, profile.plist.with_suffix(".tmp")):
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                errors.append(f"Cannot remove {path}: {error}")
        try:
            # Stop the exact job. Never pkill by port or an addon substring.
            pid = self.service_pid(profile)
            if self.service_loaded(profile):
                self.run(["/bin/launchctl", "bootout", self.target(profile)])
            def stopped():
                if self.service_loaded(profile):
                    return False
                if pid:
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        return True
                    return False
                return True
            if not self.wait(stopped):
                raise TapError("Profile service did not stop")
        except (TapError, OSError) as error:
            errors.append(str(error))
        if errors:
            raise TapError("Profile cleanup FAILED: " + "; ".join(errors))

    def drain(self, profile, seconds):
        """Hold the listener port as a CONNECT tunnel for a grace window (#176).

        Best-effort: called after the backend is stopped so straggling keep-alive
        clients tunnel direct instead of hitting a closed port. Never fatal.
        """
        from .drain import run
        return run("127.0.0.1", profile.port, seconds)

    def flows(self, profile):
        for _ in range(3):
            result = self.run(["/usr/bin/curl", "--silent", "--show-error", "--fail", "--noproxy", "",
                               "--max-time", "5", "--proxy", f"http://127.0.0.1:{profile.port}",
                               "--output", "/dev/null", profile.probe_url], check=False, timeout=7)
            if result.returncode == 0:
                return True
        return False

    def https_decryption(self, profile):
        """Prove MITM decryption and this curl client's default trust separately."""
        ca = profile.root / "certificates/mitmproxy-ca-cert.pem"
        base = ["/usr/bin/curl", "--silent", "--show-error", "--fail",
                "--noproxy", "", "--max-time", "8", "--proxy",
                f"http://127.0.0.1:{profile.port}", "--output", "/dev/null"]

        def probe(extra):
            result = self.run([*base, "--write-out", "%{certs}", *extra,
                               HTTPS_TRUST_PROBE_URL], check=False, timeout=10)
            error = " ".join((result.stderr or "").split())[-1000:] or None
            match = re.search(r"(?m)^Issuer:.*?\bCN\s*=\s*([^,\r\n]+)", result.stdout or "")
            return result.returncode == 0, error, match.group(1).strip() if match else None

        if ca.is_file():
            ca_name = certificate_common_name(ca)
            ca_ok, decryption_error, peer_issuer = probe(["--cacert", str(ca)])
            decrypted = ca_ok and peer_issuer == ca_name
            if ca_ok and not decrypted:
                decryption_error = (f"peer issuer {peer_issuer or 'unknown'} does not match "
                                    f"profile CA {ca_name}")
        else:
            ca_name, peer_issuer = None, None
            decrypted, decryption_error = False, f"profile CA missing: {ca}"
        trust_ok, trust_error, trusted_peer_issuer = probe([])
        trusted = trust_ok and trusted_peer_issuer == ca_name
        if trust_ok and not trusted:
            trust_error = (f"peer issuer {trusted_peer_issuer or 'unknown'} does not match "
                           f"profile CA {ca_name or 'missing'}")
        return {"probe_url": HTTPS_TRUST_PROBE_URL,
                "profile_ca_verified": decrypted,
                "system_trust_verified": trusted,
                "profile_ca_common_name": ca_name,
                "peer_issuer_common_name": peer_issuer,
                "profile_ca_error": decryption_error,
                "system_trust_error": trust_error,
                "browser_trust": "not_checked; browser trust is separate from curl"}

    def services(self):
        lines = self.run([NS, "-listallnetworkservices"]).stdout.splitlines()
        services = [line for line in lines[1:] if line and not line.startswith("*")]
        if not services:
            raise TapError("No enabled network services could be enumerated")
        return services

    def active_service(self):
        route = self.run(["/sbin/route", "-n", "get", "default"]).stdout
        match = re.search(r"^\s*interface:\s*(\S+)\s*$", route, re.M)
        if not match:
            raise TapError("Cannot determine the default network interface")
        interface = match[1]
        order = self.run([NS, "-listnetworkserviceorder"]).stdout
        entries = re.findall(
            r"^[ \t]*\(\d+\)\s+(.+?)\s*$\n"
            r"^[ \t]*\(Hardware Port:.*?,\s*Device:\s*([^,)]+)(?:,.*)?\)\s*$",
            order, re.M)
        for service, device in entries:
            if device.strip() == interface:
                return service.strip()
        raise TapError(f"No enabled network service maps to default interface {interface}")

    def proxy(self, service, secure=False):
        output = self.run([NS, "-getsecurewebproxy" if secure else "-getwebproxy", service]).stdout
        values = dict(line.split(": ", 1) for line in output.splitlines() if ": " in line)
        if values.get("Enabled") not in ("Yes", "No") or "Server" not in values or "Port" not in values:
            raise TapError(f"Cannot read proxy state for {service}")
        return {"enabled": values["Enabled"] == "Yes", "server": values["Server"], "port": int(values["Port"])}

    def bypass(self, service):
        lines = self.run([NS, "-getproxybypassdomains", service]).stdout.strip().splitlines()
        return [] if len(lines) == 1 and lines[0].startswith("There aren't any bypass domains") else lines

    def network_state(self):
        return {name: {"http": self.proxy(name), "https": self.proxy(name, True), "bypass": self.bypass(name)}
                for name in self.services()}

    def set_proxy(self, service, secure, state):
        kind = "securewebproxy" if secure else "webproxy"
        if not state["enabled"]:
            # Setting an endpoint can itself enable it. Disable directly instead
            # of briefly routing traffic through a previously configured server.
            self.run(["/usr/bin/sudo", "-n", NS, "-set" + kind + "state", service, "off"])
            return
        if state["server"] and state["port"]:
            self.run(["/usr/bin/sudo", "-n", NS, "-set" + kind, service, state["server"], str(state["port"])])
        self.run(["/usr/bin/sudo", "-n", NS, "-set" + kind + "state", service, "on" if state["enabled"] else "off"])

    def set_bypass(self, service, domains):
        self.run(["/usr/bin/sudo", "-n", NS, "-setproxybypassdomains", service, *(domains or ["Empty"])])



class Lifecycle:
    def __init__(self, profile, os_adapter):
        self.profile, self.os = profile, os_adapter

    @property
    def routing(self):
        # Selection follows the current profile, as it did before extraction.
        from .routing import select_routing
        return select_routing(self.profile, self.os)

    def recover(self, failure, cleanup=False):
        route = self.routing
        try:
            route.restore()
        except (TapError, OSError, ValueError) as error:
            raise TapError(f"{failure}; rollback FAILED: {error}. Capture was not stopped.") from error
        routing = route.recovered_message
        if cleanup:
            try:
                from .components import stop
                stop(self.profile, self.os)
                self.os.stop(self.profile)
            except (TapError, OSError) as error:
                raise TapError(f"{failure}; {routing}; startup cleanup FAILED: {error}") from error
            routing += "; failed startup job and autoload removed"
        raise TapError(f"{failure}; {routing}")

    def install(self, *, repair=False):
        self.routing  # Reject unsupported mode before any service/file mutation.
        if repair:
            # Preserve the legacy recovery contract: an owned installation can
            # always be reconciled with `tap install`. Put networking back on
            # its direct route before replacing jobs, then rebuild only the
            # runtime projection. Profile data and consumer progress stay put.
            self.routing.restore()
            from .components import stop
            stop(self.profile, self.os)
            self.os.stop(self.profile)
        self.os.backend_version(self.profile)
        if self.os.port_open(self.profile):
            raise TapError("Port is occupied; install will not replace its owner")
        self.profile.save()
        try:
            self.os.start(self.profile)
            from .components import start
            start(self.profile, self.os)
        except (TapError, OSError) as error:
            self.recover(f"Installation failed: {error}", cleanup=isinstance(error, StartupError))
        verb = "Repaired" if repair else "Installed"
        return f"{verb} profile service; use on to verify traffic"

    def on(self):
        route = self.routing
        try:
            self.os.backend_version(self.profile)
            self.os.start(self.profile)
            from .components import start
            start(self.profile, self.os)
        except (TapError, OSError) as error:
            # A saved snapshot means routing may already be armed after a crash.
            if route.recovery_pending() or isinstance(error, StartupError):
                self.recover(f"Capture startup failed: {error}", cleanup=isinstance(error, StartupError))
            raise TapError(f"Capture startup failed: {error}; proxy settings were not changed") from error
        try:
            route.enable()
        except (TapError, OSError) as error:
            self.recover(str(error))
        # Routing is now armed and locally verified: our listener is up (start()
        # waited for it) and the proxy settings point at it (enable() verified).
        # Whether an external host answers *through* the proxy is a diagnostic,
        # never a reason to tear down working routing — a bad or offline network
        # must not change tap's state. A failed probe only downgrades the report.
        try:
            responded = route.probe()
        except (TapError, OSError):
            responded = False
        return route.on_message() if responded else route.degraded_message()

    def off(self):
        route = self.routing
        route.restore()  # exception prevents stop
        from .components import stop
        stop(self.profile, self.os)
        self.os.stop(self.profile)
        # Routing is already restored (new connections go direct); keep the port
        # answering as a plain CONNECT tunnel for a bounded window so clients that
        # still hold keep-alive sockets / cached proxy config migrate without
        # errors instead of hitting a closed port (#176). Bounded and in-process,
        # so it cannot outlive off and block a later on (occupied-port refusal).
        seconds = off_drain_seconds()
        message = route.off_message
        if self.os.drain(self.profile, seconds):
            message += f"; drained live proxy clients on 127.0.0.1:{self.profile.port} for {seconds}s"
        return message
