"""Background Blender entry point. Reads an isolated snapshot and emits only channel samples."""

from pathlib import Path
import json
import sys
import traceback


def main(folder):
    import addon_utils
    import bpy

    addon_dir = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(addon_dir))
    addon_utils.enable("mmd_tools", default_set=True)
    import mmd_tools

    if (
        Path(mmd_tools.__file__).resolve().parent != addon_dir / "mmd_tools"
        or not addon_utils.check("mmd_tools")[1]
    ):
        raise RuntimeError("背景进程未能载入同版本 MMD Tools")
    if not hasattr(bpy.types.Object, "mmd_camera"):
        raise RuntimeError("MMD Tools 注册未完成")
    req = json.loads((folder / "request.json").read_text("utf8"))
    bpy.ops.wm.open_mainfile(filepath=str(folder / "snapshot.blend"), load_ui=False, use_scripts=False)
    win = bpy.context.window
    win.scene = bpy.data.scenes[req["scene"]]
    win.view_layer = win.scene.view_layers[req["layer"]]
    root = win.scene.objects[req["root"]]
    from mmd_tools.core.model import Model

    arm = Model(root).armature()
    if (
        arm.animation_data
        and arm.animation_data.action == root.mmd_root.physics932_result
        and root.mmd_root.physics932_result
    ):
        from mmd_tools.operators.physics932 import restore_source

        restore_source(root, arm)
    if req.get("reference"):
        from mmd_tools.core.physics932 import sample_reference

        sample_reference(win.scene, root, req["start"], req["end"], folder, req["reference"])
    else:
        from mmd_tools.core.physics932 import sample

        sample(win.scene, root, req["start"], req["end"], folder, req.get("preview_stride", 0))


if __name__ == "__main__":
    folder = Path(sys.argv[-1])
    try:
        main(folder)
    except Exception:
        (folder / "error.txt").write_text(traceback.format_exc(), "utf8")
        raise
