# Blender 3.6 的 VMD 加速组件

这两个可选的 Windows x64 组件只处理动作数据，不负责物理计算。dense36 用于批量处理桥烘焙的密集骨骼关键帧，cut36 用于移除瞬切缓冲区间。不能使用时会回到原有处理流程。

在 Visual Studio 2022 的 x64 Native Tools 命令提示符下，进入本目录，在工作副本中编译：

~~~bat
cl /nologo /LD /O2 /fp:precise /MT /utf-8 /std:c++17 /EHsc /DNOMINMAX dense.cpp tracks.cpp /link /machine:x64 /incremental:no /opt:ref /opt:icf /out:dense36.dll
cl /nologo /LD /O2 /fp:precise /MT /utf-8 /std:c++17 /EHsc /DNOMINMAX cut36.cpp /link /machine:x64 /incremental:no /opt:ref /opt:icf /out:cut36.dll
~~~

发布包已附编译好的 DLL。若重新编译，请用各自文件 SHA-256 的前 12 位小写十六进制作为文件名后缀（如 dense36_摘要.dll），仅把需要的两个 DLL 放到 mmd_tools/_vendor/，同步更新 core/vmd 下 dense_bridge.py、bridge_timing.py 和 bridge_buffer.py 中对应的完整摘要。不要发布编译过程中生成的临时文件。

重新打包后分别以 30、60 帧回导同一动作，核对骨骼曲线、末帧、表情和显隐。开启瞬切缓冲时还要核对删掉缓冲后总帧数不变。内置桥本身的源文件与构建说明见 mmd_tools/_vendor/quickvmd/runtime.zip 内的 QuickVMD-source。
