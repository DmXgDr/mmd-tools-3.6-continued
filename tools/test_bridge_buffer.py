"""Run with Python 3.10+: cut detection, private time and delivered timestamps."""
import math
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mmd_tools'))
from core.vmd import bridge_buffer as buf
from core.vmd import bridge_timing as t

def bone(name, tick, x, angle=0, curve=t._LINEAR_ON):
    rad = math.radians(angle)*.5
    return struct.pack('<15sI7f64s', name, tick, x, 0, 0, 0, math.sin(rad), 0, math.cos(rad), curve)


def jump(name=b'body', tick=10, x=20, angle=0):
    return [bone(name, f, x if f>=tick else 0, angle if f>=tick else 0)
            for f in (0, tick-1, tick, tick+12)]


def prop(tick, flag, name, ik):
    return struct.pack('<IBI20sB', tick, flag, 1, name, ik)


def vmd(bones, morphs=(), props=()):
    head = b'Vocaloid Motion Data 0002'.ljust(50,b'\0')
    face = b''.join(struct.pack('<15sIf',b'blink',tick,weight) for tick,weight in morphs)
    return (head + t.counted(b''.join(bones),111) + t.counted(face,23) +
            bytes(12) + struct.pack('<I',len(props)) + b''.join(props))


def poses(block, name=b'body'):
    return {tick:x for nm,tick,x in struct.iter_unpack('<15sIf88x',block)
            if nm.split(b'\0')[0]==name}


class CutBufferTest(unittest.TestCase):
    def test_continuous_or_morph_only_no_op(self):
        raw = vmd([bone(b'body',i,i*.6) for i in range(40)], [(0,0),(8,0),(9,1),(38,1)])
        self.assertFalse(buf.plan(raw,30))
        self.assertIs(buf.insert(raw,[]),raw)
        self.assertEqual(buf.plan(vmd([], props=[prop(5,0,b'ik',0)]),30),[])

    def test_shared_jump_is_one_window(self):
        raw = vmd(list(reversed(jump(x=.125) + jump(b'hand',x=0,angle=170) + jump(b'center'))))
        cuts = buf.plan(raw,30)
        self.assertEqual(cuts,[buf.Buffer(10,50,False)])
        self.assertEqual(buf.plan(vmd(jump(x=.125)),30)[0].frames,30)
        self.assertTrue(30 < buf.plan(vmd(jump(x=0,angle=80)),30)[0].frames < 50)

    def test_unmatched_names_and_dynamic_bones_do_not_trigger(self):
        model = dict(bones=[SimpleNamespace(name='body')],rigids=[SimpleNamespace(mode=1,bone=0)])
        self.assertFalse(buf.plan(vmd(jump()+jump(b'unknown')),30,model))
        model['rigids'][0].mode=0
        self.assertEqual(len(buf.plan(vmd(jump()),30,model)),1)

    def test_pulse_and_sign_flip_do_not_trigger(self):
        pulse = [bone(b'body',n,x) for n,x in [(0,0),(9,0),(10,40),(11,0),(40,0)]]
        self.assertFalse(buf.plan(vmd(pulse+jump(b'other',x=0,angle=360)),30))

    def test_ease_settle_and_unchanged_source(self):
        data = vmd(jump(),[(0,0),(22,1)],[prop(10,0,b'ik',0)])
        src = bytes(bytearray(data))
        cuts = buf.plan(data,30)
        expanded, props = t.split_character(buf.insert(data,cuts))
        self.assertEqual(data,src)
        body=poses(expanded[0])
        self.assertEqual(body,{0:0,9:0,10:0,50:20,60:20,72:20})
        key=next(k for k in t.records(expanded[0],111) if struct.unpack_from('<I',k,15)[0]==50)
        self.assertLess(t.bezier_weight(key[47:],0,.25),.25)
        self.assertGreater(t.bezier_weight(key[47:],0,.75),.75)
        weights=dict(struct.iter_unpack('<15xIf',expanded[1]))
        self.assertAlmostEqual(weights[9],9/22)
        self.assertAlmostEqual(weights[60],10/22)
        self.assertEqual(t._property_frame(props[0]),50)
        blocks, restored = buf.remove(expanded,props,cuts,30)
        self.assertEqual(poses(blocks[0]),{0:0,9:0,10:20,22:20})
        self.assertEqual(restored,[prop(10,0,b'ik',0)])

    def test_sparse_bezier_not_stretched(self):
        curve = t._pack_curve([(26,5,90,115)]*4,b'\0\0')
        smooth = [bone(b'other',0,0),bone(b'other',50,10,curve=curve)]
        data = vmd(jump()+jump(b'otherCut',tick=30)+smooth)
        cut = buf.plan(data,30)
        block = t.split_character(buf.insert(data,cut))[0][0]
        keys = {struct.unpack_from('<I',r,15)[0]:r for r in t.records(block,111)
                if r[:15].rstrip(b'\0')==b'other'}
        for n in range(51):
            m=n+50*(n>=10)+50*(n>=30)
            if m in keys:
                key=keys[m]
            else:
                a=max(k for k in keys if k<m)
                b=min(k for k in keys if k>m)
                key=t._interpolate_bone(keys[a],keys[b],(m-a)/(b-a),m)
            self.assertAlmostEqual(struct.unpack_from('<f',key,19)[0],
                                   10*t.bezier_weight(curve,0,n/50),delta=.035)

    def test_two_windows_and_preroll_60(self):
        cuts=[buf.Buffer(5,30,False),buf.Buffer(15,50,False)]
        # A fake dense bridge result: sample X stores the pre-trim timestamp.
        raw=vmd([bone(b'body',n,n) for n in range(2*(9+30+80+4)+1)])
        blocks,props=t.trimmed_tracks(raw,18)
        out,_=buf.remove(blocks,props,cuts,60)
        keys=poses(out[0])
        self.assertEqual(sorted(keys),list(range(69)))
        for n,x in keys.items():
            self.assertEqual(x,n+18+60*(n>=10)+100*(n>=30))

    def test_odd_even_same_native_window(self):
        hints={}
        data=vmd(jump(b'odd',19)+jump(b'even',20)+[bone(b'other',0,0),bone(b'other',32,10)])
        cuts=buf.plan(data,60,half_steps=hints)
        self.assertEqual(cuts,[buf.Buffer(10,50,True)])
        data=vmd([bone(name,n,x) for name in (b'odd',b'even',b'other')
                  for n,x in [(0,0),(18,0),(19,0),(100,20),(119,20),(121,20)]])
        blocks,props=t.split_character(data)
        out,_=buf.remove(blocks,props,cuts,60,hints)
        for name,mid in [(b'odd',20),(b'even',0),(b'other',10)]:
            result=poses(out[0],name)
            self.assertEqual([result[n] for n in (18,19,20)],[0,mid,20])

    def test_sparse_output_and_ik_merge(self):
        data=vmd([bone(b'body',0,0),bone(b'body',9,0),bone(b'body',51,20)],
                 props=[prop(0,1,b'a',1),prop(52,1,b'a',0),prop(60,1,b'b',1)])
        block,props=t.split_character(data)
        out,switches=buf.remove(block,props,[buf.Buffer(10,50,False)],30)
        self.assertEqual(poses(out[0]),{0:0,9:0,10:20})
        self.assertEqual([t._property_frame(x) for x in switches],[0,10])
        self.assertEqual(struct.unpack_from('<I',switches[-1],5)[0],2)
        self.assertEqual([switches[-1][29],switches[-1][50]],[0,1])

    def test_invalid_window_not_written(self):
        with self.assertRaises(ValueError):
            buf.insert(vmd(jump()),[buf.Buffer(10,29,False)])


if __name__ == '__main__':
    unittest.main()
