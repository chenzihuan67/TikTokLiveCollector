"""Release gate regression: the exact files shipped must pass, mutations must fail."""
import shutil
import tempfile
import unittest
from pathlib import Path

from verify_release_integrity import verify

ROOT = Path(__file__).parent

class ReleaseGate323Tests(unittest.TestCase):
    def _copy(self):
        ctx=tempfile.TemporaryDirectory(prefix='collector323_release_gate_')
        folder=Path(ctx.name)/'collector'
        shutil.copytree(ROOT,folder,ignore=shutil.ignore_patterns('__pycache__','*.pyc','_cache','_runtime','_runtime_state'))
        return ctx,folder

    def test_current_extraction_matches_manifest(self):
        r=verify(ROOT)
        self.assertEqual(r['version'],'3.25.2')
        self.assertGreater(r['files_checked'],180)

    def test_install_runs_runtime_smoke_without_developer_regressions(self):
        build = (ROOT / 'BUILD_ONCE.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('Run-Step "Verify offline runtime and database"', build)
        self.assertIn('self_check_v3.py', build)
        self.assertNotRegex(build, r'Run-(?:Optional)?Step[^\r\n]*test_\w+\.py')

    def test_changed_python_source_is_rejected(self):
        ctx,folder=self._copy()
        try:
            with (folder/'gui.py').open('ab') as f:f.write(b'\n# altered file\n')
            with self.assertRaisesRegex(AssertionError,'SHA256 or size mismatch: gui.py'):
                verify(folder)
        finally: ctx.cleanup()

    def test_missing_test_file_is_rejected(self):
        ctx,folder=self._copy()
        try:
            (folder/'test_member_resize_v322.py').unlink()
            with self.assertRaises(AssertionError):verify(folder)
        finally:ctx.cleanup()

    def test_runtime_avatar_cache_and_user_config_do_not_break_relaunch(self):
        ctx,folder=self._copy()
        try:
            cache=folder/'config'/'avatars'/'ff'
            cache.mkdir(parents=True,exist_ok=True)
            (folder/'config'/'avatar_profiles.sqlite3').write_bytes(b'local sqlite profile state')
            (cache/'ff.png').write_bytes(b'local png data')
            (folder/'config'/'member_settings.json').write_text('{"display_scale":120}')
            self.assertEqual(verify(folder)['version'],'3.25.2')
        finally:ctx.cleanup()

    def test_wrong_manifest_version_is_rejected(self):
        ctx,folder=self._copy()
        try:
            m=folder/'SOURCE_MANIFEST.json'
            m.write_text(m.read_text().replace('"3.25.2"','"3.20.1"',1))
            with self.assertRaisesRegex(AssertionError,'Version disagreement'):verify(folder)
        finally:ctx.cleanup()

if __name__=='__main__':unittest.main()
