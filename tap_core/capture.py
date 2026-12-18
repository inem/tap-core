"""Profile-scoped extraction of TAP capture: stream selectively, write off-hook.

No readers, site declarations, global paths or consumer offset mutations.
Loaded by mitmdump with explicit TAP_CORE_DATA and TAP_CORE_STATE directories.
Optional TAP_CORE_CAPTURE JSON supplies profile storage limits (#8).
The retention allowlists may later be replaced at runtime from
TAP_CORE_STATE/capture-policy.json (#247); see PolicyWatcher.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import queue
import threading
import time
import uuid

# mitmproxy loads this file by absolute path outside the tap_core package.
# Load the adjacent stdlib-only contract without relying on cwd or PYTHONPATH.
import runpy
MAX_RECORD_BYTES = runpy.run_path(str(Path(__file__).with_name("records.py")))["MAX_RECORD_BYTES"]
_live = runpy.run_path(str(Path(__file__).with_name("live_capture.py")))

# Defaults match previously hardcoded writer/backend bounds.
# Distinct owners: backend stream cutoff ≠ retained body ≠ queue ≠ disk rolls.
# max_body_bytes default leaves room for request+response under journal MAX_RECORD_BYTES.
DEFAULT_CAPTURE = {
    "version": 1,
    "stream_large_bodies": 4 * 1024 * 1024,
    "segment_bytes": 128 * 1024 * 1024,
    "keep_rolls": 3,
    "queue_slots": 64,
    "queue_bytes": 16 * 1024 * 1024,
    "max_body_bytes": 12 * 1024 * 1024,
}

# Backward-compatible aliases used by older tests/docs.
MAX_BYTES = DEFAULT_CAPTURE["segment_bytes"]
KEEP_ROLLS = DEFAULT_CAPTURE["keep_rolls"]
QUEUE_BYTES = DEFAULT_CAPTURE["queue_bytes"]
_DECISION = "_tap_body_decision"
_BINARY = "_tap_body_binary"

# Response bodies whose media type we normally drop (e.g. protobuf/Connect) but
# which carry small, useful payloads someone wants readable from the stream
# (#171). Retained as base64 with body_encoding="base64". The core ships no
# vendor paths: the allowlist comes from profile capture.binary_paths (flows to
# the proxy via TAP_CORE_CAPTURE) or, for debugging, TAP_CAPTURE_BINARY_PATHS
# (comma-separated URL substrings, overrides the profile). The match is a plain
# substring of the request URL.
def binary_retain_patterns(limits):
    raw = os.environ.get("TAP_CAPTURE_BINARY_PATHS")
    if raw is not None:
        return tuple(p for p in (s.strip() for s in raw.split(",")) if p)
    return tuple((limits or {}).get("binary_paths") or ())


def request_body_retain_patterns(limits):
    raw = os.environ.get("TAP_CAPTURE_REQUEST_BODY_PATHS")
    if raw is not None:
        return tuple(p for p in (s.strip() for s in raw.split(",")) if p)
    return tuple((limits or {}).get("request_body_paths") or ())


def exclude_body_patterns(limits):
    """URL substrings whose response bodies are never retained (record stays).

    From profile capture.exclude_body_paths. Meant for repeated or telemetry
    bodies no consumer reads (for example an identical model catalog fetched
    dozens of times an hour). The record line is still written, with
    body_reason "excluded", so the exchange itself stays observable.
    """
    return tuple((limits or {}).get("exclude_body_paths") or ())


# Flow metadata key through which another addon in the same mitmdump marks an
# exchange whose body must not be retained (value "exclude"). Set it in a
# responseheaders hook; it is read in response.
BODY_POLICY_KEY = "tap.capture.body"


def body_excluded(flow):
    metadata = getattr(flow, "metadata", None)
    return isinstance(metadata, dict) and metadata.get(BODY_POLICY_KEY) == "exclude"


def wants_binary(url, patterns):
    return any(pattern in url for pattern in patterns)


def mitm_size(nbytes):
    """Format bytes for mitmproxy --set size options (k/m/b)."""
    if type(nbytes) is not int or nbytes < 1:
        raise ValueError("size must be a positive int")
    if nbytes % (1024 * 1024) == 0:
        return f"{nbytes // (1024 * 1024)}m"
    if nbytes % 1024 == 0:
        return f"{nbytes // 1024}k"
    return f"{nbytes}b"


def capture_limits(value=None):
    """Validate profile capture limits; None → defaults.

    `binary_paths` is optional (default empty): URL substrings whose binary
    (non-JSON/text) response bodies are retained as base64 (#171). Optional so
    existing profiles keep validating unchanged. `exclude_body_paths` (default
    empty) names URL substrings whose response bodies are not retained at all.
    """
    if value is None:
        return dict(DEFAULT_CAPTURE, binary_paths=(), request_body_paths=(), live_routes=(),
                    exclude_body_paths=())
    if type(value) is not dict or value.get("version") != 1:
        raise ValueError("capture limits require version 1 object")
    required = set(DEFAULT_CAPTURE)
    optional = {"binary_paths", "request_body_paths", "live_routes", "exclude_body_paths"}
    if not required <= set(value) or not set(value) <= required | optional:
        raise ValueError("capture limits keys must be exactly: " + ", ".join(sorted(required))
                         + " (optional: " + ", ".join(sorted(optional)) + ")")
    for name in ("stream_large_bodies", "segment_bytes", "queue_slots", "queue_bytes", "max_body_bytes"):
        number = value[name]
        if type(number) is not int or number < 1:
            raise ValueError(f"capture.{name} must be a positive int")
    if type(value["keep_rolls"]) is not int or value["keep_rolls"] < 0:
        raise ValueError("capture.keep_rolls must be a nonnegative int")
    binary_paths = value.get("binary_paths", [])
    # Accept tuple too: capture_limits output must stay re-validatable
    # (write_plist re-validates the already-validated profile capture).
    if not isinstance(binary_paths, (list, tuple)) or len(binary_paths) > 64 \
            or any(type(p) is not str or not p.strip() or len(p) > 512 for p in binary_paths):
        raise ValueError("capture.binary_paths must be a list of up to 64 non-empty URL substrings")
    request_body_paths = value.get("request_body_paths", [])
    if not isinstance(request_body_paths, (list, tuple)) or len(request_body_paths) > 64 \
            or any(type(p) is not str or not p.strip() or len(p) > 512
                   for p in request_body_paths):
        raise ValueError(
            "capture.request_body_paths must be a list of up to 64 non-empty URL substrings")
    exclude_body_paths = value.get("exclude_body_paths", [])
    if not isinstance(exclude_body_paths, (list, tuple)) or len(exclude_body_paths) > 64 \
            or any(type(p) is not str or not p.strip() or len(p) > 512
                   for p in exclude_body_paths):
        raise ValueError(
            "capture.exclude_body_paths must be a list of up to 64 non-empty URL substrings")
    if value["stream_large_bodies"] > 64 * 1024 * 1024:
        raise ValueError("capture.stream_large_bodies exceeds supported maximum (64 MiB)")
    if value["segment_bytes"] > 512 * 1024 * 1024:
        raise ValueError("capture.segment_bytes exceeds supported maximum (512 MiB)")
    if value["queue_bytes"] > 256 * 1024 * 1024:
        raise ValueError("capture.queue_bytes exceeds supported maximum (256 MiB)")
    if value["queue_slots"] > 4096:
        raise ValueError("capture.queue_slots exceeds supported maximum (4096)")
    if value["max_body_bytes"] > value["queue_bytes"]:
        raise ValueError("capture.max_body_bytes must not exceed queue_bytes")
    if value["max_body_bytes"] > 12 * 1024 * 1024:
        raise ValueError("capture.max_body_bytes exceeds supported maximum (12 MiB)")
    if 2 * value["max_body_bytes"] + 1024 * 1024 > MAX_RECORD_BYTES:
        raise ValueError("capture.max_body_bytes cannot fit request+response under journal record limit")
    return dict(value,
                live_routes=tuple(_live['validate_routes'](value.get('live_routes', []))),
                binary_paths=tuple(p.strip() for p in binary_paths),
                request_body_paths=tuple(p.strip() for p in request_body_paths),
                exclude_body_paths=tuple(p.strip() for p in exclude_body_paths))


def limits_from_env():
    raw = os.environ.get("TAP_CORE_CAPTURE")
    if not raw:
        return capture_limits()
    try:
        return capture_limits(json.loads(raw))
    except (ValueError, json.JSONDecodeError) as error:
        raise SystemExit(f"tap-core: invalid TAP_CORE_CAPTURE: {error}") from error


# Retention policy reload (#247). Only the URL allowlists that choose which
# bodies are kept may change while the proxy runs. Size bounds, queue, segment
# rolls, routing, ports and passthrough stay restart-only: they shape the
# backend argv or the writer, and changing them in place has no single owner.
RELOADABLE_KEYS = ("binary_paths", "request_body_paths", "exclude_body_paths")
POLICY_FILE = "capture-policy.json"
POLICY_EVENTS = "capture-policy.jsonl"
POLICY_VERSION = 1
POLICY_MAX_BYTES = 256 * 1024


def retention_policy(limits):
    return {key: list((limits or {}).get(key) or ()) for key in RELOADABLE_KEYS}


def policy_revision(limits):
    """Content address of the retention allowlists (order-sensitive, as matched)."""
    canonical = json.dumps(retention_policy(limits), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def policy_document(limits):
    """The versioned handoff written by `tap capture reload`."""
    return {"version": POLICY_VERSION, "revision": policy_revision(limits),
            **retention_policy(limits)}


def apply_policy_document(document, base):
    """Validate a reload document over `base` limits and return new limits.

    Raises ValueError for any invalid document; `base` is never mutated, so a
    rejected reload leaves the running policy exactly as it was.
    """
    expected = {"version", "revision", *RELOADABLE_KEYS}
    if type(document) is not dict or document.get("version") != POLICY_VERSION:
        raise ValueError("capture policy requires a version 1 object")
    if set(document) != expected:
        extra = sorted(set(document) - expected)
        if extra:
            raise ValueError("capture policy reload accepts only " + ", ".join(RELOADABLE_KEYS)
                             + "; restart-only keys: " + ", ".join(extra))
        raise ValueError("capture policy requires keys: " + ", ".join(sorted(expected)))
    if type(document["revision"]) is not str:
        raise ValueError("capture policy revision must be a string")
    merged = dict(base)
    for key in RELOADABLE_KEYS:
        merged[key] = document[key]
    result = capture_limits(merged)
    if document["revision"] != policy_revision(result):
        raise ValueError("capture policy revision does not match its content")
    return result


class PolicyWatcher:
    """Swap Capture.limits when TAP_CORE_STATE/capture-policy.json changes.

    The CLI validates and writes the file atomically; the proxy re-validates it
    with the same validator. Replacing `Capture.limits` is a single reference
    assignment, and each hook reads that reference once, so a flow never sees a
    half-applied policy. Every applied or rejected document is appended to
    TAP_CORE_DATA/capture-policy.jsonl and logged to capture.log, and the
    current state is published in the writer health record (capture.json).
    """

    def __init__(self, capture, state, data, interval=0.5):
        self.capture = capture
        self.path = Path(state) / POLICY_FILE
        self.events = Path(data) / POLICY_EVENTS
        self.interval = interval
        self.seen = None
        self.status = None
        self.stopping = threading.Event()
        self.thread = None

    def publish(self, status):
        self.status = status
        writer = self.capture.writer
        if writer is not None:
            writer.policy_status = status

    def event(self, kind, **fields):
        record = {"event": "capture.policy." + kind, "ts": time.time(), "pid": os.getpid(), **fields}
        try:
            with self.events.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as error:
            print(f"[tap] cannot record capture policy event: {error}", flush=True)

    def started(self):
        limits = self.capture.limits
        revision = policy_revision(limits)
        self.publish({"revision": revision, "source": "startup", "applied_at": time.time(),
                      **{key: len(limits.get(key) or ()) for key in RELOADABLE_KEYS},
                      "error": None, "rejected_revision": None})
        self.event("applied", source="startup", revision=revision, **retention_policy(limits))

    def signature(self):
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            return None
        return (stat.st_ino, stat.st_mtime_ns, stat.st_size)

    def check(self):
        """Apply a changed policy file once. True applied, False rejected, None no-op."""
        signature = self.signature()
        if signature is None or signature == self.seen:
            return None
        current = self.capture.limits
        revision = None
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as error:
            # Transient: leave `seen` unchanged so the next poll retries.
            print(f"[tap] cannot read capture policy: {error}", flush=True)
            return None
        self.seen = signature
        try:
            if len(raw) > POLICY_MAX_BYTES:
                raise ValueError("capture policy file exceeds 256 KiB")
            document = json.loads(raw)
            if type(document) is dict and type(document.get("revision")) is str:
                revision = document["revision"][:64]
            updated = apply_policy_document(document, current)
        except ValueError as error:
            message = f"capture policy rejected; keeping revision {policy_revision(current)}: {error}"
            print(f"[tap] {message}", flush=True)
            self.publish(dict(self.status or {}, error=message, rejected_revision=revision))
            self.event("rejected", revision=revision, kept=policy_revision(current), error=str(error))
            return False
        before, after = retention_policy(current), retention_policy(updated)
        changes = {key: {"added": [p for p in after[key] if p not in before[key]],
                         "removed": [p for p in before[key] if p not in after[key]]}
                   for key in RELOADABLE_KEYS}
        # Atomic swap: hooks read this reference once per flow.
        self.capture.limits = updated
        self.publish({"revision": revision, "source": "reload", "applied_at": time.time(),
                      **{key: len(after[key]) for key in RELOADABLE_KEYS},
                      "error": None, "rejected_revision": None})
        summary = " ".join(f"{key}={len(after[key])}(+{len(changes[key]['added'])}"
                           f"/-{len(changes[key]['removed'])})" for key in RELOADABLE_KEYS)
        print(f"[tap] capture policy applied revision={revision} previous="
              f"{policy_revision(current)} {summary}", flush=True)
        self.event("applied", source="reload", revision=revision,
                   previous=policy_revision(current), changes=changes, **after)
        return True

    def run(self):
        while not self.stopping.wait(self.interval):
            try:
                self.check()
            except Exception as error:  # never let the watcher die silently
                print(f"[tap] capture policy watcher error: {error}", flush=True)

    def start(self):
        self.started()
        # A KeepAlive restart after a reload keeps the reloaded policy; `tap on`
        # removes the file so the profile is authoritative again.
        self.check()
        self.thread = threading.Thread(target=self.run, daemon=True, name="tap-policy")
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(timeout=2)


class Writer:
    def __init__(self, data, state, max_bytes=None, keep_rolls=None, *,
                 queue_slots=None, queue_bytes=None, limits=None):
        limits = dict(limits or capture_limits())
        if max_bytes is not None:
            limits["segment_bytes"] = max_bytes
        if keep_rolls is not None:
            limits["keep_rolls"] = keep_rolls
        if queue_slots is not None:
            limits["queue_slots"] = queue_slots
        if queue_bytes is not None:
            limits["queue_bytes"] = queue_bytes
        limits = capture_limits(limits)
        self.limits = limits
        self.stream = Path(data) / "stream.jsonl"
        self.health = Path(state) / "capture.json"
        self.max_bytes = limits["segment_bytes"]
        self.keep_rolls = limits["keep_rolls"]
        self.queue_bytes_limit = limits["queue_bytes"]
        self.queue = queue.Queue(maxsize=limits["queue_slots"])
        self.lock = threading.Lock()
        self.queued_bytes = self.dropped = self.written = self.errors = 0
        self.last_error = None
        self.policy_status = None
        self.closed = False
        self.stopping = threading.Event()
        self.abandon = threading.Event()
        # A failed append must be rolled back before another record can follow it.
        self.rollback_offset = None
        self.thread = threading.Thread(target=self.run, daemon=True, name="tap-writer")
        self.thread.start()

    def submit(self, record):
        # Conservative estimate without JSON serialization or encoding in hooks.
        size = sum(len(value) * 6 if isinstance(value, str) else 64 for value in record.values()) + 1024
        with self.lock:
            if self.closed or self.stopping.is_set() or self.queued_bytes + size > self.queue_bytes_limit:
                self.dropped += 1
                return
            try:
                self.queue.put_nowait((record, size))
                self.queued_bytes += size
            except queue.Full:
                self.dropped += 1

    def error(self, message, dropped=0):
        with self.lock:
            self.errors += 1
            self.last_error = message
            self.dropped += dropped
        print(f"[tap] {message}", flush=True)

    def metrics(self):
        with self.lock:
            values = {"pid": os.getpid(), "updated_at": time.time(), "writer_alive": not self.closed,
                      "written": self.written, "dropped": self.dropped, "write_errors": self.errors,
                      "last_error": self.last_error, "queued_bytes": self.queued_bytes}
            if self.policy_status is not None:
                values["policy"] = dict(self.policy_status)
        temporary = self.health.with_suffix(".tmp")
        temporary.write_text(json.dumps(values) + "\n")
        temporary.replace(self.health)

    def report(self):
        try:
            self.metrics()
        except Exception as error:
            # An unavailable health directory must not kill the capture worker.
            # The log remains the fallback until the next successful heartbeat.
            self.error(f"cannot report writer health: {error}")

    def archives(self):
        archives = [path for path in self.stream.parent.glob("stream.jsonl.*")
                    if path.name.removeprefix("stream.jsonl.").isdigit()]
        archives.sort(key=lambda path: int(path.name.removeprefix("stream.jsonl.")))
        return archives

    def prune(self):
        archives = self.archives()
        for old in archives[:-self.keep_rolls] if self.keep_rolls else archives:
            old.unlink()

    def roll(self):
        stamp = time.time_ns()
        archives = self.archives()
        if archives:
            # A clock adjustment must not make the newest archive the first
            # retention victim. Numeric archive names remain monotonically newer.
            stamp = max(stamp, int(archives[-1].name.removeprefix("stream.jsonl.")) + 1)
        archive = self.stream.with_name(self.stream.name + f".{stamp}")
        while archive.exists():
            stamp += 1
            archive = self.stream.with_name(self.stream.name + f".{stamp}")
        self.stream.rename(archive)
        self.prune()

    def open_stream(self):
        # Retry retention even after a restart between rename and pruning. Do not
        # keep accepting disk growth if removal of an old archive keeps failing.
        self.prune()
        handle = self.stream.open("a+b", buffering=0)
        try:
            if self.rollback_offset is not None:
                handle.truncate(self.rollback_offset)
                self.rollback_offset = None
            end = handle.seek(0, os.SEEK_END)
            position = end
            boundary = 0
            # Only the unfinished final line is repaired. Bounded chunks avoid
            # loading the journal or a potentially large damaged tail in memory.
            while position:
                start = max(0, position - 65536)
                handle.seek(start)
                block = handle.read(position - start)
                if len(block) != position - start:
                    raise OSError("short read while checking capture tail")
                newline = block.rfind(b"\n")
                if newline >= 0:
                    boundary = start + newline + 1
                    break
                position = start
            if boundary != end:
                handle.truncate(boundary)
                self.error(f"discarded {end - boundary} bytes of unfinished capture tail", dropped=1)
            handle.seek(0, os.SEEK_END)
            return handle
        except Exception:
            self.close_handle(handle)
            raise

    def close_handle(self, handle):
        if handle is not None:
            try:
                handle.close()
            except Exception as error:
                self.error(f"capture file close failed: {error}")

    def write(self, handle, line):
        self.rollback_offset = handle.seek(0, os.SEEK_END)
        try:
            remaining = memoryview(line)
            while remaining:
                count = handle.write(remaining)
                if count is None or count <= 0:
                    raise OSError("capture write made no progress")
                remaining = remaining[count:]
        except Exception:
            # Unbuffered I/O avoids a close() retry flushing a broken text buffer.
            # Keep the offset if truncate fails; every future open retries it.
            try:
                handle.truncate(self.rollback_offset)
                self.rollback_offset = None
            except OSError:
                pass
            raise
        self.rollback_offset = None
        with self.lock:
            self.written += 1

    def discard_pending(self):
        while True:
            try:
                _, size = self.queue.get_nowait()
            except queue.Empty:
                return
            with self.lock:
                self.queued_bytes -= size
                self.dropped += 1
            self.queue.task_done()

    def run(self):
        handle = None
        try:
            # Repair an existing tail even if no new traffic arrives. A missing
            # data directory is reported per submitted record, as before.
            if self.stream.exists():
                try:
                    handle = self.open_stream()
                except Exception as error:
                    self.error(f"capture recovery failed: {error}")
            else:
                try:
                    self.prune()
                except Exception as error:
                    self.error(f"capture retention failed: {error}")
            self.report()
            while not self.abandon.is_set():
                if self.stopping.is_set() and self.queue.empty():
                    break
                try:
                    record, size = self.queue.get(timeout=0.5)
                except queue.Empty:
                    self.report()
                    continue
                try:
                    if self.abandon.is_set():
                        with self.lock:
                            self.dropped += 1
                        continue
                    line = encode_record(fit_record(record))
                    if len(line) > MAX_RECORD_BYTES:
                        self.error("capture record exceeds journal reader limit", dropped=1)
                        continue
                    if handle is None:
                        handle = self.open_stream()
                    end = handle.seek(0, os.SEEK_END)
                    if end and end + len(line) > self.max_bytes:
                        self.close_handle(handle)
                        handle = None
                        self.roll()
                        handle = self.open_stream()
                    self.write(handle, line)
                except Exception as error:
                    self.error(f"capture write failed: {error}", dropped=1)
                    self.close_handle(handle)
                    handle = None
                finally:
                    with self.lock:
                        self.queued_bytes -= size
                    self.queue.task_done()
                self.report()
        except Exception as error:
            self.error(f"writer stopped: {error}")
        finally:
            with self.lock:
                self.stopping.set()
            self.discard_pending()
            self.close_handle(handle)
            with self.lock:
                self.closed = True
            self.report()

    def close(self, timeout=10):
        # No sentinel insertion: a full queue or blocked filesystem must not
        # prevent shutdown from returning within its drain budget.
        with self.lock:
            self.stopping.set()
        self.thread.join(timeout=timeout)
        if self.thread.is_alive():
            self.abandon.set()
            self.discard_pending()
            self.error("writer did not drain within shutdown timeout")


def wants_body(ctype):
    ctype = ctype.lower()
    return "event-stream" not in ctype and ("json" in ctype or ctype.startswith("text/"))


def size_hint(response):
    try:
        declared = int(response.headers.get("content-length") or -1)
    except ValueError:
        declared = -1
    if declared > 0:
        return declared
    raw = getattr(response, "raw_content", None)
    if raw is not None:
        return len(raw)
    return 0


def decide_body(response, max_body_bytes):
    """Choose whether to retain a response body before decoding/accumulation.

    Missing Content-Length alone does not force streaming: small chunked bodies
    stay bufferable; mitmproxy stream_large_bodies bounds large unknown lengths.
    """
    ctype = response.headers.get("content-type", "")
    hint = size_hint(response)
    if not wants_body(ctype):
        return False, "media_type", True, hint
    if response.stream:
        return False, "streamed", False, hint
    try:
        declared = int(response.headers.get("content-length") or -1)
    except ValueError:
        declared = -1
    if declared > max_body_bytes:
        return False, "oversize", True, declared
    raw = getattr(response, "raw_content", None)
    if raw is not None and len(raw) > max_body_bytes:
        return False, "oversize", False, len(raw)
    if declared > 0:
        size = declared
    elif raw is not None:
        size = len(raw)
    else:
        size = 0
    return True, "retained", False, size


def encode_record(record):
    return (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")


def utf8_len(text):
    """Byte length of `text` as UTF-8, or None when it is not valid UTF-8.

    mitmproxy's get_text(strict=False) surrogate-escapes undecodable body bytes,
    producing lone surrogates that a strict encode rejects. Such a body is not
    text and must not be stored as UTF-8 JSON, so callers drop it as
    "undecodable" rather than let the encode raise and lose the whole flow (#182).
    """
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return None


def fit_record(record):
    """Omit bodies until the serialized line fits the journal reader limit."""
    line = encode_record(record)
    if len(line) <= MAX_RECORD_BYTES:
        return record
    record = dict(record)
    if record.get("req_body_kept"):
        record.pop("req_body", None)
        record["req_body_kept"] = False
        record["req_body_reason"] = "oversize_decoded"
        line = encode_record(record)
        if len(line) <= MAX_RECORD_BYTES:
            return record
    if record.get("body_kept"):
        record.pop("body", None)
        record["body_kept"] = False
        record["body_reason"] = "oversize_decoded"
        record["req_body_kept"] = False
        record["req_body_reason"] = "response_not_retained"
        record.pop("req_body", None)
    return record


class Capture:
    def __init__(self, writer=None, limits=None):
        self.writer = writer
        self.limits = limits
        self.live = None
        self.policy = None

    def load(self, loader):
        # Fail closed rather than falling back to the existing user's journal.
        if self.limits is None:
            self.limits = limits_from_env()
        if self.writer is None:
            self.writer = Writer(os.environ["TAP_CORE_DATA"], os.environ["TAP_CORE_STATE"],
                                 limits=self.limits)
        if self.limits.get('live_routes'):
            root = Path(os.environ['TAP_CORE_PROFILE'])
            profile = json.loads((root / 'profile.json').read_text())
            bridge = profile.get('bridge') or {}
            publisher = _live['Publisher'](root, bridge['hub_port'])
            self.live = _live['Observer'](publisher, self.limits['live_routes'])
        if self.policy is None:
            self.policy = PolicyWatcher(self, os.environ["TAP_CORE_STATE"], os.environ["TAP_CORE_DATA"])
            self.policy.start()

    def request(self, flow):
        if self.live:
            self.live.request(flow)

    def error(self, flow):
        if self.live:
            self.live.error(flow)

    def websocket_start(self, flow):
        if self.live:
            self.live.websocket_start(flow)

    def websocket_message(self, flow):
        if self.live:
            self.live.websocket_message(flow)

    def websocket_end(self, flow):
        if self.live:
            self.live.websocket_end(flow)

    def responseheaders(self, flow):
        response = flow.response
        if response is None:
            return
        limits = self.limits or limits_from_env()
        keep, reason, force_stream, size = decide_body(response, limits["max_body_bytes"])
        # Allowlisted binary bodies (#171): keep them bufferable (do not stream)
        # so response() can retain the raw bytes as base64.
        binary = (not keep and reason == "media_type" and 0 <= size <= limits["max_body_bytes"]
                  and wants_binary(flow.request.url, binary_retain_patterns(limits)))
        # Profile exclusion: a body that would otherwise be retained (as text or
        # allowlisted base64) is streamed through unread. Other omission reasons
        # (media type, oversize) keep their more specific reason.
        if (keep or binary) and wants_binary(flow.request.url, exclude_body_patterns(limits)):
            keep, binary, reason, force_stream = False, False, "excluded", True
        setattr(response, _BINARY, binary)
        setattr(response, _DECISION, {"keep": keep, "reason": reason,
                                      "force_stream": force_stream, "size": size})
        if not keep and (force_stream or reason == "media_type") and not binary:
            response.stream = True
        if self.live:
            self.live.responseheaders(flow)

    def response(self, flow):
        response = flow.response
        if response is None:
            return
        limits = self.limits
        if limits is None and self.writer is not None:
            limits = getattr(self.writer, "limits", None)
        if limits is None:
            limits = limits_from_env()
        prior = getattr(response, _DECISION, None)
        keep, reason, _force_stream, size = decide_body(response, limits["max_body_bytes"])
        streamed = bool(response.stream)
        # Prefer the header-time capture decision when we ourselves forced streaming
        # (oversize/media_type); otherwise backend streaming would look like "streamed"
        # with size 0 and lose the known Content-Length / reason.
        if prior and prior.get("force_stream") and prior["reason"] in (
                "oversize", "media_type", "unbounded", "excluded"):
            keep, reason, size = False, prior["reason"], prior["size"]
        elif prior and size <= 0 < prior["size"]:
            size = prior["size"]
        binary = getattr(response, _BINARY, False)
        # Another addon (tap-traffic radar: nobody subscribes to this exchange)
        # may decide, by response-header time, that this body is not retained.
        # The record line is still written: its url/ts/status are observations
        # in their own right (e.g. capture-silence baselines). More specific
        # omission reasons (media type, oversize) keep their reason; a
        # body-eligible response the other addon streamed reports "excluded".
        if body_excluded(flow) and (reason in ("retained", "streamed")
                                    or (binary and reason == "media_type")):
            keep, binary, reason = False, False, "excluded"
        if streamed and reason == "retained":
            keep, reason = False, "streamed"
        body = None
        body_encoding = None
        if binary and not streamed and reason == "media_type":
            # Allowlisted binary body (#171): retain raw bytes as base64 rather
            # than dropping on media type. get_content decodes content-encoding.
            getter = getattr(response, "get_content", None)
            raw = getter(strict=False) if getter else getattr(response, "raw_content", None)
            if raw is None:
                keep, reason = False, "unavailable"
            elif len(raw) > limits["max_body_bytes"]:
                keep, reason, size = False, "oversize", len(raw)
            else:
                # body_reason stays "retained" (validator contract); body_encoding
                # carries that the text is base64-encoded raw bytes, not UTF-8.
                body = base64.b64encode(raw).decode("ascii")
                body_encoding, keep, reason, size = "base64", True, "retained", len(raw)
        elif keep:
            body = response.get_text(strict=False)
            if body is None:
                keep, reason = False, "unavailable"
            else:
                encoded = utf8_len(body)
                if encoded is None:
                    keep, reason, body = False, "undecodable", None
                elif encoded > limits["max_body_bytes"]:
                    keep, reason, body = False, "oversize_decoded", None
                    size = encoded
                elif size <= 0:
                    size = encoded
        record = {"record_version": 1, "record_id": str(uuid.uuid4()),
                  "ts": time.time(), "method": flow.request.method, "url": flow.request.url,
                  "status": response.status_code, "ctype": response.headers.get("content-type", ""),
                  "size": max(0, size), "body_kept": keep, "body_reason": reason, "streamed": streamed,
                  "req_body_kept": False, "req_body_reason": "response_not_retained",
                  "ua": flow.request.headers.get("user-agent", "")}
        if body_encoding:
            record["body_encoding"] = body_encoding
        if keep:
            record["body"] = body
        retain_request = (keep and not body_encoding) or wants_binary(
            flow.request.url, request_body_retain_patterns(limits))
        if retain_request:
            request_streamed = bool(getattr(flow.request, "stream", False))
            request_body = None if request_streamed else flow.request.get_text(strict=False)
            request_kept = request_body is not None
            request_reason = ("streamed" if request_streamed else
                              "retained" if request_kept else "unavailable")
            if request_kept:
                request_encoded = utf8_len(request_body)
                if request_encoded is None:
                    request_kept, request_reason, request_body = False, "undecodable", None
                elif request_encoded > limits["max_body_bytes"]:
                    request_kept, request_reason, request_body = False, "oversize_decoded", None
            record["req_body_kept"] = request_kept
            record["req_body_reason"] = request_reason
            if request_kept:
                record["req_body"] = request_body
        elif keep:
            # A binary response is retained as base64, but request bytes are not
            # decoded unless their URL was explicitly allowlisted.
            record["req_body_reason"] = "unavailable"
        self.writer.submit(record)

    def done(self):
        if self.policy:
            self.policy.stop()
        if self.live:
            self.live.publisher.close()
        if self.writer:
            self.writer.close()


addons = [Capture()]
