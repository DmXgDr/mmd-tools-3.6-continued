"""Portable regression tests for composed VMD display/IK records (no Blender)."""
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'mmd_tools/core/vmd'))
from bridge_timing import restore_display, native_input, split_character, counted


def event(frame, show, *ik):
    return struct.pack('<IBI', frame, show, len(ik)) + b''.join(struct.pack('<20sB', n, v) for n, v in ik)


class BridgeDisplayTest(unittest.TestCase):
    def test_missing_track_keeps_bridge(self):
        raw = [event(0, 1, (b'foot', 0))]
        self.assertEqual(restore_display([], raw, 30, 60), raw)

    def test_unchanged_keys_and_baked_ik(self):
        authored = [event(51, 0, (b'foot', 1)), event(50, 1), event(0, 1), event(106, 1)]
        raw = [event(0, 1, (b'foot', 0)), event(105, 1, (b'hand', 1))]
        foot, hand = (b'foot', 0), (b'hand', 1)
        self.assertEqual(restore_display(authored, raw, 30, 60), [
            event(0, 1, foot), event(100, 1, foot), event(102, 0, foot),
            event(105, 0, foot, hand), event(212, 1, foot, hand)])

    def test_downsample_and_default_before_first_key(self):
        self.assertEqual(restore_display([event(7, 0), event(9, 1), event(10, 0), event(12, 1)],
                                        [], 60, 30), [event(0, 1), event(4, 0), event(5, 0), event(6, 1)])

    def test_private_motion_holds_through_last_display(self):
        header = b'Vocaloid Motion Data 0002'.ljust(50, bytes(1))
        bone = struct.pack('<15sI92x', b'root', 5)
        authored = [event(0, 1, (b'foot', 0)), event(19, 0)]
        data = header + counted(bone, 111) + bytes(16) + struct.pack('<I', 2) + b''.join(authored)
        blocks, props = split_character(native_input(data, 30))
        self.assertEqual(props, [event(0, 1, (b'foot', 0))])
        self.assertEqual(list(struct.iter_unpack('<15xI92x', blocks[0])), [(5,), (19,)])
        self.assertEqual(split_character(data)[1], authored)

    def test_odd_source_tick_and_hidden_tail(self):
        self.assertEqual(restore_display([event(0, 1), event(107, 0)], [event(113, 1)], 60, 60),
                         [event(0, 1), event(107, 0), event(113, 0)])


if __name__ == '__main__':
    unittest.main()
