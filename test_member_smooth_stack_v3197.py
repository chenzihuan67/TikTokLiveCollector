"""v3.19.7: single-card active viewer / sorted sliding stack / previews."""
import time
import unittest
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path
import member_native_runtime as rt
import member_projection as cfg
from member_native_overlay import render_image, _layout
from PIL import Image, ImageDraw

class SmoothStackTests(unittest.TestCase):
    def setUp(self):
        rt.stop()
        rt._users.clear();rt._history.clear();rt._queue.clear();rt._visible.clear();rt._jobs.clear()
        self.settings=dict(cfg.DEFAULT,language='zh',trigger_kinds=['join','gift'],refresh_on_activity=True)
        rt._stats.update(eligible=0,shown=0,errors=0,last_error='')

    def tearDown(self):
        rt.stop()

    def event(self,uid='u1',kind='join',msgid='m1',level=40):
        return {'uid':uid,'nickname':'🍓春風','kind':kind,'msg_id':msgid,'user_level':level,'fan_level':10,
                'room_id':'room1','target':'@example_creator','time':'2026-11-17T11:00:00+00:00'}

    def history(self):
        return {'found':True,'past_sessions':6,'recent_sessions':5,'days_since':1,'recent_window_days':30,
                'last_visit':{'last_seen':'2026-11-16T11:00:00+00:00'}}

    def test_same_user_upserts_on_multiple_triggers(self):
        e=self.event()
        rt._enqueue_alert(e,self.history(),self.settings,40,10)
        self.assertEqual(len(rt._queue),1)
        orig=rt._queue[0]['id']
        e2=self.event(kind='gift',msgid='m2')
        rt._enqueue_alert(e2,self.history(),self.settings,40,10)
        self.assertEqual(len(rt._queue),1)
        self.assertEqual(rt._queue[0]['id'],orig)
        rt._visible.append(rt._queue.popleft())
        rt._visible[0]['expires']=time.monotonic()+1
        rt._enqueue_alert(e2,self.history(),self.settings,40,10)
        self.assertEqual(len(rt._visible),1)
        self.assertEqual(rt._visible[0]['id'],orig)
        self.assertGreater(rt._visible[0]['expires']-time.monotonic(),12)

    def test_nontrigger_activity_updates_existing_card(self):
        rt._enqueue_alert(self.event(),self.history(),self.settings,40,10)
        card=rt._queue.popleft();rt._visible.append(card)
        card['expires']=time.monotonic()+1
        rt._handle_event(self.event(kind='comment',msgid='comm2'),self.settings)
        self.assertEqual(len(rt._visible),1)
        self.assertIn('这场直播第 1 次进来',rt._visible[0]['lines'][0])
        self.assertEqual(rt._visible[0]['event_kind'],'join')
        self.assertGreater(rt._visible[0]['expires']-time.monotonic(),12)
        rt._handle_event(self.event(kind='comment',msgid='comm2'),self.settings)
        self.assertEqual(len(rt._visible),1)

    def test_two_users_remain_distinct(self):
        for uid in ('u1','u2'):
            rt._enqueue_alert(self.event(uid=uid),self.history(),self.settings,40,10)
        self.assertEqual(len(rt._queue),2)
        self.assertNotEqual(rt._queue[0]['viewer_key'],rt._queue[1]['viewer_key'])

    def test_slide_in_theme_and_alpha(self):
        c={'id':'a','name':'🍓春風','tags':['用户等级 40'],'lines':['老常客又来了']}
        state={'cards':[c],'settings':dict(self.settings,member_theme='studio',active_background_opacity=80,active_content_opacity=100)}
        im=render_image(780,480,state,{'a':(12,1.,20)})
        self.assertGreater(im.getbbox()[0],14)
        self.assertEqual(im.getpixel((770,455))[3],0)
        for theme in ('studio','minimal','neon'):
            state['settings']['member_theme']=theme
            self.assertIsNotNone(render_image(780,480,state).getbbox())

    def test_settings_theme_validation(self):
        with TemporaryDirectory() as td,patch.object(cfg,'SETTINGS',Path(td)/'member.json'):
            self.assertEqual(cfg.save_settings({'member_theme':'neon'})['member_theme'],'neon')
            with self.assertRaises(ValueError):cfg.save_settings({'member_theme':'bad'})

    def test_repeat_sequence_not_in_archive(self):
        result=rt.preview({'force':True,'mode':'repeat_sequence','settings':{'language':'zh'},'nickname':'测试常客','level':40})
        self.assertEqual(result['reason'],'repeat_sequence')
        self.assertEqual(len(rt._previews),5)
        self.assertEqual({item[1]['uid'] for item in rt._previews},{'TEST_ONLY'})

if __name__=='__main__':unittest.main()
