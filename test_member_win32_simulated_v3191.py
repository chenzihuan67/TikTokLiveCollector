"""Simulated Win32 startup exercise: tests actual window creation and first draw paths.

This is a DLL stub, NOT a substitute for testing on a real Windows desktop.
"""
from __future__ import annotations
import ctypes
import sys
import tempfile
import unittest
from unittest.mock import patch
import member_native_overlay as overlay

class MockRect(ctypes.Structure):
    _fields_=[('left',ctypes.c_long),('top',ctypes.c_long),('right',ctypes.c_long),('bottom',ctypes.c_long)]

class MockFunction:
    def __init__(self,name,host):
        self.name=name;self.host=host;self.argtypes=None;self.restype=None
    def __call__(self,*args):
        host=self.host
        host.calls.append(self.name)
        if self.name=='GetMessageW':
            if not host.fired:
                host.fired=True
                host.callback(15,0x113,0,0) # deliver one WM_TIMER paint
            return 0
        if self.name=='RegisterClassExW':
            host.callback=args[0]._obj.lpfnWndProc
        if self.name=='GetSystemMetrics':return 1920 if int(args[0])==0 else 1080
        if self.name=='GetWindowRect':
            rc=ctypes.cast(args[1],ctypes.POINTER(MockRect))
            rc[0].left=100;rc[0].top=100;rc[0].right=880;rc[0].bottom=580
        if self.name=='CreateDIBSection':
            host.buf=ctypes.create_string_buffer(780*480*4)
            ctypes.cast(args[3],ctypes.POINTER(ctypes.c_void_p))[0]=ctypes.cast(host.buf,ctypes.c_void_p)
            return 29
        if self.name=='UpdateLayeredWindow':
            host.painted=True
        return 15

class MockDLL:
    def __init__(self,host):self.host=host;self.fns={}
    def __getattr__(self,name):
        if name not in self.fns:self.fns[name]=MockFunction(name,self.host)
        return self.fns[name]

class MockWin32:
    def __init__(self):
        self.calls=[];self.fired=False;self.painted=False;self.callback=None;self.dlls={};self.buf=None
    def dll(self,name,**kwargs):
        if name not in self.dlls:self.dlls[name]=MockDLL(self)
        return self.dlls[name]

@unittest.skipIf(sys.platform=='win32','Only use foreign-Win32 stubs on Linux/macOS')
class FirstFrameTests(unittest.TestCase):
    def test_creates_layered_window_and_paints_first_frame(self):
        mock=MockWin32()
        with tempfile.TemporaryDirectory() as td:
            with patch.object(ctypes,'WinDLL',mock.dll,create=True),patch.object(ctypes,'WINFUNCTYPE',ctypes.CFUNCTYPE,create=True):
                rc=overlay.win32_main(49110,td+'/ready.json')
        self.assertEqual(rc,0)
        self.assertIn('RegisterClassExW',mock.calls)
        self.assertIn('CreateWindowExW',mock.calls)
        self.assertIn('UpdateLayeredWindow',mock.calls)
        self.assertTrue(mock.painted)

if __name__=='__main__':unittest.main()
