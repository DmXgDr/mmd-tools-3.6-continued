"""Factory-startup Blender 3.6. No external models, audio, MMD or solver required."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import runpy
import sys
import wave

import bpy
import addon_utils

from mmd_tools import audio_transfer as audio
from mmd_tools.core import bake_sources as sources
from mmd_tools.operators import bridge_bake as bridge

fixtures = runpy.run_path(str(Path(__file__).with_name("test_local_3133.py")))
select = fixtures["select"]


def test(folder):
    a, arm, mesh = fixtures["role"]("A")
    b, _, _ = fixtures["role"]("B")
    body = fixtures["motion"](folder, "body", face=[(0, 1), (12, 0)])
    face = fixtures["motion"](folder, "face", None, [(0, .75), (10, .25)])
    assert a.mmd_root.bridge_cut_buffer
    a.mmd_root.bridge_cut_buffer = False
    assert not a.mmd_root.bridge_cut_buffer and b.mmd_root.bridge_cut_buffer

    def load(target, path, **kwargs):
        select(target)
        result = bpy.ops.mmd_tools.import_vmd(
            filepath=str(path), bridge_bake=False, use_NLA=False, import_motion_audio=False,
            convert_to_60fps=False, margin=0, update_scene_settings=False, **kwargs)
        assert result == {"FINISHED"}

    # Use a job stub only for the job identity. Imports and F-curves are real.
    assert not bridge._job
    job = dict(root=a, scene=bpy.context.scene, before=bridge.signature(a), options={}, recipe={})
    bridge._job = job
    try:
        load(b, body)
        b_signature = bridge.signature(b)
        assert "bridge_keep_morphs" not in job["options"]
        load(a, face)
        assert job["options"]["bridge_keep_morphs"] and job["before"] == bridge.signature(a)
        facial = mesh.data.shape_keys.animation_data.action
        select(b)
        bridge.apply_result(bpy.context, a, str(body), str(body), job["options"])
        assert mesh.data.shape_keys.animation_data.action == facial
        assert bpy.context.active_object == b and bridge.signature(b) == b_signature
        assert a["_bridge_composite"]
    finally:
        bridge._job = None

    ad = arm.animation_data
    baked = ad.action
    assert baked.get(sources.BRIDGE) and sources.station_blocker(a, arm)
    # This forces a partial Action copy during pose replacement.
    arm.keyframe_insert(data_path="location", index=0, frame=3)
    baked.use_fake_user = True
    load(a, body)
    assert not sources.station_blocker(a, arm) and baked.get(sources.BRIDGE)
    assert ad.action.fcurves.find("location", index=0)
    track = ad.nla_tracks.new()
    strip = track.strips.new("bridge", 1, baked)
    assert sources.station_blocker(a, arm)
    track.mute = True
    assert not sources.station_blocker(a, arm)
    track.mute = False
    strip.action = ad.action.copy()
    strip.action[sources.STATION] = True
    assert sources.bridge_blocker(arm, replace=True)
    strip.mute = True
    assert not sources.bridge_blocker(arm)
    ad.nla_tracks.remove(track)

    # A user edit before an expression import must still block auto-apply.
    job = dict(root=a, scene=bpy.context.scene, before=bridge.signature(a), options={}, recipe={})
    bridge._job = job
    try:
        ad.action.fcurves[0].keyframe_points[0].co.y += 1
        load(a, face)
        assert job["before"] != bridge.signature(a) and "bridge_keep_morphs" not in job["options"]
    finally:
        bridge._job = None

    def silent(name, seconds):
        path = folder / (name + ".wav")
        with wave.open(str(path), "wb") as f:
            f.setnchannels(1)
            f.setframerate(8000)
            f.setsampwidth(2)
            f.writeframes(bytes(int(seconds * 16000)))
        return str(path)

    def choose(rate):
        op = SimpleNamespace(motion_audio_choice="AUTO", bridge_source_rate=rate)
        return audio.resolve_motion_audio(op, [str(body)])

    slow = silent("slow", 3.33)
    fast = silent("fast", 1.67)
    assert choose("30") == slow and choose("60") == fast
    silent("also", 3.4)
    assert choose("30") is None
    named = silent("body", 7)
    assert choose("30") == named


if __name__ == "__main__":
    assert bpy.app.background and "--factory-startup" in sys.argv and not bpy.data.filepath
    assert bpy.app.version[:2] == (3, 6) and addon_utils.check("mmd_tools")[1]
    with TemporaryDirectory() as tmp:
        test(Path(tmp))
    print("BAKE_ROUTING_PASS", flush=True)
