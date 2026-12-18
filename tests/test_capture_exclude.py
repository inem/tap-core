"""Profile capture.exclude_body_paths: keep the record line, drop the body."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tap_core.capture import (BODY_POLICY_KEY, Capture, PolicyWatcher, POLICY_FILE, RELOADABLE_KEYS,
                              apply_policy_document, capture_limits, exclude_body_patterns,
                              policy_document)
from tap_core.records import RecordError, decode_record, validate_record

MODELS = "https://chatgpt.com/backend-api/codex/models?client_version=1.2.3"
CONVERSATION = "https://chatgpt.com/backend-api/conversation/11111111-1111-4111-8111-111111111111"
PROTO = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
BODY = b'{"models": [' + b'{"slug": "m"},' * 64 + b'{}]}'


def _flow(url, ctype, raw, method="GET", request_text='{"q": 1}', content_length=True):
    headers = {"content-type": ctype}
    if content_length:
        headers["content-length"] = str(len(raw))

    def get_text(**_kw):
        assert not response.stream, "an excluded body must never be decoded"
        return raw.decode("utf-8", "replace")

    response = SimpleNamespace(
        status_code=200, headers=headers, stream=False, raw_content=raw,
        get_content=lambda strict=True: raw, get_text=get_text)
    request = SimpleNamespace(method=method, url=url, headers={"user-agent": "ua"},
                              stream=False, get_text=lambda **kw: request_text)
    return SimpleNamespace(request=request, response=response, metadata={})


def _limits(**overrides):
    limits = capture_limits()
    for key, value in overrides.items():
        limits[key] = tuple(value)
    return capture_limits(limits)


class ExcludeBodyTests(unittest.TestCase):
    def run_flow(self, flow, limits):
        records = []
        capture = Capture(SimpleNamespace(submit=records.append), limits=limits)
        capture.responseheaders(flow)
        if flow.response.stream:
            # The backend no longer buffers a streamed body.
            flow.response.raw_content = None
        capture.response(flow)
        self.assertEqual(len(records), 1)
        return records[0]

    def test_excluded_json_keeps_record_without_body(self):
        flow = _flow(MODELS, "application/json", BODY)
        record = self.run_flow(flow, _limits(exclude_body_paths=["chatgpt.com/backend-api/codex/models"]))
        self.assertTrue(flow.response.stream)  # streamed through, never buffered
        self.assertEqual(record["url"], MODELS)
        self.assertEqual(record["status"], 200)
        self.assertEqual(record["method"], "GET")
        self.assertFalse(record["body_kept"])
        self.assertEqual(record["body_reason"], "excluded")
        self.assertTrue(record["streamed"])
        self.assertEqual(record["size"], len(BODY))  # Content-Length hint survives
        self.assertNotIn("body", record)
        self.assertFalse(record["req_body_kept"])
        self.assertEqual(record["req_body_reason"], "response_not_retained")
        self.assertNotIn("req_body", record)
        validate_record(record, allow_legacy=False)
        line = (json.dumps(record) + "\n").encode()
        self.assertLess(len(line), 1024)

    def test_unmatched_url_is_retained_as_before(self):
        flow = _flow(CONVERSATION, "application/json", BODY)
        record = self.run_flow(flow, _limits(exclude_body_paths=["chatgpt.com/backend-api/codex/models"]))
        self.assertFalse(flow.response.stream)
        self.assertTrue(record["body_kept"])
        self.assertEqual(record["body_reason"], "retained")
        self.assertEqual(record["body"], BODY.decode())
        validate_record(record, allow_legacy=False)

    def test_default_profile_excludes_nothing(self):
        self.assertEqual(exclude_body_patterns(capture_limits()), ())
        record = self.run_flow(_flow(MODELS, "application/json", BODY), capture_limits())
        self.assertEqual(record["body_reason"], "retained")

    def test_more_specific_omission_reasons_win(self):
        limits = _limits(exclude_body_paths=["chatgpt.com/"])
        record = self.run_flow(_flow("https://chatgpt.com/x.png", "image/png", b"\x89PNG"), limits)
        self.assertEqual(record["body_reason"], "media_type")
        validate_record(record, allow_legacy=False)

    def test_exclusion_overrides_binary_allowlist(self):
        limits = _limits(binary_paths=[PROTO], exclude_body_paths=["DashboardService/"])
        flow = _flow(PROTO, "application/proto", b"\x08\x01", method="POST")
        record = self.run_flow(flow, limits)
        self.assertEqual(record["body_reason"], "excluded")
        self.assertNotIn("body_encoding", record)
        validate_record(record, allow_legacy=False)

    def test_explicit_request_body_policy_still_applies(self):
        limits = _limits(request_body_paths=["/backend-api/ps/mcp"],
                         exclude_body_paths=["/backend-api/ps/mcp"])
        flow = _flow("https://chatgpt.com/backend-api/ps/mcp", "application/json", BODY,
                     method="POST", request_text='{"method": "tools/call"}')
        record = self.run_flow(flow, limits)
        self.assertEqual(record["body_reason"], "excluded")
        self.assertTrue(record["req_body_kept"])
        self.assertEqual(record["req_body"], '{"method": "tools/call"}')
        validate_record(record, allow_legacy=False)

    def test_chunked_excluded_body_reports_zero_size_hint(self):
        flow = _flow(MODELS, "application/json", BODY, content_length=False)
        record = self.run_flow(flow, _limits(exclude_body_paths=["codex/models"]))
        self.assertEqual(record["body_reason"], "excluded")
        self.assertGreaterEqual(record["size"], 0)
        validate_record(record, allow_legacy=False)


class BodyPolicyFlagTests(unittest.TestCase):
    """Another addon marks the flow after capture's responseheaders already ran."""

    def run_flagged(self, flow, stream_after_headers=False, limits=None):
        records = []
        capture = Capture(SimpleNamespace(submit=records.append), limits=limits or capture_limits())
        capture.responseheaders(flow)
        flow.metadata[BODY_POLICY_KEY] = "exclude"
        if stream_after_headers:
            flow.response.stream = True
            flow.response.raw_content = None
        capture.response(flow)
        self.assertEqual(len(records), 1)
        validate_record(records[0], allow_legacy=False)
        return records[0]

    def test_buffered_html_keeps_line_drops_body(self):
        page = b"<html><body>checkout</body></html>"
        flow = _flow("https://checkout.example/c/pay", "text/html; charset=utf-8", page)
        flow.response.get_text = lambda **kw: page.decode()
        record = self.run_flagged(flow)
        self.assertEqual(record["body_reason"], "excluded")
        self.assertFalse(record["body_kept"])
        self.assertNotIn("body", record)
        self.assertNotIn("req_body", record)
        self.assertEqual(record["url"], "https://checkout.example/c/pay")
        self.assertEqual(record["size"], len(page))

    def test_json_streamed_by_the_other_addon_is_excluded_not_streamed(self):
        record = self.run_flagged(_flow(MODELS, "application/json", BODY), stream_after_headers=True)
        self.assertEqual(record["body_reason"], "excluded")
        self.assertTrue(record["streamed"])

    def test_specific_reason_wins(self):
        record = self.run_flagged(_flow("https://x.example/a.png", "image/png", b"\x89PNG"))
        self.assertEqual(record["body_reason"], "media_type")

    def test_flag_overrides_binary_allowlist(self):
        flow = _flow(PROTO, "application/proto", b"\x08\x01", method="POST")
        record = self.run_flagged(flow, limits=_limits(binary_paths=[PROTO]))
        self.assertEqual(record["body_reason"], "excluded")
        self.assertNotIn("body_encoding", record)

    def test_other_metadata_values_are_ignored(self):
        records = []
        capture = Capture(SimpleNamespace(submit=records.append), limits=capture_limits())
        flow = _flow(CONVERSATION, "application/json", BODY)
        capture.responseheaders(flow)
        flow.metadata[BODY_POLICY_KEY] = "keep"
        capture.response(flow)
        self.assertEqual(records[0]["body_reason"], "retained")

    def test_flow_without_metadata_attribute(self):
        records = []
        capture = Capture(SimpleNamespace(submit=records.append), limits=capture_limits())
        flow = _flow(CONVERSATION, "application/json", BODY)
        del flow.metadata
        capture.responseheaders(flow)
        capture.response(flow)
        self.assertEqual(records[0]["body_reason"], "retained")


class ExcludeValidationTests(unittest.TestCase):
    def base(self):
        return {k: v for k, v in capture_limits().items()
                if k not in ("binary_paths", "request_body_paths", "live_routes", "exclude_body_paths")}

    def test_profile_key_is_optional_and_normalized(self):
        self.assertEqual(capture_limits(self.base())["exclude_body_paths"], ())
        limits = capture_limits({**self.base(), "exclude_body_paths": [" codex/models "]})
        self.assertEqual(limits["exclude_body_paths"], ("codex/models",))
        # Output stays re-validatable (write_plist re-validates).
        self.assertEqual(capture_limits(limits)["exclude_body_paths"], ("codex/models",))

    def test_bad_values_rejected(self):
        for bad in ("codex/models", [""], ["  "], [1], ["x" * 513], ["a"] * 65):
            with self.assertRaises(ValueError):
                capture_limits({**self.base(), "exclude_body_paths": bad})

    def test_validator_accepts_excluded_only_without_body(self):
        record = json.loads(Path(__file__).resolve().parents[1].joinpath(
            "fixtures/capture/v1.jsonl").read_text().splitlines()[3])
        record.update(body_reason="excluded", streamed=True)
        validate_record(record, allow_legacy=False)
        with self.assertRaises(RecordError):
            validate_record(dict(record, body="x"), allow_legacy=False)
        with self.assertRaises(RecordError):
            validate_record(dict(record, body_kept=True, body="x"), allow_legacy=False)
        decode_record(json.dumps(record))


class ExcludeReloadTests(unittest.TestCase):
    def test_reloadable_and_part_of_revision(self):
        self.assertIn("exclude_body_paths", RELOADABLE_KEYS)
        base = capture_limits()
        changed = dict(base, exclude_body_paths=("codex/models",))
        self.assertNotEqual(policy_document(base)["revision"], policy_document(changed)["revision"])
        updated = apply_policy_document(policy_document(changed), base)
        self.assertEqual(updated["exclude_body_paths"], ("codex/models",))
        self.assertEqual(base["exclude_body_paths"], ())

    def test_running_proxy_swaps_exclusions(self):
        with tempfile.TemporaryDirectory() as root:
            state, data = Path(root, "state"), Path(root, "data")
            state.mkdir()
            data.mkdir()
            records = []
            capture = Capture(SimpleNamespace(submit=records.append), limits=capture_limits())
            watcher = PolicyWatcher(capture, state, data)
            watcher.started()
            document = policy_document(dict(capture_limits(), exclude_body_paths=("codex/models",)))
            (state / POLICY_FILE).write_text(json.dumps(document))
            self.assertTrue(watcher.check())
            self.assertEqual(watcher.status["exclude_body_paths"], 1)
            flow = _flow(MODELS, "application/json", BODY)
            capture.responseheaders(flow)
            capture.response(flow)
            self.assertEqual(records[-1]["body_reason"], "excluded")


if __name__ == "__main__":
    unittest.main()
