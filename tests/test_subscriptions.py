"""capture.subscribe: manifest rules, projection, state file and status lines (no live profile)."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from tap_core.capture import capture_limits
from tap_core.pack_store import PackStore, build_artifact
from tap_core.packs import PackError, load_manifest, validate_manifest
from tap_core.status_view import subscription_lines
from tap_core.subscriptions import STATE_FILE, rule_matches, validate_rules

SOURCE = Path(__file__).resolve().parent.parent / "fixtures/packs/installed-page"
PACK_ID = "fixture.installed-page"
ORIGIN = "https://fixture.example"
GRANTS = {"origins": [ORIGIN], "capabilities": ["page.inject", "capture.read"]}


class RuleTests(unittest.TestCase):
    def test_matching_uses_origin_prefix_method_and_query(self):
        rule = validate_rules([{"origin": ORIGIN, "path": "/rpc", "methods": ["POST"],
                                "query": {"rpcids": ["load"]}}])[0]
        self.assertTrue(rule_matches(rule, "POST", ORIGIN + "/rpc?rpcids=load&x=1"))
        self.assertTrue(rule_matches(rule, "post", ORIGIN + "/rpc/more?rpcids=load"))
        for method, url in (("GET", ORIGIN + "/rpc?rpcids=load"), ("POST", ORIGIN + "/rpc"),
                            ("POST", ORIGIN + "/rpc?rpcids=other"), ("POST", ORIGIN + "/other?rpcids=load"),
                            ("POST", "http://fixture.example/rpc?rpcids=load"),
                            ("POST", "https://fixture.example.evil.test/rpc?rpcids=load")):
            self.assertFalse(rule_matches(rule, method, url), (method, url))

    def test_invalid_rules(self):
        good = {"origin": ORIGIN, "path": "/a"}
        for bad in ({"path": "/a"}, dict(good, path="a"), dict(good, path="/a?b"), dict(good, path="/*"),
                    dict(good, origin="*"), dict(good, origin=ORIGIN + "/"), dict(good, methods=[]),
                    dict(good, methods=["get"]), dict(good, methods="GET"), dict(good, query={}),
                    dict(good, query={"a": "b"}), dict(good, encoding="hex"), dict(good, encoding=[]),
                    dict(good, typo=1), dict(good, consumer="x")):
            with self.assertRaises(ValueError, msg=bad):
                validate_rules([bad])
        with self.assertRaises(ValueError):
            validate_rules([good, dict(good)])
        with self.assertRaises(ValueError):
            validate_rules([dict(good, path=f"/{n}") for n in range(65)])
        self.assertEqual(len(validate_rules([dict(good, path=f"/{n}") for n in range(64)])), 64)

    def test_profile_rules_name_their_consumer_and_revalidate(self):
        base = {k: v for k, v in capture_limits().items() if k != "subscribe"}
        rule = {"consumer": "tap-core-rs", "origin": ORIGIN, "path": "/a"}
        limits = capture_limits(dict(base, subscribe=[rule]))
        self.assertEqual(limits["subscribe"], (rule,))
        self.assertEqual(capture_limits(json.loads(json.dumps(limits)))["subscribe"], (rule,))
        with self.assertRaises(ValueError):
            capture_limits(dict(base, subscribe=[{"origin": ORIGIN, "path": "/a"}]))


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="tap-subscribe-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = self.root / "profile"
        (self.profile / "state").mkdir(parents=True)
        (self.profile / "sites").mkdir()
        self.write_profile()
        self.store = PackStore(self.profile)
        self.state = self.profile / "state" / STATE_FILE

    def write_profile(self, subscribe=()):
        capture = dict(capture_limits(), subscribe=list(subscribe))
        (self.profile / "profile.json").write_text(json.dumps({"capture": capture, "bridge": {
            "version": 1, "enabled": True, "hub_port": 19002, "allow_origins": [],
            "exclude_origins": [], "page_scripts": []}}))

    def install(self, capture):
        source = self.root / "source"
        shutil.copytree(SOURCE, source)
        manifest = json.loads((source / "pack.json").read_text())
        manifest["access"]["capabilities"].append("capture.read")
        if capture is not None:
            manifest["capture"] = capture
        (source / "pack.json").write_text(json.dumps(manifest))
        build_artifact(source, self.root / "a.tap-pack")
        self.store.install(self.root / "a.tap-pack")
        return load_manifest(source), source

    def test_manifest_validation(self):
        manifest, source = self.install({"subscribe": [{"origin": ORIGIN, "path": "/api/"}]})
        for change, message in (
                ({"capture": {}}, "declare"),
                ({"capture": {"subscribe": []}}, "at least one"),
                ({"capture": {"subscribe": [{"origin": "https://other.example", "path": "/"}]}},
                 "not in access.origins"),
                ({"access": dict(manifest["access"], capabilities=["page.inject"])}, "capture.read")):
            with self.assertRaisesRegex(PackError, message):
                validate_manifest(dict(manifest, **change), source)

    def test_union_state_file_and_binary_paths_follow_enablement(self):
        profile_rule = {"consumer": "service", "origin": "https://other.example", "path": "/x"}
        self.write_profile([profile_rule])
        text = {"origin": ORIGIN, "path": "/api/"}
        binary = {"origin": ORIGIN, "path": "/blob", "encoding": "base64"}
        self.install({"subscribe": [text, binary]})
        self.store.enable(PACK_ID, "0.1.0", **GRANTS)
        document = json.loads(self.state.read_text())
        self.assertEqual(document, self.store.subscriptions())
        self.assertEqual(document["rules"], [profile_rule, dict(text, consumer=PACK_ID),
                                             dict(binary, consumer=PACK_ID)])
        self.assertEqual(document["packs"][PACK_ID],
                         {"version": "0.1.0", "declared": True, "origins": [ORIGIN]})
        effective = self.store.effective_capture(self.store._profile_capture())
        self.assertEqual(effective["binary_paths"], (ORIGIN + "/blob",))
        self.assertEqual(effective["request_body_paths"], ())
        self.store.disable(PACK_ID)
        document = json.loads(self.state.read_text())
        self.assertEqual((document["packs"], document["rules"]), ({}, [profile_rule]))

    def test_failed_projection_leaves_no_state_file(self):
        self.install({"subscribe": [{"origin": ORIGIN, "path": "/api/"}]})
        self.store.enable(PACK_ID, "0.1.0", **GRANTS)
        self.assertTrue(self.state.is_file())
        (self.profile / "profile.json").write_text('{"capture": {"version": 2}}')
        self.assertFalse(self.store.publish_subscriptions())
        self.assertFalse(self.state.exists())

    def test_status_lines_warn_about_undeclared_readers(self):
        lines = "\n".join(subscription_lines({"rules": [{"consumer": "a.b"}], "undeclared": ["old.reader"]}))
        self.assertIn("a.b: 1 rule", lines)
        self.assertIn("⚠ old.reader", lines)
        self.assertIn("unknown", subscription_lines(None)[0])


if __name__ == "__main__":
    unittest.main()
