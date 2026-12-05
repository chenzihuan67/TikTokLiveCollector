"""Regression: disabled follow-up events must never masquerade as entry triggers.

All source events are synthetic; no real Collector archive/history database writes.
"""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import member_native_runtime as rt
import member_projection as mp
import member_alert_history as journal


def observation(kind, msg, uid='viewer-001'):
    return {'uid': uid, 'nickname': '🍓さくら👩🏽‍💻', 'user_level': 35, 'fan_level': 8,
            'kind': kind, 'msg_id': msg, 'target': '@example_creator', 'room_id': 'R1',
            'time': '2026-11-18T11:15:00+00:00'}


def history():
    return {'found': True, 'past_sessions': 18, 'recent_sessions': 10,
            'recent_window_days': 30, 'days_since': 1,
            'last_visit': {'last_seen': '2026-11-17T11:00:00+00:00'}}


class TriggerCaptionTests(unittest.TestCase):
    def setUp(self):
        rt.stop()
        rt._users.clear(); rt._history.clear(); rt._jobs.clear()
        rt._visible.clear(); rt._queue.clear()
        self.cfg = dict(mp.DEFAULT, language='zh', trigger_kinds=['join'],
                        min_user_level=5, refresh_on_activity=True)
        self.uid = 'viewer-001'
        self.dbkey = (self.uid, '@example_creator')
        rt._history[self.dbkey] = (time.monotonic(), history())
        self.folder = tempfile.TemporaryDirectory(prefix='member_trigger_')
        self.patcher = patch.object(journal, 'PATH', Path(self.folder.name)/'journal.sqlite3')
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.folder.cleanup()
        rt.stop()

    def live_entry(self):
        rt._handle_event(observation('join', 'entry-one'), self.cfg)
        self.assertEqual(len(rt._queue), 1)
        card = rt._queue.popleft()
        rt._visible.append(card)
        card['expires'] = time.monotonic() + 1
        card['activity_deadline'] = time.monotonic() + 2*card['duration']
        self.assertEqual(card['event_kind'], 'join')
        self.assertIn('这场直播第 1 次进来', card['lines'][0])
        return card

    def test_only_join_keeps_caption_event_kind_and_sort_after_many_interactions(self):
        card=self.live_entry()
        first_stamp=card['event_stamp']; first_sort=card['updated_at']; first_id=card['id']
        journal.capture(rt._visible)
        original=journal.read()['items'][0]
        for idx,kind in enumerate(('like','comment','gift','follow','share','emote_chat','treasure_box')):
            rt._handle_event(observation(kind, f'activity-{idx}'), self.cfg)
            self.assertEqual(len(rt._visible), 1)
            self.assertEqual(len(rt._queue), 0)
            self.assertEqual(card['id'], first_id)
            self.assertEqual(card['event_kind'], 'join')
            self.assertEqual(card['event_stamp'], first_stamp)
            self.assertEqual(card['updated_at'], first_sort)
            self.assertIn('这场直播第 1 次进来', card['lines'][0])
            self.assertEqual(card['source']['entry']['kind'], 'join')
            self.assertNotIn('刚刚', card['lines'][0])
        self.assertGreater(card['expires'] - time.monotonic(), 1)
        journal.capture(rt._visible)
        entry=journal.read()['items'][0]
        self.assertEqual(entry['event_kind'], 'join')
        self.assertEqual(entry['lines'][0], original['lines'][0])
        self.assertEqual(entry['id'],original['id'])

    def test_unselected_comment_without_entry_cannot_create_card(self):
        rt._handle_event(observation('comment','comm-only'), self.cfg)
        self.assertEqual(len(rt._queue), 0)
        self.assertEqual(len(rt._visible), 0)
        self.assertFalse(rt._users[self.uid]['pending'])

    def test_unselected_activity_before_join_history_completes_does_not_relabel(self):
        rt._history.clear()
        rt._handle_event(observation('join','entry-before-query'), self.cfg)
        rt._handle_event(observation('gift','gift-before-query'), self.cfg)
        self.assertEqual(len(rt._queue), 0)
        self.assertEqual(len(rt._users[self.uid]['pending']),1)
        rt._resolve_user(self.uid,history(),self.cfg)
        self.assertEqual(len(rt._queue), 1)
        card=rt._queue[0]
        self.assertEqual(card['event_kind'],'join')
        self.assertIn('这场直播第 1 次进来',card['lines'][0])
        rt._handle_event(observation('like','like-while-queued'),self.cfg)
        self.assertEqual(card['event_kind'],'join')
        self.assertIn('这场直播第 1 次进来',card['lines'][0])

    def test_selected_events_can_update_one_card_and_revert_when_unchecked(self):
        card=self.live_entry()
        initial_id=card['id']
        allowed=dict(self.cfg, trigger_kinds=['join','gift'])
        rt._handle_event(observation('gift','gift-allowed'),allowed)
        self.assertEqual(card['id'],initial_id)
        self.assertEqual(card['event_kind'],'gift')
        self.assertIn('刚刚送礼',card['lines'][0])
        self.assertEqual(card['source']['origin_entry']['kind'],'join')
        rt._apply_presentation_settings(self.cfg,allowed)
        self.assertEqual(card['event_kind'],'join')
        self.assertIn('这场直播第 1 次进来',card['lines'][0])
        self.assertEqual(card['source']['entry']['kind'],'join')
        # Changes to language/line visibility must not resurrect a disabled gift.
        japanese=dict(self.cfg,language='ja')
        rt._apply_presentation_settings(japanese,self.cfg)
        self.assertIn('入室',card['lines'][0])
        self.assertNotIn('ギフト',card['lines'][0])

    def test_nontrigger_never_renews_when_refresh_disabled(self):
        disabled=dict(self.cfg, refresh_on_activity=False)
        rt._handle_event(observation('join','entry-only'), disabled)
        card=rt._queue.popleft();rt._visible.append(card)
        expiry=time.monotonic()+3
        card['expires']=expiry
        rt._handle_event(observation('comment','not-selected'),disabled)
        self.assertEqual(card['expires'],expiry)
        self.assertEqual(card['event_kind'],'join')
        self.assertIn('这场直播第 1 次进来',card['lines'][0])

if __name__=='__main__': unittest.main()
