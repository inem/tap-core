"""capture.subscribe: a historical manifest field that stays valid and has no effect."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from tap_core.capture import capture_limits
from tap_core.pack_store import PackStore, build_artifact
from tap_core.packs import PackError, load_manifest, validate_manifest
from tap_core.subscriptions import validate_rules

SOURCE = Path(__file__).resolve().parent.parent / "fixtures/packs/installed-page"
PACK_ID = "fixture.installed-page"
ORIGIN = "https://fixture.example"
GRANTS = {"origins": [ORIGIN], "capabilities": ["page.inject", "capture.read"]}


class RuleTests(unittest.TestCase):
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


class ManifestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="tap-subscribe-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = self.root / "profile"
        (self.profile / "state").mkdir(parents=True)
        (self.profile / "sites").mkdir()
        self.write_profile()
        self.store = PackStore(self.profile)

    def write_profile(self):
        capture = capture_limits()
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

    def test_installed_pack_with_subscribe_still_enables_and_changes_no_policy(self):
        self.install({"subscribe": [{"origin": ORIGIN, "path": "/blob", "encoding": "base64"}]})
        self.store.enable(PACK_ID, "0.1.0", **GRANTS)
        effective = self.store.effective_capture(self.store._profile_capture())
        self.assertEqual(effective["binary_paths"], ())
        self.assertFalse((self.profile / "state/capture-subscriptions.json").exists())


if __name__ == "__main__":
    unittest.main()
