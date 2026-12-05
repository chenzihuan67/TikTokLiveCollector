"""Protect the browser settings form against removed controls.

Regression for v3.19.2: opening native member screen failed with
"Cannot read properties of null (reading 'type')" before the API call.
Run without a browser, Python imports, or a live collection session.
"""
import re
import unittest
from pathlib import Path

GUI = Path(__file__).with_name('gui.py')

class MemberFormContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.code = GUI.read_text(encoding='utf-8')
        cls.html = cls.code.split("HTML = r'''",1)[1].split("'''",1)[0]
        mapping = re.search(r'const MEMBER_FIELDS=\{(.*?)\};', cls.html, re.S)
        if not mapping:
            raise AssertionError('Member form mapping is missing')
        cls.fields = dict(re.findall(r"([\w]+):'([^']+)'", mapping.group(1)))

    def test_every_settings_field_has_a_real_input(self):
        ids=set(re.findall(r'\bid="([^"]+)"',self.html))
        missing={key:dom_id for key,dom_id in self.fields.items() if dom_id not in ids}
        self.assertFalse(missing, f'Member form points to removed controls: {missing}')

    def test_form_does_not_reference_old_window_alpha_controls(self):
        self.assertNotIn('idle_window_opacity',self.fields)
        self.assertNotIn('active_window_opacity',self.fields)
        for key in ('idle_background_opacity','active_background_opacity',
                    'idle_content_opacity','active_content_opacity'):
            self.assertIn(key,self.fields)

    def test_form_serializer_handles_optional_missing_elements(self):
        start=self.html.index('function currentMemberFormSettings(){')
        end=self.html.index('async function saveMemberSettings()', start)
        self.assertIn('if(!el)continue;',self.html[start:end])

    def test_open_saves_then_calls_native_endpoint(self):
        begin=self.html.index('async function openMemberWindow(')
        end=self.html.index('async function closeMemberWindow()',begin)
        segment=self.html[begin:end]
        self.assertIn('if(saveOnOpen)await saveMemberSettings()',segment)
        self.assertIn("'/api/member/native/open'",segment)
        self.assertIn("'/api/member/native/status'",segment)

if __name__=='__main__':unittest.main()
