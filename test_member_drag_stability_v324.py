"""Mouse-drag preview/aspect regression checks; no Win32 real-hardware assertion."""
import unittest
from pathlib import Path
from PIL import Image
from member_native_overlay import projected_resize_rect,resize_drag_preview,draw_positioning_guide,render_image

class DragStabilityTests(unittest.TestCase):
    def test_proportional_edges_and_anchors(self):
        for edge in range(1,9):
            # WIN32 sizing edges: 1 left,2 right,3 top,4 top-left,5 top-right,
            # 6 bottom,7 bottom-left,8 bottom-right
            proposal=(100,100,1010,680)
            rect,ratio=projected_resize_rect(proposal,edge,780,480)
            l,t,r,b=rect
            self.assertLessEqual(abs((r-l)/780-(b-t)/480),0.003)
            self.assertGreater(r-l,780)
            self.assertGreater(b-t,480)
            if edge in (1,4,7):self.assertEqual(r,1010)
            else:self.assertEqual(l,100)
            if edge in (3,4,5):self.assertEqual(b,680)
            else:self.assertEqual(t,100)
    def test_corner_drag_has_no_axis_mode_switch(self):
        # Horizontal/vertical deltas cross dominance yet ratio stays smooth.
        seq=[(860-i*2,485+i*2) for i in range(0,13)]
        values=[]
        for w,h in seq:
            rect,ratio=projected_resize_rect((10,20,10+w,20+h),8,780,480)
            values.append(ratio)
            self.assertLess(abs((rect[2]-rect[0])/780-(rect[3]-rect[1])/480),.003)
        self.assertTrue(all(abs(values[i+1]-values[i])<.01 for i in range(len(values)-1)))
    def test_resize_clamped_at_respective_limits(self):
        for edges in (1,2,3,4,5,6,7,8):
            for proposal in ((0,0,10000,10000),(0,0,5,10)):
                rect,_=projected_resize_rect(proposal,edges,780,480)
                w=rect[2]-rect[0];h=rect[3]-rect[1]
                self.assertGreaterEqual(w,320);self.assertGreaterEqual(h,220)
                self.assertLessEqual(w,4096);self.assertLessEqual(h,4096)
    def test_frame_resize_keeps_font_pixel_size(self):
        source=Image.new('RGBA',(100,70))
        source.putpixel((20,15),(155,25,45,255))
        for dims in ((60,40),(150,90),(200,250)):
            preview=resize_drag_preview(source,*dims,'frame')
            self.assertEqual(preview.size,dims)
            self.assertEqual(preview.getpixel((20,15)),(155,25,45,255))
            if dims[0]>100:self.assertEqual(preview.getpixel((140,15)),(0,0,0,0))
    def test_proportional_preview_scales_both_axes(self):
        source=Image.new('RGBA',(20,10),(0,0,0,0))
        source.putpixel((10,5),(255,0,0,255))
        preview=resize_drag_preview(source,40,20,'proportional')
        self.assertEqual(preview.size,(40,20))
        self.assertGreater(preview.getpixel((20,10))[0],50)
    def test_positioning_grip_and_true_transparency_when_disabled(self):
        blank=Image.new('RGBA',(400,300),(0,0,0,0))
        guide=draw_positioning_guide(blank,'zh')
        self.assertGreater(guide.getpixel((8,150))[3],0)  # usable native hit strip
        self.assertEqual(guide.getpixel((200,150))[3],0)   # clear center
        # Positioning off: preserve truly clear RGBA in the idle viewport.
        idle=render_image(400,300,{'settings':{'language':'zh','active_background_opacity':0,'active_content_opacity':100},'positioning':False})
        self.assertEqual(idle.getpixel((8,150))[3],0)
    def test_local_scale_applied_to_final_repaint(self):
        text=(Path(__file__).with_name('member_native_overlay.py')).read_text()
        self.assertIn("snapshot['settings']=effective_settings(snapshot)",text)
        self.assertNotIn("if sizing_scale[0] is not None:\n            snapshot['settings']=effective_settings(snapshot)",text)
    def test_wm_sizing_never_calls_repaint(self):
        text=(Path(__file__).with_name('member_native_overlay.py')).read_text()
        sizing=text.split('if msg==WM_SIZING and sizing_origin[0] is not None:',1)[1].split('if msg==WM_EXITSIZEMOVE:',1)[0]
        self.assertNotIn('repaint(',sizing)
        self.assertNotIn('set_size(',sizing)
        self.assertIn('projected_resize_rect(',sizing)
        self.assertIn('local_scale_override[0]=final_scale',text)
        self.assertIn('if not drag_active[0] and current_size!=',text)
        self.assertIn('if sizechanged and not drag_active[0]:',text)
if __name__=='__main__':unittest.main()
