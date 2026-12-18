"""tap.capture.body=exclude from another addon: keep the record line, drop the body."""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from tap_core.capture import BODY_POLICY_KEY, Capture, capture_limits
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

    def test_base64_marked_before_the_response_keeps_raw_bytes(self):
        records = []
        capture = Capture(SimpleNamespace(submit=records.append), limits=capture_limits())
        flow = _flow(PROTO, "application/proto", b"\x08\x01", method="POST")
        flow.metadata[BODY_POLICY_KEY] = "base64"
        capture.responseheaders(flow)
        self.assertFalse(flow.response.stream)
        capture.response(flow)
        self.assertEqual((records[0]["body_reason"], records[0]["body_encoding"], records[0]["body"]),
                         ("retained", "base64", "CAE="))
        validate_record(records[0], allow_legacy=False)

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


class ExcludedReasonValidationTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
