"""Bounded, local-only diagnostics. No raw log, paths, exceptions or scene data are exported."""
import datetime
import functools
import os
from pathlib import Path
import re
import struct
import shutil
import sys
import tempfile
import time

PRODUCT = 'MMD Tools 3.6 续更版'
RELEASE = '3.1.5'
PREFIX = 'MMD-Tools-36'
OP = 'mmd_tools.export_error_log'
_text = ''
_notice = ''
_group = ''
_saved = None
_phase = (
    '准备 MMDBridge', '正在准备模型并导出当前动作', '正在将 Blender 中的角色动作导出为 VMD', '正在从工程副本导出骨架和物理',
    '后台转换 PMD 模型', '准备原模型', '校验动作', '正在检测骨骼瞬切', '使用上次结果',
    '启动后台 MMD', '等待 MMD 主窗口', '确认 MMD 后台窗口已隐藏', '等待 MMD 操作面板',
    '载入模型', '已准备好原模型', '载入 VMD 动作', '准备烘焙', '设置临时 AVI 尺寸',
    '烘焙第', '正在使用兼容方式重新烘焙', '正在移除瞬切缓冲帧', '处理烘焙结果', '保存 VMD', '烘焙完成',
)
# Match a known diagnostic, never copy the rest of a line (filenames, tokens, URLs).
_causes = (
    ('Direct3D::Init CreateDevice Failed', 'Direct3D 设备创建失败'),
    ('Failed to install CBT hook', '后台窗口初始化失败（CBT）'),
    ('DLL load failed', '无法加载 DLL 或其依赖'),
    ('No module named', '缺少 Python 模块'), ('cannot import name', '模块接口不匹配，检查是否混装新旧文件'),
    ('bad magic number', 'Python 缓存版本不兼容'), ('不是有效的 Win32', '二进制架构不匹配'),
    ('BadZipFile', '运行包 ZIP 损坏'), ('CRC-32', '压缩文件校验失败'),
    ('拒绝访问', '访问被拒绝'), ('Permission denied', '权限不足或文件被占用'),
    ('No space left', '磁盘空间不足'), ('找不到', '找不到文件或组件'), ('No such file', '文件或路径不存在'),
    ('路径太长', '路径过长'), ('file name too long', '路径过长'),
    ('内置桥运行包', '内置桥运行包校验失败'), ('Blender Python', '检查 Blender Python 及桥运行包'),
    ('桥版本不匹配','内置桥版本不匹配'), ('没有接受采样','采样帧率设置失败'),
    ('超时', '操作超时'), ('没有响应','后台启动超时'), ('没有产生新帧','采样长时间无进度'),
    ('MMD 已提前退出','MMD 提前退出'), ('后台进程异常退出','工作进程异常退出'),
    ('后台 MMD 意外退出','工作进程异常退出'), ('无法暂停 MMD 物理', '无法暂停 MMD 物理'),
    ('未确认第 0 帧','MMD 未确认第 0 帧'),
    ('时间轴已离开第 0 帧','开始采样前时间轴已离开第 0 帧'),
    ('无法在第 0 帧启用','第 0 帧物理初始化失败'),
    ('场景帧率已更改','烘焙期间修改了工程帧率，跳过自动回导'),
    ('场景或视图层已切换','烘焙期间切换了场景或视图层，跳过自动回导'),
    ('角色骨架已更改','烘焙期间修改了骨架，跳过自动回导'),
    ('角色动画已更改','烘焙期间修改了动作，跳过自动回导'),
    ('后台 Blender 加载了其他版本','后台 Blender 加载了其他版本的 MMD Tools'),
    ('没有匹配该角色的骨骼动作','VMD 骨骼与当前角色不匹配'),
    ('角色含重名的 MMD 骨骼','角色有重名骨骼，无法可靠回导'),
    ('对应多个骨骼','VMD 骨骼名称有多种对应关系'),
    ('同名表情具有不同动画','多个网格的同名表情动画不同'),
    ('当前角色没有可导出','没有可导出的动作关键帧'),
    ('工程副本中找不到原角色或视图层','工程副本中找不到原角色或视图层'),
    ('角色动作已清空','角色动作已清空，请先导入动作'),
    ('没有找到原模型','没有找到原模型'),
    ('无法安全读取这个 PMX','无法读取 PMX 物理数据'),
    ('采样帧数不完整','采样帧数不完整'),
    ('没有骨骼关键帧', '没有骨骼关键帧'), ('骨骼数据不完整','VMD 骨骼记录截断'),
    ('文件已变更', '输入文件在处理期间有改动'), ('无法读取','文件或数据无法读取'),
    ('骨骼名称', '骨骼名称或绑定不匹配'), ('实时物理','角色仍在使用实时物理'),
    ('物体模式', '需要物体模式'), ('视图层','检查原视图层和角色'),
    ('场景', '检查场景或角色状态'), ('VMD 已保存','VMD 已生成，检查回导条件'),
    ('SSL','网络证书或 TLS 连接失败'), ('timed out','请求超时'), ('校验失败','校验失败'), ('HTTP 403','HTTP 403'), ('HTTP 404','HTTP 404'), ('GitHub','检查 GitHub 连接或访问权限'),
    ('编码','检查文件编码'), ('codec','编码或解码失败'), ('解码','解码失败'),
    ('0xC0000135','进程缺少运行库或 DLL'), ('0xC000007B','可执行文件或依赖位数不匹配'),
    ('0xC0000005','进程访问内存异常'), ('0xC0000142','动态链接库初始化失败'),
    ('文件格式不正确','文件格式无效'), ('文件格式无效','文件格式无效'),
    ('未完成导入','导入器没有完成回导'), ('工程或角色动画已变动','工程或角色在烘焙期间已改变'),
    ('VMD 文件头','VMD 文件头无效或不完整'), ('VMD 轨道','VMD 轨道无效或不完整'),
    ('IK 轨道','显示或 IK 轨道不完整'), ('无效的 VMD','VMD 文件无效'),
    ('PMX 文件头','PMX 文件头无效'), ('PMD 文件头','PMD 文件头无效'),
    ('MMD 启动对话框','MMD 启动出现对话框'), ('出现运行库错误','载入文件时发生运行库错误'),
    ('后台 MMD 启动失败','后台启动失败'), ('没有接受临时 AVI 尺寸','桥临时 AVI 尺寸设置异常'),
    ('未读到完整的预热动作','预热动作不完整'), ('没有完整读入瞬切缓冲','瞬切缓冲载入不完整'),
    ('没有骨骼动作','检查角色骨骼动作'), ('角色还没有动作','找不到角色原动作'),
    ('骨骼关键帧的动作','需要角色骨骼动作'), ('缺少 Blender Python','检查插件完整性'),
    ('已有烘焙任务','前一个任务尚未结束'), ('原导入目标已移除','原导入目标不可用'),
    ('无法写入插件目录','插件目录不可写'), ('安装包已损坏','安装包损坏'),
    ('身份验证失败','账户验证、访问权限或请求次数受限'), ('仓库需要','检查仓库访问权限'),
    ('安装包版本与发行版本不一致','安装包版本与发行版本不一致'), ('HTTP 401','HTTP 401'),
    ('HTTP 429','请求次数受限'), ('HTTP 502','网络网关异常'), ('HTTP 503','网络服务暂不可用'),
    ('InvalidFileError','文件格式无效'), ('UnsupportedVersionError','文件版本不支持'),
)
_codes = {2:'找不到文件',3:'路径不存在',5:'拒绝访问',13:'无法访问文件',28:'空间不足',32:'文件正在使用',
          112:'磁盘空间不足',126:'模块或依赖缺失',127:'缺少入口点',193:'二进制格式或位数错误',
          206:'路径过长',740:'操作要求更高权限',1114:'DLL 初始化失败',1460:'操作超时'}
_stack_names = frozenset(('__init__ auto_load physics932 worker bridge_bake jobs bridge_model bridge_motion_names '
    'standby prepare_motion prepare_pmd prepare_scene_model bridge_snapshot bridge_buffer bridge_timing '
    'fileio importer exporter model bake_mesh dense_bridge update_service addon_updater update_ui '
    'preset_store preset_ui vmd_profiles audio_transfer import_transaction import_options subprocess '
    'pathlib shutil zipfile tempfile addon_utils json decoder compat operators drop_handler').split())
_trace = re.compile(r'File "([^"\n]{1,1600})", line (\d{1,7})(?:, in ([a-zA-Z_][a-zA-Z_0-9]{0,80}))?')
_kind = re.compile(r'^(?:[\w.]+\.)?([A-Za-z_]\w{0,48}(?:Error|Exception|Exit)|BadZipFile|TimeoutExpired|error):',re.M)
_win = re.compile(r'\[(WinError|Errno) (-?[0-9]{1,9})\]')
_hex = re.compile(r'0x[Cc8][0-9a-fA-F]{7}\b')

def _emit(seq,value):
    if value and value not in seq and len(seq)<32:seq.append(value)

def _frame(path,num,name):
    stem=Path(path.replace('\\','/')).stem
    return '%s.py:%s %s'%(stem if stem in _stack_names else '其他模块',num,
                           name if stem in _stack_names and name and re.fullmatch(r'[a-zA-Z_]\w{0,79}',name) else '')

def _tail(path):
    try:
        with path.open('rb') as stream:
            stream.seek(max(0,os.fstat(stream.fileno()).st_size-49152))
            return stream.read(49152).decode('utf-8','replace')
    except OSError:
        return ''

def _saved_dir():
    import bpy
    if PREFIX=='MMD-Bridge' and hasattr(bpy.utils,'extension_path_user'):
        path=bpy.utils.extension_path_user(__package__,path='diagnostics',create=True)
    else:
        path=bpy.utils.user_resource('DATAFILES',path='MMDBridge/日志',create=True)
    if not path: raise OSError('没有可用的插件数据目录')
    return Path(path)

def save(path,body):
    """A failed export must never truncate an existing file."""
    path=Path(path)
    if path.suffix.lower()!='.log':raise ValueError('请选择 .log 文件')
    staging=None
    try:
        with tempfile.NamedTemporaryFile(dir=str(path.parent),prefix='.mmd-diagnostic-',suffix='.tmp',
                                         mode='w',encoding='utf-8-sig',delete=False) as f:
            staging=Path(f.name)
            f.write(body)
        os.replace(staging,path)
    finally:
        if staging:
            try:staging.unlink(missing_ok=True)
            except OSError:pass

def _remember(body):
    for get_dir in (_saved_dir,lambda: Path(tempfile.gettempdir())):
        try:
            path=get_dir()/(PREFIX+'-latest.log')
            save(path,body)
            return path
        except Exception:
            pass
    return None

def _report(stage,error,job,state,options):
    import bpy
    now=datetime.datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S %z')
    version=sys.getwindowsversion() if sys.platform=='win32' else None
    system=('Windows %s.%s build %s'%(version.major,version.minor,version.build)) if version else sys.platform
    rows=[PRODUCT+' · 错误日志  /  '+RELEASE, '时间：'+now, '步骤：'+stage,
          '环境：%s / %s 位 / Blender %s / Python %s'%(system,struct.calcsize('P')*8,
              '.'.join(map(str,bpy.app.version[:3])),sys.version.split()[0])]
    symptoms=[];stack=[];phases=[];kinds=[];codes=[]
    def note_code(label,value):
        if type(value) is int:
            _emit(codes,('%s %s %s'%(label,value,_codes.get(value,''))).rstrip())
    def inspect(line):
        if not isinstance(line,str):return
        text=line[-49152:]
        for key,label in _causes:
            if key in text:_emit(symptoms,label)
        for k,v in _win.findall(text):note_code(k,int(v))
        for h in _hex.findall(text):_emit(codes,h)
        for k in _kind.findall(text):_emit(kinds,k)
        for path,num,func in _trace.findall(text)[-12:]:_emit(stack,_frame(path,num,func))
        for line in text.splitlines():
            line=line.removeprefix('重新启动后台 MMD · ')
            for phase in _phase:
                if line.startswith(phase):
                    s='物理采样' if phase=='烘焙第' else phase
                    if '（兼容模式）' in line:s+='(兼容)'
                    if '（独立桌面）' in line:s+='(独立桌面)'
                    if not phases or phases[-1]!=s:phases.append(s)
                    break
    exc=error
    for _ in range(4):
        if not isinstance(exc,BaseException):break
        typ=type(exc).__name__
        if re.fullmatch('[a-zA-Z_][a-zA-Z_0-9]{0,55}',typ):_emit(kinds,typ)
        if typ in ('UnsupportedVersionError','InvalidFileError','BadZipFile'):inspect(typ)
        note_code('WinError',getattr(exc,'winerror',None))
        note_code('Errno',getattr(exc,'errno',None))
        if isinstance(exc,ImportError):
            mod=getattr(exc,'name',None)
            if isinstance(mod,str) and re.fullmatch(r'(mmd_tools|bpy|numpy|mathutils|_ctypes|bl_ext)(\.[a-zA-Z_0-9]+)*',mod):
                _emit(symptoms,'导入模块：'+mod[:100])
            if 'rename_morph' in str(exc):_emit(symptoms,'缺少接口：rename_morph')
        tb=exc.__traceback__
        while tb:
            code=tb.tb_frame.f_code
            _emit(stack,_frame(code.co_filename,tb.tb_lineno,code.co_name))
            tb=tb.tb_next
        inspect(str(exc))
        exc=exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    if isinstance(error,str):inspect(error)
    if job:
        folder=job.get('folder')
        proc=job.get('process')
        rc=getattr(proc,'returncode',None)
        if proc and getattr(proc,'_bridge_root',None):rows.append('本次尝试接管预载任务')
        if type(rc) is int:
            rows.append('工作进程退出码：%d / 0x%08X'%(rc,rc&0xffffffff))
            if rc:inspect('0x%08X'%(rc&0xffffffff))
        if job.get('started_at'):rows.append('用时：%.2f 秒'%max(0,time.monotonic()-job['started_at']))
        if folder:
            for file in ('worker.log','helper.log','preload.log','native.log','error.txt'):
                log=_tail(Path(folder)/file)
                if log:
                    rows.append('已分析：'+file)
                    inspect(log)
        if not phases:inspect(job.get('phase'))
        inspect(job.get('forced_error') or job.get('startup_error'))
    if state:
        inspect(state.get('message'))
        capture=state.get('capture') or {}
        facts=[]
        for key in ('mode','expected','ticks','direct','early_presents'):
            if isinstance(capture,dict) and type(capture.get(key)) is int:facts.append('%s=%d'%(key,capture[key]))
        for key in ('prepared_model','reused','recovered','overlap','done','error'):
            if type(state.get(key)) is bool:facts.append('%s=%d'%(key,state[key]))
        if facts:rows.append('后台状态：'+'，'.join(facts))
    safe=[]
    for key in ('rate','source_rate','preroll','tail','cut_buffer','file_import','allow_preload','model_export','edit','include_morphs','prefer_compat'):
        val=options.get(key)
        if key in ('edit','model_export') and key in options:val=bool(val)
        if type(val) in (int,bool) and abs(val)<=10000000:safe.append('%s=%d'%(key,val))
    if safe:rows.append('任务参数：'+'，'.join(safe))
    for key in ('model','input','motion'):
        path=options.get(key)
        if isinstance(path,str):
            rows.append('%s：%d 字符；非 ASCII：%s'%(key,len(path),'否' if path.isascii() else '是'))
    worker=Path(__file__).parent/'_vendor/quickvmd'
    flags={'python.exe':Path(sys.prefix)/'bin/python.exe','worker.py':worker/'worker.py','runtime.zip':worker/'runtime.zip'}
    rows.append('运行文件：'+'，'.join(k+(' 存在' if p.is_file() else ' 缺失') for k,p in flags.items()))
    try:
        work=Path(job['folder']) if job and job.get('folder') else Path(tempfile.gettempdir())
        space=shutil.disk_usage(work).free
        rows.append('临时盘余量：'+('不足 100 MB' if space<100*1024**2 else ('不足 1 GB' if space<1024**3 else '至少 1 GB')))
    except Exception:
        pass
    if phases:rows.append('后台进度：'+' → '.join(phases[-16:]))
    if kinds:rows.append('异常类型：'+' / '.join(kinds))
    if codes:rows.append('错误码：'+'；'.join(codes))
    if symptoms:rows.append('诊断线索：'+'；'.join(symptoms[:10]))
    if stack:rows.extend(['调用位置（不含源码）：',*('  '+x for x in stack)])
    if not symptoms and not codes and not kinds:rows.append('未获得明确的异常类型，请同时说明出错前的操作。')
    rows.append('此日志在本地生成，不含模型、动作、工程文件、原始路径或网络请求内容。')
    return '\n'.join(rows)+'\n'

def _redraw():
    # During startup there may be no window yet. Never access RNA on an
    # updater thread, and never replace an exception with a redraw error.
    try:
        import threading
        if threading.current_thread() is not threading.main_thread():
            return
        import bpy
        wm=bpy.context.window_manager
        for window in wm.windows if wm else ():
            for area in window.screen.areas:
                if area.type in {'VIEW_3D','PREFERENCES'}:
                    area.tag_redraw()
    except Exception:
        pass


def record(stage,error=None,*,job=None,state=None,options=None,group='bridge'):
    """Use only constant stage names. Failure reporting must not replace the original error."""
    global _notice,_group,_text,_saved
    try:
        if error is None:error=sys.exc_info()[1]
        if options is None:options=(job or {}).get('diagnostic_options',{})
        body=_report(stage,error,job,state,options)
    except Exception:
        body='%s %s\n步骤：%s\n诊断信息未能完整收集。\n'%(PRODUCT,RELEASE,stage)
    if job is not None:
        job['report_written']=True
        if job.get('inner_serial') is not None and job['inner_serial']!=serial() and _text:
            body+='\n回导时的内部异常：\n'+_text[:5000]
    try:error._mmd_reported=True
    except Exception:pass
    _text=body
    _group=group
    _notice=stage
    _saved=None
    try:
        _saved=_remember(body)
        if _saved:print(PRODUCT+' 错误日志：',_saved)
    except Exception:
        pass
    _redraw()
    return _saved

def clear(group):
    global _notice
    if _group==group and _notice:
        _notice=''
        _redraw()

def draw(layout,preferences=False):
    if not _text or not (_notice or preferences):return
    row=layout.row(align=True)
    row.operator_context='INVOKE_DEFAULT'
    row.operator(OP,text='导出错误日志' if _notice else '导出上次错误日志',icon='EXPORT')
    if _notice and not preferences:
        row.operator(OP+'_dismiss',text='',icon='X',emboss=False)


def options(request):
    return {k:request.get(k) if k not in ('edit','model_export') else bool(request.get(k))
            for k in ('model','motion','input','rate','source_rate','tail','preroll','cut_buffer',
                      'file_import','edit','model_export','prefer_compat','include_morphs','allow_preload')
            if k in request}

def serial():
    return id(_text)

def operation(stage,group):
    """Catch unexpected exceptions without swallowing Blender's operator result."""
    def decorate(func):
        @functools.wraps(func)
        def execute(self,context):
            previous=serial()
            try:
                result=func(self,context)
            except Exception as exc:
                if previous==serial() and not getattr(exc,'_mmd_reported',False):
                    record(stage,exc,group=group)
                raise
            if result=={'FINISHED'} and previous==serial():clear(group)
            return result
        return execute
    return decorate
