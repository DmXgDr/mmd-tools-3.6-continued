# MMD Tools 3.6 续更版 v3.1.1

**适用于 Blender 3.6。内置 MMD 桥与实验性本地物理支持 Windows x64。**

3.1.1 修复了覆盖安装旧版 MMD Tools 后，勾选启用时提示找不到 `rename_morph` 的问题。遇到这个报错，可以直接安装下面的修复包，再勾选启用。

- **内置 MMD 桥烘焙。** 已有动作，在「MMD → 场景设置」点击「一键使用内置MMD桥烘焙物理」。新导入的动作，在 VMD 导入窗口勾选「导入时用桥烘焙物理」。支持直接烘焙到 30 或 60 fps，完成后自动回到 Blender。
- **自动识别 VMD。** 选角色根空物体或网格可导入动作和表情，选骨架只换动作，选已绑定的 `.placeholder` 只换表情。镜头 VMD 可以自动交给活动相机。
- **制作工具。** 表情导出支持限幅，骨骼表情可以转成顶点表情。PMX 支持只导出可见网格，普通透视相机转成 MMD 相机后可保留可编辑曲线。
- **MMD-Station 仿本体物理（实验性）。** 可在 Blender 中预览角色自身的碰撞、烘焙到新动作，再切回原动作。长饰物碰撞后的摆动仍在改进。

### 安装

下载 `MMD-Tools-3.6-Continued-v3.1.1.zip`，在 Blender 的「编辑 → 偏好设置 → 插件 → 安装」中直接选择 ZIP，启用后重启。旧版续更版也可在插件偏好中检查更新。

[图文使用说明](https://github.com/DmXgDr/mmd-tools-3.6-continued/blob/v3.1.1/README.md) · [完整更新记录](https://github.com/DmXgDr/mmd-tools-3.6-continued/blob/v3.1.1/CHANGELOG.md)
