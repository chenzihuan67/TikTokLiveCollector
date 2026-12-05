"""Deterministic behavioral regressions. No Windows desktop claims."""
import collections,json,tempfile,time,threading,unittest
from pathlib import Path
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor,Future
from PIL import Image,ImageDraw
import member_native_runtime as rt
import member_projection as mp
import member_native_overlay as ov
from test_member_native_runtime_v3192 import FakeCollector,fixture,until

class QualityTests(unittest.TestCase):
    def setUp(self):
        # Historical tests must not persist synthetic real-feed fixtures.
        journal_patch=patch.object(rt.member_alert_history,"capture")
        journal_patch.start();self.addCleanup(journal_patch.stop)
        rt.stop();rt._retired.clear();rt._next_add=0
        self.cfg=dict(mp.DEFAULT,language='ja',duration_rules=[],duration_seconds=4,show_first_event=False,show_previous_stats=False,show_frequency=False,show_unknown_history=False)
    def tearDown(self):rt.stop()
    def event(self,uid='A',kind='join',mid='1',level=35):
        return dict(uid=uid,kind=kind,msg_id=mid,user_level=level,nickname='👩🏽‍💻山田 é 🇯🇵',target='T',room_id='R',time='2026-11-17T11:00:00+00:00')
    def enqueue(self,uid='A',level=35):rt._enqueue_alert(self.event(uid),fixture(),self.cfg,level,None)
    def test_theme_and_all_seven_previews_reach_renderer(self):
        cards=[dict(id=str(i),name='X') for i in range(7)]
        mp.publish_native_frame(dict(cards=[],preview=cards,settings=dict(self.cfg,member_theme='neon')))
        frame=mp.native_frame()
        self.assertEqual(len(frame['preview']),7);self.assertEqual(frame['settings']['member_theme'],'neon')
    def test_bridge_does_not_split_grapheme(self):
        name='a'*99+'👩🏽‍💻'
        mp.publish_native_frame(dict(cards=[dict(id='A',name=name)],settings=self.cfg))
        self.assertEqual(mp.native_frame()['cards'][0]['name'],name)
    def test_refresh_does_not_destroy_history_when_activity_line_hidden(self):
        self.enqueue();card=rt._queue[0];before=list(card['lines'])
        rt._handle_event(self.event(kind='like',mid='2'),self.cfg)
        self.assertEqual(card['lines'],before)
    def test_disabled_all_triggers_stays_disabled(self):
        rt._history[('A','T')]=(time.monotonic(),fixture())
        rt._handle_event(self.event(),dict(self.cfg,trigger_kinds=[]))
        self.assertFalse(rt._queue)
    def test_recent_short_duration_goes_above_old_high_level(self):
        self.cfg['duration_rules']=[{'level':40,'seconds':24}]
        with patch.object(rt.time,'monotonic',return_value=100):self.enqueue('old',40)
        rt._advance_cards(self.cfg,100)
        with patch.object(rt.time,'monotonic',return_value=101):self.enqueue('new',30)
        rt._advance_cards(self.cfg,101)
        self.assertEqual([c['uid'] for c in rt._visible],['new','old'])
    def test_resize_pauses_cards_not_drawn_then_resumes(self):
        for i in range(3):
            with patch.object(rt.time,'monotonic',return_value=100+i):self.enqueue(str(i))
            rt._advance_cards(self.cfg,100+i)
        self.assertEqual(len(rt._visible),3)
        rt.set_viewport(420,220);rt._advance_cards(self.cfg,102.1)
        self.assertEqual(len(rt._visible),1)
        self.assertEqual(len(rt._queue),2)
        self.assertTrue(all(c['expires'] is None for c in rt._queue))
        rt.set_viewport(780,480);rt._advance_cards(self.cfg,102.6)
        self.assertEqual(len(rt._visible),2)
    def test_likes_bounded_and_real_reentry_can_refresh(self):
        with patch.object(rt.time,'monotonic',return_value=100):self.enqueue()
        rt._advance_cards(self.cfg,100)
        card=rt._visible[0]
        for i in range(1,20):
            with patch.object(rt.time,'monotonic',return_value=100+i/2):
                rt._handle_event(self.event(kind='like',mid=str(i+1)),self.cfg)
        self.assertLessEqual(card['expires'],108)
        with patch.object(rt.time,'monotonic',return_value=110):
            rt._handle_event(self.event(kind='join',mid='new-entry'),self.cfg)
        self.assertEqual(card['expires'],114)
    def test_saturation_drains_users_without_another_event(self):
        rt._pool=ThreadPoolExecutor(max_workers=rt._LOOKUP_WORKERS)
        try:
            with patch.object(rt,'_background_history',side_effect=fixture):
                for i in range(80):rt._handle_event(self.event(str(i)),self.cfg)
                for _ in range(90):
                    rt._process_jobs(self.cfg);rt._schedule_history(self.cfg)
                    time.sleep(.002)
                    self.assertLessEqual(len(rt._jobs),rt._LOOKUP_WORKERS)
                self.assertEqual(len(rt._queue),80)
        finally:rt.stop()
    def test_timeout_does_not_free_running_worker_slot(self):
        rt._pool=ThreadPoolExecutor(max_workers=rt._LOOKUP_WORKERS)
        blocker=threading.Event()
        try:
            with patch.object(rt,'_background_history',side_effect=lambda *a:blocker.wait(2)):
                for i in range(30):rt._handle_event(self.event(str(i)),self.cfg)
                rt._schedule_history(self.cfg)
                for key,(future,started,gen) in list(rt._jobs.items()):rt._jobs[key]=(future,started-100,gen)
                rt._process_jobs(self.cfg);rt._schedule_history(self.cfg)
                self.assertEqual(len(rt._retired),rt._LOOKUP_WORKERS);self.assertEqual(len(rt._jobs),0)
        finally:blocker.set();rt.stop()
    def test_stale_generation_result_does_not_populate_new_user(self):
        rt._handle_event(self.event(),self.cfg)
        f=Future();f.set_result(fixture())
        rt._jobs[('A','T')]=(f,time.monotonic(),rt._generation-1)
        rt._process_jobs(self.cfg)
        self.assertFalse(rt._history);self.assertFalse(rt._queue)
    def test_high_frequency_same_users_unique_bounded_cards(self):
        for i in range(200):rt._history[(str(i),'T')]=(time.monotonic(),fixture())
        start=time.perf_counter()
        for i in range(10000):
            uid=str(i%200)
            rt._handle_event(self.event(uid,'join' if i<200 else 'like',str(i)),self.cfg)
        self.assertEqual(len(rt._queue),200)
        self.assertEqual(len({c['viewer_key'] for c in rt._queue}),200)
        self.assertFalse(rt._visible)
        self.assertLess(time.perf_counter()-start,10)
    def test_tiny_window_queues_without_omitting_text(self):
        self.cfg.update(display_scale=200,window_width=320,window_height=220)
        self.enqueue();rt._advance_cards(self.cfg,100)
        self.assertFalse(rt._visible);self.assertEqual(len(rt._queue),1)
        self.assertTrue(rt.status()['layout_warning'])
        rt.set_viewport(1280,720);rt._advance_cards(self.cfg,101)
        self.assertTrue(rt._visible);self.assertFalse(rt.status()['layout_warning'])
    def test_motion_reordering_keeps_text_opaque(self):
        self.assertEqual(ov.motion_sample(12,150,0,.56,False,0)[1],1)
        self.assertEqual(ov.motion_sample(-20,12,0,.56,True,1),(12,1.,0.))
    def test_real_render_alpha_and_bounded_raster_cache(self):
        for i in range(20):
            c=dict(id=str(i),name='🌸日本語 é',tags=['Lv35'],lines=['Welcome back'])
            im=ov.render_image(420,270,dict(cards=[c],settings=self.cfg))
            self.assertEqual(im.getpixel((0,0))[3],0)
        self.assertLessEqual(ov._card_surface.cache_info().currsize,12)
    def test_session_switch_ignores_delayed_history_and_reopens(self):
        ctrl=FakeCollector();blocker=threading.Event()
        with patch.object(rt,'_background_history',side_effect=lambda *a:(blocker.wait(2),fixture())[1]):
            rt.start(ctrl);ctrl.add()
            self.assertTrue(until(lambda:bool(rt._jobs)))
            with ctrl.lock:ctrl.member_epoch+=1;ctrl.session_dir='new';ctrl.member_feed.clear()
            time.sleep(.3);blocker.set();time.sleep(.3)
            self.assertFalse(mp.native_frame()['cards'])
            rt.stop();rt.start(ctrl)
            self.assertTrue(rt.status()['running'])

class ReadOnlyDatabaseTests(unittest.TestCase):
    def test_member_profile_is_readonly_and_preserves_db_and_archive(self):
        import hashlib
        import history_database as db
        from test_history_database import DatabaseIntegration
        fixture_case=DatabaseIntegration();fixture_case.setUp()
        try:
            archive=fixture_case.write_rows(fixture_case.records());db.scan()
            before=hashlib.sha256(fixture_case.db_path.read_bytes()).hexdigest()
            raw=archive.read_bytes()
            real_connect=db.sqlite3.connect;connections=[]
            def tracked(*args,**kwargs):
                connection=real_connect(*args,**kwargs)
                if kwargs.get('uri'):
                    self.assertIn('mode=ro',args[0]);connections.append(args[0])
                return connection
            with patch.object(db.sqlite3,'connect',side_effect=tracked):
                result=db.member_visit_profile('9001',target='@a',exclude_room='room2')
            self.assertTrue(result['found']);self.assertEqual(result['past_sessions'],1)
            self.assertEqual(len(connections),1)
            self.assertEqual(before,hashlib.sha256(fixture_case.db_path.read_bytes()).hexdigest())
            self.assertEqual(raw,archive.read_bytes())
        finally:fixture_case.doCleanups()

if __name__=='__main__':unittest.main()
