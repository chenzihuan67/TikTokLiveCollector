"""Regression for native transparent window startup, ready handshake and stale state."""
from __future__ import annotations
import ctypes.wintypes as w
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import member_projection as mp

class FakeProcess:
    pid=44119
    returncode=None
    def poll(self):return self.returncode

class NativeStartupTests(unittest.TestCase):
    def test_windows_handle_types_exist_in_portable_python(self):
        # No ctypes.wintypes.HCURSOR exists; this window must only use types
        # supplied by Python (HANDLE is suitable for Win32 HCURSOR).
        for key in ('HANDLE','HICON','HBRUSH','HINSTANCE','ATOM','HWND'):
            self.assertTrue(hasattr(w,key),key)
        code=Path(__file__).with_name('member_native_overlay.py').read_text(encoding='utf-8')
        self.assertIn("('hCursor',w.HANDLE)",code)
        self.assertNotIn('w.HCURSOR',code)

    def test_process_running_is_not_window_ready(self):
        with tempfile.TemporaryDirectory() as td:
            ready=Path(td)/'ready.json'
            log=Path(td)/'child.log'
            proc=FakeProcess()
            with patch.multiple(mp,_NATIVE_PROCESS=proc,_NATIVE_READY_FILE=ready,
                                _NATIVE_LOG_FILE=log,_NATIVE_PORT=48201,_NATIVE_STARTED_AT=0.0):
                status=mp.native_status()
                self.assertTrue(status['running'])
                self.assertFalse(status['ready'])
                self.assertEqual(status['state'],'starting')
                ready.write_text(json.dumps({'pid':proc.pid,'port':48201,'drawn':True}),encoding='utf-8')
                status=mp.native_status()
                self.assertTrue(status['ready'])
                self.assertEqual(status['state'],'ready')
                proc.returncode=1
                log.write_text('Traceback ...\nOSError: simulated startup failure\n',encoding='utf-8')
                status=mp.native_status()
                self.assertFalse(status['running'])
                self.assertFalse(status['ready'])
                self.assertIn('simulated startup failure',status['error'])

    def test_frontend_waits_for_successful_frame(self):
        code=Path(__file__).with_name('gui.py').read_text(encoding='utf-8')
        self.assertIn('if(st.ready)',code)
        self.assertIn('正在启动原生透明窗口',code)
        self.assertIn("'/api/member/native/status'",code)

    def test_resize_does_not_call_setwindowpos_under_state_lock(self):
        source=Path(__file__).with_name('member_native_overlay.py').read_text(encoding='utf-8')
        pos=source.index('                if requested is not None:')
        before=source[source.index('                requested=None'):pos]
        self.assertNotIn('set_size(*requested)',before)
        self.assertIn('if sizechanged and not drag_active[0]:pending_size[0]=requested',source[pos:pos+500])
        self.assertIn('set_size(*requested)',source[source.index('def window_proc'):source.index('class_name=')])
        self.assertIn('if not painted:',source)
        self.assertIn('announce_ready()',source)

if __name__=='__main__':unittest.main()
