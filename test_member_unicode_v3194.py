"""Native overlay: emoji, unusual nicknames, fallback glyphs and safe wrapping."""
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image,ImageDraw,ImageFont
import member_unicode as uni
import member_native_overlay as overlay
import member_native_runtime as rt
import member_projection as projection

NAMES=[
    '🍓🐾優翔っち🦋🩷🎤Lv33',
    '🥁ベイブレード子分💫Lv33',
    'りゅ〜りゅฅฅ™Lv32',
    'pumi(๑˃̵ᴗ˂̵)Lv19',
    '𠮷野家🇯🇵𠮷𝕬𝖇𝒄',
    '👩🏽\u200d🚀👨\u200d👩\u200d👧❤️1️⃣',
    'こ\u3099は\u3099ん🫶🏼\u200d🔥',
]

class NativeNicknameTests(unittest.TestCase):
    def test_zwj_skin_tones_flags_variations_not_split(self):
        self.assertEqual(uni.graphemes('👩🏽\u200d🚀🇯🇵❤️1️⃣a\u0301'),['👩🏽\u200d🚀','🇯🇵','❤️','1️⃣','a\u0301'])
        self.assertEqual(uni.truncate('❤️🍓🌸',2),'❤️🍓')
        self.assertEqual(uni.truncate('🇯🇵hello',1),'🇯🇵')

    def test_font_cmap_coverage_is_real_and_fallback_selects_cjk(self):
        base=Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
        cjk=Path('/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc')
        if not base.exists() or not cjk.exists():self.skipTest('Linux test fonts unavailable')
        f_base=ImageFont.truetype(str(base),20)
        f_cjk=ImageFont.truetype(str(cjk),20)
        self.assertFalse(uni._supported(f_base,'漢'))
        self.assertTrue(uni._supported(f_cjk,'漢'))
        self.assertTrue(uni._supported(f_base,'A'))
        with patch.object(uni,'_font_faces',return_value=(('latin',f_base),('cjk',f_cjk))):
            uni._face_for.cache_clear();uni.runs.cache_clear()
            self.assertIs(uni._face_for('漢',20,'ja',False)[0],f_cjk)
            self.assertIs(uni._face_for('A',20,'ja',False)[0],f_base)
        uni._face_for.cache_clear();uni.runs.cache_clear();uni._width.cache_clear()

    def test_names_are_not_modified_when_used_in_event_or_display(self):
        for index,name in enumerate(NAMES):
            row={'structured':{'type':'join','user':{'user_id':str(index),'nickname':name,'user_level':36}},
                 'kind':'join','room_id':'9988','captured_at':'2026-11-17T12:00:00+00:00'}
            event=projection.slim_event(row)
            self.assertEqual(event['nickname'],name)
            self.assertEqual(json.loads(json.dumps(event,ensure_ascii=False))['nickname'],name)
            cfg=dict(projection.DEFAULT,category_unrecorded=True)
            with rt._lock:
                old=list(rt._queue)
                try:
                    self.assertTrue(rt._enqueue_alert(event,{'found':False},cfg,36,None,force=True))
                    self.assertEqual(rt._queue[-1]['name'],name)
                finally:
                    rt._queue.clear();rt._queue.extend(old)

    def test_unicode_wrap_never_splits_combined_emoji(self):
        image=Image.new('RGBA',(600,360));draw=ImageDraw.Draw(image)
        name='🍓🇯🇵👩🏽\u200d🚀🩷🎤Lv33' * 5
        lines=uni.wrap_text(draw,name,22,180,2,'ja',True)
        self.assertEqual(len(lines),2)
        for line in lines:
            self.assertFalse(line.endswith('\u200d'))
            self.assertFalse(line.endswith('\ufe0f'))
            self.assertFalse(line.startswith('\u200d'))
            self.assertLessEqual(uni.text_width(draw,line,22,'ja',True),185)

    def test_render_unusual_names_with_zero_background_and_positioning(self):
        for name in NAMES:
            state={'cards':[{'id':'x','name':name,'tags':['Lv35'],'lines':['久しぶりに来ました!']}],
                   'settings':{'language':'ja','active_background_opacity':0,'active_content_opacity':100,'display_scale':100}}
            im=overlay.render_image(780,480,state)
            self.assertEqual(im.size,(780,480))
            self.assertEqual(im.getpixel((0,0))[3],0)
            self.assertGreater(im.getchannel('A').getextrema()[1],220)
            guide=overlay.render_image(780,480,{**state,'positioning':True})
            self.assertGreater(guide.getpixel((0,0))[3],150)

    def test_color_emoji_respects_independent_alpha(self):
        emoji=Path('/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf')
        if not emoji.exists():self.skipTest('color test font not installed')
        f=ImageFont.truetype(str(emoji),109)
        for alpha in (0,70,255):
            im=Image.new('RGBA',(180,170));d=ImageDraw.Draw(im,'RGBA')
            d.text((0,0),'🍓',font=f,fill=(255,255,255,alpha),embedded_color=True)
            self.assertEqual(im.getchannel('A').getextrema()[1],alpha)

if __name__=='__main__':unittest.main()
