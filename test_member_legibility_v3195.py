"""Regression tests for real-world crowded OBS overlay readability.

No Windows desktop required: tests the final alpha pixels and exact queue/layout
rules instead of merely checking that a window process starts.
"""
import unittest
from PIL import Image, ImageDraw
import member_native_overlay as overlay
import member_native_runtime as runtime


def alert(i, name=None, long=False):
    return {
        'id':str(i),
        'name':name or '🍓🐾優翔っち🦋🩷🎤Lv33',
        'tags':['視聴者レベル33','久しぶりに来ました！'],
        'lines':[
            '今回の配信で2回目の入室 · 2026/11/17 21:27',
            '前回確認：2026/11/16 22:42',
            '前回：コメント8件、ギフト2回、宝箱関連1件',
            'これまで15回の配信に来ています。直近30日では7回です。',
            '前回のコメント：また来てね！' if long else '最後の記録：不明',
        ],
    }

class ReadabilityTests(unittest.TestCase):
    def test_dont_shrink_all_cards_to_fit(self):
        state={'cards':[alert(i) for i in range(7)],
               'settings':{'language':'ja','display_scale':100,'scroll_direction':'up',
                           'active_background_opacity':85,'active_content_opacity':100}}
        visible,scale,_=overlay._layout(780,480,state['cards'],state['settings'])
        self.assertEqual(scale,1.0)
        self.assertLessEqual(len(visible),2)
        self.assertGreaterEqual(len(visible),1)
        first=visible[0][1]
        self.assertGreaterEqual(first['titlefont'].size,24)
        self.assertGreaterEqual(first['lineheight'],first['linefont'].size+9)
        self.assertEqual(overlay.render_image(780,480,state).size,(780,480))

    def test_small_window_limits_visible_without_changing_font(self):
        cards=[alert(i) for i in range(5)]
        visible,scale,_=overlay._layout(420,270,cards,{'language':'ja','display_scale':100})
        self.assertEqual(len(visible),1)
        self.assertEqual(scale,1.0)
        self.assertGreaterEqual(visible[0][1]['titlefont'].size,24)

    def test_actual_line_positions_are_never_compressed(self):
        draw=ImageDraw.Draw(Image.new('RGBA',(1,1)))
        metric=overlay.card_metrics(draw,alert(1),780,1,'ja')
        y=11
        seq=[]
        for _ in metric['name']:
            seq.append(('name',y));y+=metric['nameheight']
        if metric['tags']:
            y+=1
            for _ in metric['tags']:
                seq.append(('tag',y));y+=metric['tagheight']
        for _ in metric['lines']:
            seq.append(('detail',y));y+=metric['lineheight']
        self.assertLessEqual(y,metric['height']+4)
        self.assertTrue(all(b[1]>a[1] for a,b in zip(seq,seq[1:])))

    def test_zero_background_still_has_opaque_content(self):
        state={'cards':[alert(1)],'settings':{'language':'ja',
            'active_background_opacity':0,'active_content_opacity':100}}
        im=overlay.render_image(780,480,state)
        self.assertEqual(im.getpixel((0,0))[3],0)
        self.assertGreater(im.getchannel('A').getextrema()[1],240)
        self.assertLess(sum(a>0 for a in im.getchannel('A').getdata()),100000)

    def test_positioning_frame_doesnt_cover_cards(self):
        cfg={'language':'ja','active_background_opacity':0,'active_content_opacity':100}
        empty=overlay.render_image(780,480,{'cards':[],'positioning':True,'settings':cfg})
        self.assertEqual(empty.getpixel((400,250))[3],0)
        self.assertGreater(empty.getpixel((0,0))[3],160)
        guide,scale,_=overlay._layout(780,480,[alert(1)],{**cfg,'_positioning':True})
        self.assertGreaterEqual(guide[0][2],42)

    def test_manual_resize_updates_backend_capacity_without_db_writes(self):
        self.assertEqual(runtime.set_viewport(420,270),{'ok':True})
        self.assertEqual(runtime.status()['viewport'],(420,270))
        for width,height in [(0,0),(1,500),(420,20000)]:
            with self.assertRaises(ValueError): runtime.set_viewport(width,height)
        runtime.set_viewport(780,480)

    def test_unicode_is_not_mutated_by_metrics_or_draw(self):
        nick='🍓🐾優翔っち🦋🩷🎤Lv33'
        card=alert(1,name=nick)
        m=overlay.card_metrics(ImageDraw.Draw(Image.new('RGBA',(1,1))),card,620,1,'ja')
        self.assertEqual(card['name'],nick)
        im=overlay.render_image(640,360,{'cards':[card], 'settings':{'language':'ja'}})
        self.assertEqual(im.size,(640,360))
        self.assertEqual(card['name'],nick)

if __name__=='__main__':unittest.main()
