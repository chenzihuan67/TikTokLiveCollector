"""Guard member-facing sentences against reverting to raw database field labels."""
import json
import re
import unittest
from pathlib import Path

PAGE = Path(__file__).with_name('member_window.html')


def load_words():
    script = PAGE.read_text(encoding='utf-8')
    text = script.split('const WORDS={', 1)[1].split('};\nconst TRIGGER_KINDS=', 1)[0]
    return {lang: json.loads(match) for lang, match in re.findall(r'\b(zh|en|ja):({[^\n]*})', text)}


class MemberLanguageTests(unittest.TestCase):
    def test_three_languages_offer_full_sentence_frequency(self):
        words = load_words()
        self.assertEqual(set(words), {'zh', 'ja', 'en'})
        for lang, strings in words.items():
            for key in ('freqText','lastSeen','prevStats','prevStatsUnknown','joinNumber', 'unknown'):
                self.assertIn(key, strings, (lang, key))
            self.assertIn('{total}', strings['freqText'])
            self.assertIn('{recent}', strings['freqText'])
            self.assertIn('{days}', strings['freqText'])
        self.assertIn('来过{total}场直播', words['zh']['freqText'])
        self.assertIn('直近{days}日では{recent}回', words['ja']['freqText'])

    def test_unknown_counts_and_cached_data_never_fabricated(self):
        js = PAGE.read_text(encoding='utf-8')
        self.assertIn("c.every(x=>x===null||x===undefined)?'prevStatsUnknown':'prevStats'", js)
        self.assertIn('if(config.show_frequency&&h.found)', js)
        self.assertIn('esc(phrase(', js)
        self.assertNotIn("esc(t('sessionCount'))", js)

    def test_test_name_follows_member_language(self):
        js = PAGE.read_text(encoding='utf-8')
        self.assertIn("{zh:'测试观众',ja:'テスト視聴者',en:'Test viewer'}", js)
        gui = Path(__file__).with_name('gui.py').read_text(encoding='utf-8')
        self.assertIn("nickname:get('memberTestName').value.slice(0,80)", gui)


if __name__ == '__main__':
    unittest.main()
