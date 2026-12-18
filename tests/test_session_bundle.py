import json
import threading
from types import SimpleNamespace
from unittest.mock import patch
import test_session_observation as owner_tests
from tap_core.session_observation import consume,SessionObservation
from tap_core.pack_store import PackStore

class SessionBundleTests(owner_tests.SessionObservationTests):
    def setUp(self):
        # Isolate unrelated page-plan setup from the host's global tap-sites.
        seam=patch.object(PackStore,'_effective_bridge',return_value=None)
        seam.start();self.addCleanup(seam.stop);super().setUp()
    def bundle(self):
        return self.profile/'state/packs/fixture.command/auth/fixture.example.session.json'
    def publish(self,headers):
        consume(self.profile,'https://fixture.example','/api/x',headers)
    def test_partial_snapshot_has_explicit_absence_not_legacy_value(self):
        self.publish({'authorization':'A','cookie':'cookieA'})
        self.publish({'cookie':'cookieB'})
        p=self.bundle();b=json.loads(p.read_text())
        self.assertEqual(b['headers'],{'authorization':None,'cookie':'cookieB'})
        self.assertEqual(p.stat().st_mode & 0o777,0o600)
    def test_coalescing_publishes_exact_latest_partial(self):
        a=SessionObservation();pack=self.m['id'];a.routes=((pack,'https://fixture.example','/api/'),)
        r=SimpleNamespace(scheme='https',host='fixture.example',port=443,path='/api/x',headers={'authorization':'A','cookie':'cookieA'})
        a.requestheaders(SimpleNamespace(request=r));r.headers={'cookie':'cookieB'}
        a.requestheaders(SimpleNamespace(request=r));item=a.latest[(pack,'https://fixture.example')]
        consume(self.profile,*item)
        b=json.loads(self.bundle().read_text())
        self.assertIsNone(b['headers']['authorization']);self.assertEqual(b['observation_id'],item[4]['id'])
    def test_atomic_reader_never_observes_mixed_generation(self):
        self.publish({'authorization':'0','cookie':'0'})
        errors=[]
        def writer():
            for n in range(1,20):self.publish({'authorization':str(n),'cookie':str(n)})
        t=threading.Thread(target=writer);t.start()
        while t.is_alive():
            h=json.loads(self.bundle().read_text())['headers']
            if h['authorization']!=h['cookie']:errors.append(h)
        t.join();self.assertEqual(errors,[])
    def test_disable_keeps_previous_bundle(self):
        self.publish({'authorization':'A','cookie':'A'});previous=self.bundle().read_bytes()
        self.store.disable(self.m['id']);self.publish({'authorization':'B','cookie':'B'})
        self.assertEqual(self.bundle().read_bytes(),previous)
    def test_revocation_race_prevents_bundle_publication(self):
        super().test_disable_between_verification_and_publish_drops_observation()
        self.assertFalse(self.bundle().exists())
    def test_symlink_bundle_is_refused(self):
        self.publish({'authorization':'A','cookie':'A'})
        p=self.bundle();p.unlink();elsewhere=self.root/'elsewhere';elsewhere.write_text('unchanged');p.symlink_to(elsewhere)
        from tap_core.runtime import TapError
        with self.assertRaises(TapError):self.publish({'authorization':'B','cookie':'B'})
        self.assertEqual(elsewhere.read_text(),'unchanged')
