"""All event triggers enabled for testing is NOT a default setting."""
import time
import unittest
from collections import deque
import member_native_runtime as rt
import member_projection as config

class AllTriggersTestOnly(unittest.TestCase):
    def setUp(self):
        rt.stop()
        rt._users.clear();rt._history.clear();rt._queue.clear();rt._visible.clear();rt._jobs.clear()
        self.cfg=dict(config.DEFAULT)
        self.cfg.update(language='zh',trigger_kinds=['join','comment','gift','like','share','follow','treasure_box','emote_chat'],
                        refresh_on_activity=True)
    def tearDown(self):rt.stop()
    def test_default_is_still_join_only(self):
        self.assertEqual(config.DEFAULT['trigger_kinds'],['join'])
    def test_one_user_many_enabled_events_one_card(self):
        ev=lambda k,n:{'uid':'testUID','target':'@example_creator','room_id':'R','kind':k,'msg_id':f'event-{n}',
                       'user_level':42,'nickname':'复杂🍓昵称','time':'2026-11-17T11:00:00+00:00'}
        h={'found':True,'past_sessions':10,'recent_sessions':7,'days_since':1,
           'last_visit':{'last_seen':'2026-11-16T11:00:00+00:00'}}
        rt._history[('testUID','@example_creator')]=(time.monotonic(),h)
        rt._handle_event(ev('join',0),self.cfg)
        self.assertEqual(len(rt._queue),1)
        first=rt._queue[0]['id']
        card=rt._queue.popleft();card['expires']=time.monotonic()+1;rt._visible.append(card)
        for i,k in enumerate(('comment','gift','like','share','follow','join'),1):
            rt._handle_event(ev(k,i),self.cfg)
            self.assertEqual(len(rt._visible),1,k)
            self.assertEqual(len(rt._queue),0,k)
            self.assertEqual(rt._visible[0]['id'],first,k)
            self.assertGreater(rt._visible[0]['expires']-time.monotonic(),10,k)
        self.assertEqual(rt._users['testUID']['join_count'],2)

if __name__=='__main__':unittest.main()
