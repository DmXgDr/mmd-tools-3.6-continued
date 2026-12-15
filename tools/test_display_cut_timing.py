"""Blender 3.6 regression. Enable mmd_tools before running; no external model required."""
import struct
from pathlib import Path
from tempfile import TemporaryDirectory

from mmd_tools.core.model import Model
from mmd_tools.core.vmd.importer import VMDImporter


def write_display(path, events):
    header = b'Vocaloid Motion Data 0002'.ljust(50, bytes(1))
    path.write_bytes(header + bytes(20) + struct.pack('<I', len(events))
                     + b''.join(struct.pack('<IBI', f, v, 0) for f, v in events))


def check(root, path, want, **options):
    imp = VMDImporter(str(path), frame_origin=0, sections={'property'}, **options)
    assert imp.assign(root)
    fc = root.animation_data.action.fcurves.find('mmd_root.show_meshes')
    assert [(p.co.x, p.co.y) for p in fc.keyframe_points] == want
    assert all(p.interpolation == 'CONSTANT' for p in fc.keyframe_points)


def test(folder):
    root = Model.create('visibility cut', add_root_bone=True).rootObject()
    raw, intermediate = folder / 'source.vmd', folder / 'bridge.vmd'
    events = [(0, 1), (50, 1), (51, 0), (106, 1), (119, 1)]
    write_display(raw, events)
    normal = [(t * 2, v) for t, v in events]
    fixed = [(0, 1), (100, 1), (101, 0), (211, 1), (238, 1)]
    check(root, raw, normal, convert_to_60fps=True)
    check(root, raw, fixed, convert_to_60fps=True, repair_bone_cuts=True)
    write_display(intermediate, normal)
    check(root, intermediate, normal, convert_to_60fps=True, source_rate=60, repair_bone_cuts=True)
    check(root, intermediate, fixed, convert_to_60fps=True, source_rate=60, repair_bone_cuts=True,
          cut_source_path=str(raw), cut_source_rate=30)
    odd = [(0, 1), (9, 0), (10, 1)]
    write_display(raw, odd)
    write_display(intermediate, [(0, 1), (5, 1)])
    check(root, intermediate, odd, convert_to_60fps=True, repair_bone_cuts=True,
          source_rate=30, cut_source_path=str(raw), cut_source_rate=60)
    check(root, raw, odd, convert_to_60fps=True, source_rate=60, repair_bone_cuts=True)
    print('PASS display cut timing')


if __name__ == '__main__':
    with TemporaryDirectory() as temp:
        test(Path(temp))
