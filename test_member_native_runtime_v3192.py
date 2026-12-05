"""End-to-end read-only native member feed / preview regressions."""
import collections
import threading
import time
import unittest
from unittest.mock import patch
import member_native_runtime as rt
import member_projection as mp

class FakeCollector:
    def __init__(self):
        self.lock=threading.RLock()
        self.member_epoch=1
        self.member_serial=0
        self.member_feed=collections.deque(maxlen=640)
        self.session_dir='test-stream'
    def update_gui_cache(self):pass
    def add(self,kind='join',msg_id='message-A',uid='123456789'):
        with self.lock:
            self.member_serial+=1
            self.member_feed.append({'seq':self.member_serial,'uid':uid,'nickname':'🍓優翔っち','user_level':35,'fan_level':7,'kind':kind,'msg_id':msg_id,
                                     'time':'2026-11-16T13:39:12.756000+00:00','target':'@example_creator','room_id':'room123',
                                     'collector_session_id':'session123'})

def fixture(*args):
    return {'found':True,'past_sessions':10,'recent_sessions':7,'recent_window_days':30,'days_since':3,
            'last_visit':{'last_seen':'2026-11-16T13:39:12.756000+00:00','comments':8,'gifts':2,'treasure_observations':1},
            'recent_user_level':35,'recent_fan_level':7,'latest_comment':'また来ます','coverage':'unverified'}

def until(pred,limit=6):
    end=time.monotonic()+limit
    while time.monotonic()<end:
        if pred():return True
        time.sleep(.10)
    return False

class NativeRuntimeTests(unittest.TestCase):
    def setUp(self):
        # Historical tests must not persist synthetic real-feed fixtures.
        journal_patch=patch.object(rt.member_alert_history,"capture")
        journal_patch.start();self.addCleanup(journal_patch.stop)
        rt.stop()
        settings_patch=patch.object(mp,'get_settings',return_value=dict(mp.DEFAULT,concise_alerts=False))
        settings_patch.start();self.addCleanup(settings_patch.stop)
        self.ctrl=FakeCollector()
        self.patch=patch.object(rt,'_background_history',fixture)
        self.patch.start()
        rt.start(self.ctrl)
    def tearDown(self):
        rt.stop()
        self.patch.stop()

    def test_japanese_time_converts_utc(self):
        self.assertEqual(rt._local('2026-11-16T13:39:12.756000+00:00'),'2026/11/16 22:39')

    def test_preview_without_iframe_no_db_ever_called(self):
        result=rt.preview({'scenario':'frequent','force':True,'level':40,'nickname':'模拟大哥','hold':True,'settings':{'language':'zh','active_background_opacity':0,'active_content_opacity':100}})
        self.assertTrue(result['shown'])
        self.assertTrue(until(lambda: bool(mp.native_frame()['preview'])))
        frame=mp.native_frame()
        self.assertEqual(frame['preview'][0]['name'],'模拟大哥')
        self.assertIn('以前来过',str(frame['preview'][0]['lines']))
        self.assertEqual(frame['settings']['active_background_opacity'],0)
        self.assertEqual(frame['settings']['language'],'zh')
        rt.clear_preview()
        self.assertTrue(until(lambda:not mp.native_frame()['preview']))

    def test_forced_error_scenario_still_draws(self):
        rt.preview({'scenario':'unavailable','force':True,'level':35,'nickname':'Offline case'})
        self.assertTrue(until(lambda:bool(mp.native_frame()['preview'])))

    def test_real_entry_queries_before_display_and_deduplicates(self):
        self.ctrl.add()
        self.assertTrue(until(lambda:len(mp.native_frame()['cards'])>=1),rt.status())
        first=mp.native_frame()['cards'][0]
        self.assertIn('22:39',str(first['lines']))
        count=rt.status()['eligible']
        self.ctrl.add(msg_id='message-A')
        time.sleep(.6)
        self.assertEqual(rt.status()['eligible'],count,'duplicate message ID must not create an alert')
        self.ctrl.add(msg_id='message-B')
        self.assertTrue(until(lambda:rt._users.get('123456789',{}).get('join_count')==2),'new entrance still counted')
        self.assertEqual(len(mp.native_frame()['cards']),1,'same viewer must update existing card')
        self.assertEqual(rt.status()['eligible'],count,'updating a card is not a new alert')
        self.assertGreaterEqual(rt.status()['lookups'],1)

    def test_scroll_sequence_is_real_frame_data(self):
        rt.preview({'force':True,'mode':'scroll_sequence','settings':{'language':'ja'},'level':35})
        self.assertTrue(until(lambda:rt.status()['shown']>=1))
        self.assertTrue(until(lambda:rt.status()['shown']>=2))
        self.assertTrue(any('優翔' in x['name'] or 'ベイ' in x['name'] for x in mp.native_frame()['preview']))

if __name__=='__main__':unittest.main()
