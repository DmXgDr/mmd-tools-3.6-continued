# MMD Tools 3.6 续更版

**v3.1.0 正式版 · Blender 3.6**　[下载插件 ZIP](https://github.com/DmXgDr/mmd-tools-3.6-continued/releases/download/v3.1.0/MMD-Tools-3.6-Continued-v3.1.0.zip) · [发布说明](https://github.com/DmXgDr/mmd-tools-3.6-continued/releases/tag/v3.1.0)

这是基于 MMD Tools 2.10.3 的非官方续更版。在 Blender 3.6 里就能导入 MMD 模型、动作和镜头，编辑后再导出。

## 这个版本能做什么？

| 功能 | 你可以怎么用 |
| --- | --- |
| **新增 · 内置 MMD 桥烘焙** | 在 Blender 里一键让后台 MMD 烘焙角色物理，直接得到 30 或 60 帧的动作。 |
| **新增 · 自动识别 VMD** | 动作、表情、镜头共用一个导入按钮。选中角色时拖入镜头，也会自动交给活动相机。 |
| **新增 · 表情、模型和相机制作** | 导出表情时可以限制嘴型幅度，把骨骼表情转为顶点表情，只导出可见网格。普通透视相机转为 MMD 相机后，运镜曲线仍可编辑。 |
| **新增 · 本地物理预览（实验性）** | 改完刚体和关节，可以在 Blender 中先试播一段，再决定是否烘焙。[看目前的效果](#local-physics) |
| 文件导入与预设 | 在 Windows 直接拖入 PMX、PMD、VMD、VPD。常用设置可以存为默认预设，角色动作可以连同目录里的音乐一起导入。 |
| 模型修复与整理 | 检查骨骼重名、修复旧模型的附加旋转、按贴图合并材质。刚体和关节较多的模型也能更快导入。 |
| 表情制作 | 切换表情的日文和英文名称，在当前帧给所有已绑定的表情一起打关键帧。 |

<a id="bridge-bake"></a>

## 内置 MMD 桥怎么烘焙物理？

Windows 64 位版已内置 MMD 9.32 和 MMDBridge。烘焙完成后，动作会自动回到 Blender。

### 已有动作

选中角色，按 **N → MMD → 场景设置**，点 **一键使用内置MMD桥烘焙物理**。在 Blender 改过关键帧也可以直接点，插件会把当前动作交给桥。

![已有动作的烘焙入口和动作来源提示](docs/images/bridge-existing.png)

### 新导入动作

选中角色，拖入动作 VMD，勾选 **导入时用桥烘焙物理**，再点导入。想做 60 帧，就把「动作时间轴」选为 **60 fps**，「物理采样率」保持自动，桥会直接按 60 帧烘焙。

![导入角色动作时勾选桥烘焙，直接烘焙到 60 帧](docs/images/motion-import.png)

<a id="bridge-speed"></a>

**为什么更快？** 照常选原 PMX 就行。后台只载入骨骼和物理需要的数据，跳过网格。模型载入快得多，生成 VMD 大约省三成时间，对照烘出的动作和表情一致。

<a id="start"></a>

## 安装与更新

1. 下载页里的 `MMD-Tools-3.6-Continued-v3.1.0.zip` 就是安装包，无需解压。
2. 在 Blender 打开 **编辑 → 偏好设置 → 插件 → 安装**，选中 ZIP，启用 **MMD Tools 3.6 续更版**，然后重启 Blender。

已装旧版续更版，可以展开插件偏好设置，点 **检查续更版更新 → 下载并安装更新**。

![续更版在线更新入口](docs/images/online-update.png)

<a id="motion-options"></a>

## 第一次导入

**模型和姿态**　在「文件 → 导入」选择对应格式，Windows 也可以直接拖入 3D 视图。模型选 PMX 或 PMD，姿态选 VPD。

![模型导入窗口，可以选择网格、骨架和物理](docs/images/model-import.png)

**动作、表情和镜头**　都选 VMD 导入。窗口会根据文件内容和选中的对象显示相应选项。

| 选中的对象 | 导入结果 |
| --- | --- |
| 角色根空物体或网格 | 有动作就换动作，有表情就换表情。只导入表情时会保留身体动作和没有打关键帧的手调表情。 |
| 角色骨架 | 只换骨骼动作，保留已有口型和表情。 |
| 已绑定的 `.placeholder` | 只导入表情，保留身体动作。 |
| 相机或上层 `MMD_Camera` | 导入镜头。选中角色拖入纯镜头 VMD，也会交给场景的活动相机。 |

这次只想导入，或手头已经有烘好的 30 帧 VMD？把「原 VMD 帧率」设为 30、「动作时间轴」选 60，就能按原时长放进 60 帧工程。[瞬切处理示例（从 4:48 开始）](https://www.bilibili.com/video/BV153411A7aT/?t=288)

<a id="presets"></a>

## 保存常用设置

在插件偏好里选「跟随工程」、30 fps 或 60 fps，还可以给两种帧率分别指定 VMD 导入预设。PMX、VPD 的导入导出也可以各存一套常用设置。

![工程帧率偏好及两套 VMD 导入预设](docs/images/preferences.png)

<a id="model-tools"></a>

## 模型调试与制作

**骨骼名称**　在 **N → MMD → 模型调试** 点「检查骨骼」，可以找出重名、超长和 VMD 无法识别的名字。点「修复骨骼」会修改模型里的 MMD 日文骨名，支持撤销。

![模型调试里的骨骼名称检查与修复](docs/images/bone-check.png)

**附加旋转**　旧模型的骨骼跟着父骨转动时出现异常，可以在「模型设置」点「修复旧模型赋予亲」。[rint 的说明（一）](https://www.bilibili.com/opus/1131140862183473152) · [说明（二）](https://www.bilibili.com/opus/1136168885950611460)

**材质和贴图**　选中网格，在「转换为 Blender 材质」旁可以按贴图合并材质。导出 PMX 时可选仅导出可见网格，也能指定贴图子目录。

**表情**　导出 VMD 时可以按形态键范围限制嘴型大小。想把骨骼表情做成可以编辑的顶点表情，也可以从变形工具里转换。[表情转换说明](docs/MORPH_CONVERSION.md)

## 作者与来源

**sugiany / UuuNyaa / rintrint / MMD Tools 贡献者 / 晓光忆时**

本版在 Blender 3.6 的原版基础上移植了部分高版本功能，由晓光忆时维护。[MMD Tools 原项目](https://github.com/MMD-Blender/blender_mmd_tools) · [移植来源](docs/UPSTREAM.md) · [第三方组件](docs/第三方组件.md) · [许可证](LICENSE) · [更新记录](CHANGELOG.md)

<a id="local-physics"></a>

## MMD-Station仿mmd本体物理（实验性）

原项目 [AliciaSource/MMD-Station](https://github.com/AliciaSource/MMD-Station)

在 **N → MMD → 模型设置**，点「修复旧模型赋予亲」下方的同名按钮。可以先预览一段，满意后烘成新的骨架动作，也可以随时恢复原动作。

![模型设置中的实验性物理入口和预览按钮](docs/images/local-physics.png)

目前能模拟角色自身的刚体碰撞，多数裙摆和饰物的摆动已接近 MMD 本体。长发、披肩碰撞后甩动的方向仍可能有差别，角色之间的碰撞也尚未支持。[本地物理使用说明](docs/MMD932物理实验版.md)
