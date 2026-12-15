"""Drive only the private MMD instance on its own non-interactive desktop."""
import ctypes as c
from ctypes import wintypes as w
import json
import hashlib
import msvcrt
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import traceback
import uuid
from zipfile import ZipFile

import importlib.util
_timing_spec = importlib.util.spec_from_file_location('bridge_timing', Path(__file__).resolve().parents[2]/'core/vmd/bridge_timing.py')
timing = importlib.util.module_from_spec(_timing_spec)
_timing_spec.loader.exec_module(timing)


user = c.WinDLL('user32', use_last_error=True)
kernel = c.WinDLL('kernel32', use_last_error=True)


def api(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = list(args), result
    return fn


handle, ptr, string = w.HANDLE, c.c_void_p, w.LPCWSTR
enum_proc = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
desktop_new = api(user, 'CreateDesktopW', handle, string, ptr, ptr, w.DWORD, w.DWORD, ptr)
set_desktop = api(user, 'SetThreadDesktop', w.BOOL, handle)
thread_desktop = api(user, 'GetThreadDesktop', handle, w.DWORD)
thread_id = api(kernel, 'GetCurrentThreadId', w.DWORD)
close_desktop = api(user, 'CloseDesktop', w.BOOL, handle)
enum_desktop = api(user, 'EnumDesktopWindows', w.BOOL, handle, enum_proc, w.LPARAM)
enum_children = api(user, 'EnumChildWindows', w.BOOL, handle, enum_proc, w.LPARAM)
window_pid = api(user, 'GetWindowThreadProcessId', w.DWORD, handle, c.POINTER(w.DWORD))
get_class = api(user, 'GetClassNameW', c.c_int, handle, w.LPWSTR, c.c_int)
item = api(user, 'GetDlgItem', handle, handle, c.c_int)
control_id = api(user, 'GetDlgCtrlID', c.c_int, handle)
is_visible = api(user, 'IsWindowVisible', w.BOOL, handle)
is_enabled = api(user, 'IsWindowEnabled', w.BOOL, handle)
is_window = api(user, 'IsWindow', w.BOOL, handle)
show = api(user, 'ShowWindow', w.BOOL, handle, c.c_int)
post = api(user, 'PostMessageW', w.BOOL, handle, w.UINT, w.WPARAM, w.LPARAM)
send_timeout = api(user, 'SendMessageTimeoutW', w.LPARAM, handle, w.UINT, w.WPARAM, w.LPARAM,
                   w.UINT, w.UINT, c.POINTER(c.c_size_t))
wait_process = api(kernel, 'WaitForSingleObject', w.DWORD, handle, w.DWORD)
close = api(kernel, 'CloseHandle', w.BOOL, handle)
exit_code = api(kernel, 'GetExitCodeProcess', w.BOOL, handle, c.POINTER(w.DWORD))
open_process = api(kernel, 'OpenProcess', handle, w.DWORD, w.BOOL, w.DWORD)
terminate = api(kernel, 'TerminateProcess', w.BOOL, handle, w.UINT)


class Startup(c.Structure):
    _fields_ = [('cb', w.DWORD), ('lpReserved', string), ('lpDesktop', string), ('lpTitle', string),
                *[(key, w.DWORD) for key in ('x','y','cx','cy','xc','yc','fill','flags')],
                ('show', w.WORD), ('reserved', w.WORD), ('reserved2', ptr),
                ('stdin', handle), ('stdout', handle), ('stderr', handle)]


class Process(c.Structure):
    _fields_ = [('process', handle), ('thread', handle), ('pid', w.DWORD), ('tid', w.DWORD)]


class Limits(c.Structure):
    _fields_ = [('process_time', c.c_int64), ('job_time', c.c_int64), ('flags', w.DWORD),
                ('min_work', c.c_size_t), ('max_work', c.c_size_t), ('active', w.DWORD),
                ('affinity', c.c_size_t), ('priority', w.DWORD), ('scheduler', w.DWORD)]


class ExtendedLimits(c.Structure):
    _fields_ = [('basic', Limits), ('io', c.c_uint64 * 6), ('memory', c.c_size_t * 4)]


create_process = api(kernel, 'CreateProcessW', w.BOOL, string, w.LPWSTR, ptr, ptr, w.BOOL, w.DWORD,
                     ptr, string, c.POINTER(Startup), c.POINTER(Process))
create_job = api(kernel, 'CreateJobObjectW', handle, ptr, string)
set_job = api(kernel, 'SetInformationJobObject', w.BOOL, handle, c.c_int, ptr, w.DWORD)
assign_job = api(kernel, 'AssignProcessToJobObject', w.BOOL, handle, handle)
resume = api(kernel, 'ResumeThread', w.DWORD, handle)
alloc = api(kernel, 'GlobalAlloc', handle, w.UINT, c.c_size_t)
lock = api(kernel, 'GlobalLock', ptr, handle)
unlock = api(kernel, 'GlobalUnlock', w.BOOL, handle)
free = api(kernel, 'GlobalFree', handle, handle)


def checked(result):
    if not result:
        raise c.WinError(c.get_last_error())
    return result


def send(hwnd, msg, wp=0, lp=0):
    value = c.c_size_t()
    checked(send_timeout(hwnd, msg, wp, lp, 2, 3000, c.byref(value)))
    return value.value


def read(hwnd):
    buf = c.create_unicode_buffer(2048)
    send(hwnd, 13, len(buf), c.addressof(buf))
    return buf.value


def edit(hwnd, value):
    buf = c.create_unicode_buffer(str(value))
    checked(send(hwnd, 12, 0, c.addressof(buf)))


def class_name(hwnd):
    buf = c.create_unicode_buffer(96)
    get_class(hwnd, buf, len(buf))
    return buf.value


def enumerate_windows(function, parent):
    result = []
    callback = enum_proc(lambda hwnd, _: result.append(hwnd) is None)
    function(parent, callback, 0)
    return result


def write_state(job, **state):
    temp = job / 'state.partial'
    temp.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')
    for attempt in range(10):
        try:
            os.replace(temp, job / 'state.json')
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(.025)


class NativeExit(RuntimeError):
    """The job's own MMD process exited before publishing its result."""


class Host:
    def __init__(self, job, parent):
        self.job = job
        self.parent = checked(open_process(0x100000, False, parent))
        self.desktop = self.group = None
        self.process = Process()
        self.original = thread_desktop(thread_id())
        self.phase = ''
        self.retrying = False
        self.recording_status = ''

    def status(self, text, **details):
        self.phase = text
        if self.retrying:
            text = '重新启动后台 MMD · ' + text
        print(text, flush=True)
        write_state(self.job, message=text, **details)

    def start(self, runtime, private):
        name = None
        os.environ['MMD_TOOLS_PRIVATE_BAKE'] = '2' if private else '1'
        if private:
            name = 'MMDTools-' + uuid.uuid4().hex
            self.desktop = checked(desktop_new(name, None, None, 0, 0xc7, None))
            checked(set_desktop(self.desktop))
        self.group = checked(create_job(None, None))
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        checked(set_job(self.group, 9, c.byref(limits), c.sizeof(limits)))
        startup = Startup()
        startup.cb, startup.lpDesktop = c.sizeof(startup), name
        if not self.desktop:
            startup.flags, startup.show = 1, 0
        exe = str(runtime / 'MikuMikuDance_CHS.exe')
        # A GUI process started from Blender has no console. Embedded CPython
        # and legacy AVI codecs must still receive three valid standard handles.
        with open(os.devnull,'rb') as stdin, (self.job/'native.log').open('ab') as log, \
                os.fdopen(os.dup(log.fileno()), 'ab') as errors:
            startup.stdin = msvcrt.get_osfhandle(stdin.fileno())
            startup.stdout = msvcrt.get_osfhandle(log.fileno())
            # Native libraries can close or redirect either standard stream.
            # Give them independent handles to the same log.
            startup.stderr = msvcrt.get_osfhandle(errors.fileno())
            startup.flags |= 0x100
            for h in (startup.stdin, startup.stdout, startup.stderr):
                os.set_handle_inheritable(h, True)
            checked(create_process(exe, c.create_unicode_buffer('"'+exe+'"'), None, None, True, 4,
                                   None, str(runtime), c.byref(startup), c.byref(self.process)))
        checked(assign_job(self.group, self.process.process))
        if resume(self.process.thread) == 0xffffffff:
            raise c.WinError(c.get_last_error())

    def stop_process(self):
        if self.process.process:
            terminate(self.process.process, 0)
            wait_process(self.process.process, 5000)
        for h in (self.process.thread, self.process.process, self.group):
            if h:
                close(h)
        self.process, self.group = Process(), None
        if self.desktop:
            checked(set_desktop(self.original))
            close_desktop(self.desktop)
            self.desktop = None

    def close(self):
        try:
            self.stop_process()
        finally:
            close(self.parent)

    def windows(self, cls=None, visible=True):
        result = []
        for h in enumerate_windows(enum_desktop, self.desktop or self.original):
            pid = w.DWORD()
            window_pid(h, c.byref(pid))
            if pid.value == self.process.pid and (cls is None or class_name(h) == cls) and (not visible or is_visible(h)):
                result.append(h)
        return result

    def wait(self, predicate, seconds=60):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if wait_process(self.parent, 0) == 0:
                (self.job/'abandoned').touch()
                raise InterruptedError('Blender 已关闭')
            if (self.job / 'cancel').exists():
                raise InterruptedError('已取消烘焙')
            if wait_process(self.process.process, 0) == 0:
                code = w.DWORD()
                exit_code(self.process.process, c.byref(code))
                detail = self.phase
                if self.recording_status:
                    detail += ' / ' + self.recording_status
                raise NativeExit('后台 MMD 已提前退出（0x%08X）：%s' % (code.value, detail))
            try:
                value = predicate()
            except OSError as error:
                # Windows may mark the MMD UI thread busy while it loads a large
                # model or renders a frame. Recheck its process and our deadline.
                if error.winerror not in (1400, 1460):
                    raise
                value = None
            if value:
                return value
            time.sleep(.08)
        raise TimeoutError(self.phase + '超时')

    def load_file(self, path, ready):
        # Use the same Unicode file-drop entry point as dragging onto MMD.
        payload = struct.pack('<IiiII', 20, 0, 0, 0, 1) + (str(path)+'\0\0').encode('utf-16-le')
        blob = checked(alloc(0x42, len(payload)))
        try:
            address = checked(lock(blob))
            c.memmove(address, payload, len(payload))
            unlock(blob)
            checked(post(self.main, 0x233, blob, 0))
        except Exception:
            free(blob)
            raise
        # A freshly launched MMD selects the character only after loading it.
        # The VMD drop has no equivalent selection signal.
        settle = time.monotonic() + (.6 if ready is None else 0)
        def confirm():
            for dlg in self.windows('#32770'):
                title = read(dlg)
                if title == 'Microsoft Visual C++ Runtime Library':
                    raise RuntimeError('后台 MMD 载入文件时出现运行库错误')
                print('MMD dialog:', title, flush=True)
                button = item(dlg, 6) or item(dlg, 1)
                if button and is_enabled(button):
                    post(button, 0xf5, 0, 0)
                return False
            return time.monotonic() >= settle and is_enabled(self.main) and (ready is None or ready())
        self.wait(confirm, 180)

    def main_window(self):
        for dialog in self.windows('#32770'):
            parts = [read(dialog)]
            for control in enumerate_windows(enum_children, dialog):
                if class_name(control) == 'Static':
                    parts.append(read(control))
            raise RuntimeError('MMD 启动对话框：' + ' '.join(filter(None, parts))[:500])
        return next(iter(self.windows('Polygon Movie Maker', False)), None)

    def launch(self, runtime):
        errors = []
        for private, mode in ((True, '独立桌面'), (False, '兼容模式')):
            try:
                self.status('启动后台 MMD（%s）' % mode, startup=True)
                self.start(runtime, private)
                self.status('等待 MMD 主窗口（%s）' % mode, startup=True)
                self.main = self.wait(self.main_window, 30)
                if not private:
                    get_cloak = api(c.WinDLL('dwmapi'), 'DwmGetWindowAttribute', w.LONG, handle, w.DWORD, ptr, w.DWORD)
                    def cloaked():
                        value = w.DWORD()
                        return get_cloak(self.main, 14, c.byref(value), c.sizeof(value)) == 0 and value.value
                    self.status('确认 MMD 后台窗口已隐藏', startup=True)
                    self.wait(cloaked, 12)
                    show(self.main, 4)
                # A hidden MMD can finish building its controls after the
                # first ShowWindow. Wait for them only once it is cloaked.
                self.status('等待 MMD 操作面板（%s）' % mode, startup=True)
                self.wait(lambda: self.main_window() and item(self.main, 435), 30)
                return
            except InterruptedError:
                raise
            except (OSError, RuntimeError) as error:
                errors.append('%s：%s' % (mode, error))
                print(errors[-1], flush=True)
                if self.process.pid:
                    windows = [(class_name(h), bool(is_visible(h)), bool(item(h, 435)))
                               for h in self.windows(visible=False)]
                    print('MMD PID', self.process.pid, 'windows (class, visible, controls ready):', windows, flush=True)
                self.stop_process()
                if (self.job/'cancel').exists() or wait_process(self.parent, 0) == 0:
                    raise InterruptedError('已取消烘焙')
        raise RuntimeError('后台 MMD 启动失败。' + '。'.join(errors))

    def open_panel(self):
        checked(post(self.main, 273, 0x5b70, 0))
        return self.wait(lambda: next((h for h in self.windows('#32770') if item(h, 23409)), None))

    def set_capture_size(self):
        self.status('设置临时 AVI 尺寸')
        checked(post(self.main, 273, 212, 0))
        def size_dialog():
            for h in self.windows('#32770'):
                edits = [child for child in enumerate_windows(enum_children, h) if class_name(child) == 'Edit']
                if len(edits) == 2:
                    return h, edits
        dlg, fields = self.wait(size_dialog)
        for field in fields:
            edit(field, 32)
        checked(post(item(dlg, 1), 0xf5, 0, 0))
        self.wait(lambda: not is_window(dlg))

    def bake(self, runtime, model, motion, tail, rate):
        self.recording_status = ''
        self.launch(runtime)
        self.status('载入模型')
        self.load_file(model, lambda: send(item(self.main, 436), 0x147) == 1)
        self.status('载入 VMD 动作')
        self.load_file(motion, None)
        self.status('准备烘焙')
        panel = self.open_panel()
        def capture_size():
            label = item(panel, 23422)
            return read(label).split()[-3:] if label else []
        if capture_size() != ['32', '×', '32']:
            checked(post(panel, 0x10, 0, 0))
            self.wait(lambda: not is_window(panel))
            self.set_capture_size()
            panel = self.open_panel()
            effective = capture_size()
            if len(effective) == 3 and effective[1] == '×' and effective != ['32', '×', '32']:
                raise ValueError('后台 MMD 没有接受临时 AVI 尺寸')
        # Verify the controls the bridge will actually use, including defaults
        # carried by older bundled INIs.
        for field, value in ((23419, rate), (23418, rate), (23410, tail), (23417, 0)):
            edit(item(panel, field), value)
        if any(float(read(item(panel, ident))) != rate for ident in (23418, 23419)):
            raise ValueError('后台桥没有接受采样帧率')
        last = int(read(item(panel, 23409)))
        if last < 0:
            raise ValueError('MMD 无法读取动作末帧')
        self.status('烘焙第 0–%d 帧' % (last + tail))
        self.wait(lambda: is_enabled(item(panel, 1)))
        checked(post(item(panel, 1), 0xf5, 0, 0))
        def completed():
            # QuickVMD validates each staged VMD, then publishes it into the
            # private out directory with a non-replacing atomic rename.
            result = next((runtime / 'out').glob('*.vmd'), None)
            if result:
                return result
            status = read(item(panel, 23413))
            if status and status != self.recording_status:
                self.recording_status = status
                print('QuickVMD:', status, flush=True)
            if is_enabled(item(panel, 1)) and status and not any(s in status for s in ('核对', '准备', '同步', '回到', '已导出')):
                raise RuntimeError(status)
        try:
            result = self.wait(completed, max(300, 120 + (last + tail) * 8))
        except RuntimeError:
            result = next((runtime/'out').glob('*.vmd'),None)
            if not result:
                raise
        return result, last+tail


def morph_section(data):
    if not data.startswith(b'Vocaloid Motion Data 0002'):
        raise ValueError('无效的 VMD 2 文件头')
    start = 54 + struct.unpack_from('<I', data, 50)[0] * 111
    if start == len(data):  # older bone-only writers omit all trailing sections
        return start, start
    end = start + 4 + struct.unpack_from('<I', data, start)[0] * 23
    if end > len(data):
        raise ValueError('VMD 表情轨道不完整')
    return start, end


def model_header(path):
    with path.open('rb') as stream:
        if path.suffix.lower() == '.pmd':
            if stream.read(3) != b'Pmd':
                raise ValueError('无效的 PMD 文件头')
            stream.read(4)
            return stream.read(20)
        if stream.read(4) != b'PMX ':
            raise ValueError('无效的 PMX 文件头')
        stream.read(4)
        options = stream.read(stream.read(1)[0])
        size = struct.unpack('<i', stream.read(4))[0]
        if not 0 <= size <= 1048576:
            raise ValueError('无效的 PMX 模型名长度')
        text = stream.read(size).decode('utf-8' if options[0] else 'utf-16-le')
        name = text.encode('cp932', 'replace')[:20].decode('cp932', 'ignore').encode('cp932')
        return name.ljust(20, b'\0')


def publish(write_vmd, model, motion, fallback):
    stem = model.stem + motion.parent.name
    for folder in dict.fromkeys((motion.parent, Path(fallback))):
        staging = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, prefix='.mmdbridge-', suffix='.tmp', delete=False) as stream:
                staging = Path(stream.name)
                write_vmd(stream)
            index = 0
            while True:
                suffix = (' (%d)' % index) if index else ''
                path = folder / (stem[:200] + suffix + '.vmd')
                try:
                    staging.rename(path)  # atomic, fails on collision on Windows
                    return path
                except FileExistsError:
                    index += 1
        except InterruptedError:
            raise
        except OSError:
            if folder == Path(fallback):
                raise
        finally:
            if staging:
                staging.unlink(missing_ok=True)


def bounded_bones(block, last):
    """Keep runs of native bone records as views, including one key for an idle tail."""
    count = len(block) // 111
    if last is None:
        return count, [block]
    runs = []
    start = 0
    latest = -1
    for index, (tick,) in enumerate(struct.iter_unpack('<15xI92x', block)):
        if tick > last:
            offset = index * 111
            if start < offset:
                runs.append(block[start:offset])
            start = offset + 111
            count -= 1
        elif tick > latest:
            latest, final_offset = tick, index * 111
    if start < len(block):
        runs.append(block[start:])
    if 0 <= latest < last:
        final = block[final_offset:final_offset + 111]
        runs.extend((final[:15], struct.pack('<I', last), final[19:]))
        count += 1
    return count, runs


def bounded_properties(props, last, has_bones):
    if last is None:
        return props
    retained = []
    latest, visible = -1, 1
    for rec in props:
        tick, = struct.unpack_from('<I', rec)
        if tick <= last:
            retained.append(rec)
            if tick >= latest:
                latest, visible = tick, rec[4]
    if not has_bones and last and latest < last:
        # Property records carry only changed IK switches. Extending the clip
        # needs just the current visibility, including when no event precedes it.
        retained.append(struct.pack('<IBI', last, visible, 0))
    return retained


def finalize(output, source, model, motion, result, fallback, source_rate=30, output_rate=30, last=None,
             preroll=0, header_name=None, checksum=None, cut_buffers=(), half_steps=None):
    raw = output.read_bytes()
    header = raw[:30] + (model_header(model) if header_name is None else header_name)
    blocks, props = timing.trimmed_tracks(raw, preroll * output_rate // 30)
    del raw
    if cut_buffers:
        from core.vmd import bridge_buffer
        blocks, props = bridge_buffer.remove(blocks, props, cut_buffers, output_rate, half_steps)
    count, bone_runs = bounded_bones(blocks[0], last)
    props = bounded_properties(props, last, count > 0)
    original, authored = timing.split_character(memoryview(source))
    props = timing.restore_display(authored, props, source_rate, output_rate)
    morph_data = original[1]
    if source_rate != output_rate:
        morph_data = timing.morph_times(bytes(morph_data), source_rate, output_rate)
    morph = timing.counted(morph_data, 23)
    header += struct.pack('<I', count)

    parts = [header, *bone_runs, morph]
    for block, stride in zip(blocks[2:], (61, 28, 9)):
        parts.extend((struct.pack('<I', len(block) // stride), block))
    parts.append(struct.pack('<I', len(props)))
    parts.extend(props)
    if checksum is not None:
        for part in parts:
            checksum.update(part)
    def write_vmd(stream):
        stream.writelines(parts)
    if fallback:
        # Stage on the destination volume. A full-size VMD only needs one write,
        # even when the worker's temporary directory lives on a different drive.
        return publish(write_vmd, model, motion, fallback)
    with result.open('xb') as stream:
        write_vmd(stream)
    return result


def blender_helper(job,config,host,script,*args):
    helper = Path(__file__).with_name(script)
    command = [config['blender'], '-b', '--factory-startup', '-noaudio', '--python-exit-code', '1',
               '--python', str(helper), '--', *map(str,args)]
    run_helper(job, host, command)


def run_helper(job, host, command):
    with subprocess.Popen(command, cwd=job, creationflags=subprocess.CREATE_NO_WINDOW) as process:
        try:
            while True:
                if (job/'cancel').exists() or wait_process(host.parent, 0) == 0:
                    raise InterruptedError('已取消烘焙')
                try:
                    process.wait(timeout=.2)
                    break
                except subprocess.TimeoutExpired:
                    continue
            if process.returncode:
                raise ValueError(host.phase+'失败，请检查 Blender 控制台')
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()


def prepare_model(model, runtime, job, config, host, inspect=None):
    target = runtime / 'UserFile/Model/model.pmx'
    if model.suffix.lower() == '.pmx':
        return capture_model(model, target, inspect)
    host.status('后台转换 PMD 模型')
    helper = Path(__file__).with_name('prepare_pmd.py')
    run_helper(job, host, [sys.executable, '-I', '-B', '-X', 'utf8', str(helper), str(model), str(target)])
    staged = capture_model(target, target, inspect)
    if staged != target:
        target.unlink()
    return staged


def capture_model(source, full, inspect=None):
    from core.pmx import InvalidFileError
    from core.pmx.bake_mesh import IncompatiblePhysics, name_private_copy, physics_only
    try:
        data = physics_only(source, inspect=inspect)
    except (InvalidFileError, ValueError, struct.error):
        data = None
    if data is None:
        if inspect is not None:
            inspect.clear()
        with source.open('rb') as stream:
            if stream.read(8) == b'PMX ' + struct.pack('<f', 2.1):
                raise IncompatiblePhysics('无法安全读取这个 PMX 2.1 的物理数据，请使用该角色的 MMD 版 PMX')
        if source != full:
            shutil.copyfile(source, full)
        name_private_copy(full)
        return full
    reduced = full.with_name('physics.pmx')
    reduced.write_bytes(data)
    return reduced


def record_model(host, runtime, model, motion, tail, rate):
    try:
        result, last = host.bake(runtime, model, motion, tail, rate)
    except NativeExit as error:
        if (host.job/'cancel').exists() or wait_process(host.parent, 0) == 0:
            raise InterruptedError('已取消烘焙') from error
        print('Restarting MMD with the same staged model:', model.name, error, flush=True)
        host.retrying = True
        host.stop_process()
        (runtime/'out').rename(runtime/'out-interrupted')
        (runtime/'out').mkdir()
        result, last = host.bake(runtime, model, motion, tail, rate)
    with result.open('rb') as stream:
        stream.seek(50)
        count = stream.read(4)
    if len(count) != 4:
        raise ValueError('后台 MMD 导出的 VMD 不完整')
    if not int.from_bytes(count, 'little'):
        with motion.open('rb') as stream:
            stream.seek(50)
            if int.from_bytes(stream.read(4), 'little'):
                raise ValueError('后台 MMD 导出的 VMD 没有骨骼关键帧')
    return result, last


def cache_motion(source, directory, digest=None):
    directory = Path(directory)
    path = directory / ((digest or timing.motion_hash(source).hexdigest()) + '.vmd')
    try:
        with path.open('rb') as stream:
            valid = digest_stream(stream, timing.motion_hash(expected=path.stem)) == path.stem
    except OSError:
        valid = False
    if not valid:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
            staged = Path(temp.name)
        try:
            staged.write_bytes(source)
            try:
                os.replace(staged, path)
            except PermissionError:
                # Another Blender can publish and open the identical file first.
                with path.open('rb') as stream:
                    if digest_stream(stream, timing.motion_hash(expected=path.stem)) != path.stem:
                        raise
        finally:
            staged.unlink(missing_ok=True)
    return str(path)


def stage_runtime(archive, runtime):
    # This is a fresh embedded Python per bake. Its standard library is
    # importable from python312.zip, without hundreds of transient .py files.
    runtime.mkdir(exist_ok=True)
    with ZipFile(runtime / 'python312.zip', 'w') as stdlib:
        for info in archive.infolist():
            if info.filename.startswith('Lib/') and info.filename.endswith('.py'):
                stdlib.writestr(info.filename[4:], archive.read(info))
            else:
                archive.extract(info, runtime)
    # In the bundled MMD 9.32 settings these two lines are the project
    # render dimensions. Unrecognized layouts use the panel dialog fallback.
    settings = runtime / 'Data/mmconfig.ini'
    if settings.is_file():
        lines = settings.read_bytes().splitlines(keepends=True)
        if [line.strip() for line in lines[:7]] == [b'0', b'0', b'1920', b'1080', b'1', b'640', b'360']:
            for index in (5, 6):
                lines[index] = b'32' + lines[index][len(lines[index].rstrip(b'\r\n')):]
            settings.write_bytes(b''.join(lines))


def digest_stream(stream, digest=None):
    if digest is None:
        digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


class PreviousBakeUnavailable(Exception):
    pass


def reuse_bake(previous, key, model, motion, fallback, job):
    if not previous or previous['key'] != key:
        return None
    def copy_verified(destination):
        try:
            stream = open(previous['path'], 'rb')
        except OSError as error:
            raise PreviousBakeUnavailable from error
        digest = hashlib.sha256()
        with stream:
            while True:
                try:
                    chunk = stream.read(1024 * 1024)
                except OSError as error:
                    raise PreviousBakeUnavailable from error
                if not chunk:
                    break
                digest.update(chunk)
                destination.write(chunk)
        if digest.hexdigest() != previous['digest']:
            raise PreviousBakeUnavailable
        if (job / 'cancel').exists():
            raise InterruptedError('已取消烘焙')
    try:
        return publish(copy_verified, model, motion, fallback)
    except PreviousBakeUnavailable:
        return None


def run(job):
    config = json.loads((job / 'request.json').read_text('utf-8'))
    # Keep dialogs for missing media or an abnormal host exit off the desktop.
    set_error_mode = api(kernel, 'SetErrorMode', w.UINT, w.UINT)
    old_mode = set_error_mode(0)
    set_error_mode(old_mode | 0x0001 | 0x0002 | 0x8000)
    runtime = job / 'runtime'
    temporary = job / 'temp'
    temporary.mkdir()
    os.environ['TMP'] = os.environ['TEMP'] = str(temporary)
    host = Host(job, config['parent'])
    delivered = False
    clean_exit = True
    try:
        host.status('准备 MMDBridge')
        (runtime / 'UserFile/Model').mkdir(parents=True)
        # Mode 1 preserves group/bone morphs; original controls can be copied
        # exactly at the native 30 fps, including deliberately redundant keys.
        motion = Path(config['motion'])
        cache, credit = '', 0
        if config.get('edit'):
            host.status('正在将 Blender 中的角色动作导出为 VMD')
            blender_helper(job,config,host,'prepare_motion.py',job)
        source = Path(config.get('input',motion)).read_bytes()
        digest = config.get('input_digest')
        if digest and timing.motion_hash(source, digest).hexdigest() != digest:
            raise ValueError('动作文件已变更，请重新烘焙')
        if config.get('edit'):
            settings = config['edit']
            end = json.loads((job/'snapshot-end.json').read_text('utf-8'))/2
            if settings['previous_end'] >= 0 and abs(end-settings['previous_end']) <= .5:
                credit = min(settings['previous_tail'],config['tail'])
                config['tail'] -= credit
            # Keep the whole edited motion. The next bake may target the root instead of the armature.
            cache = cache_motion(source, settings['cache'])
        if not config.get('include_morphs', True):
            start_morph, end_morph = morph_section(source)
            if end_morph > start_morph + 4:
                source = source[:start_morph] + bytes(4) + source[end_morph:]
                digest = None
        source_rate, rate = config.get('source_rate',30), config.get('rate',30)
        preroll = int(config.get('preroll', timing.DEFAULT_PREROLL))
        model = Path(config['model'])
        if config.get('model_export'):
            host.status('正在从工程副本导出骨架和物理')
            blender_helper(job,config,host,'prepare_scene_model.py',job)
        # MMD 9.32's legacy file loader does not reliably round-trip Japanese
        # filenames on a Chinese Windows code page. Physics uses the model data.
        # Import the same PMX codec as Blender in this isolated worker.
        addon_path = str(Path(__file__).resolve().parents[2])
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        buffered = bool(config.get('cut_buffer'))
        inspected = {} if buffered else None
        staged_model = prepare_model(model, runtime, job, config, host, inspected)
        cut_buffers = []
        half_steps = {} if buffered and rate == 60 else None
        if buffered:
            from core.vmd import bridge_buffer
            host.status('正在检测骨骼瞬切')
            cut_buffers = bridge_buffer.plan(source, source_rate, inspected, half_steps)
            print('Temporary cut buffers:', cut_buffers, flush=True)
        del inspected
        extra = sum(c.frames for c in cut_buffers)
        print('Capture PMX:', staged_model.name, flush=True)
        header_name = (config['model_title'].encode('shift_jis','replace')[:20].ljust(20,b'\0')
                       if 'model_title' in config else model_header(model))
        if config.get('model_stem'):model=Path(config['model_stem']+'.pmx')
        # Retain the authored cut keys for this import, including on reuse.
        cut_source = ''
        if config.get('cut_from_edit_cache'):
            cut_source = cache or config['input']
        elif config.get('cut_cache'):
            cut_source = cache_motion(source, config['cut_cache'], digest)
        reusable = config.get('file_import', False) and config.get('fallback') and not config.get('edit')
        published, last_bake = None, None
        if reusable:
            with staged_model.open('rb') as stream:
                model_hash = digest_stream(stream)
            key = ['display-track-v1', model_hash, header_name.hex(), digest or timing.motion_hash(source).hexdigest(),
                   source_rate, rate, preroll, config['tail']]
            if buffered:
                key.extend(['cut-buffer-v1', [list(c) for c in cut_buffers]])
            previous = config.get('previous_bake')
            published = reuse_bake(previous, key, model, motion, config['fallback'], job)
            if published:
                last_native = previous['end']
                last_bake = dict(previous, path=str(published))
        reused = published is not None
        if not reused:
            with ZipFile(Path(__file__).with_name('runtime.zip')) as archive:
                stage_runtime(archive, runtime)
            for name in ('Motion','Accessory','Pose','Wave'):
                (runtime / 'UserFile' / name).mkdir(exist_ok=True)
            (runtime / 'out').mkdir(exist_ok=True)
            ini = runtime / 'mmdbridge_settings' / 'MikuMikuDance_CHS.exe.ini'
            with ini.open('ab') as f:
                f.write(('\r\n[QuickVMD]\r\nUseMotionFolder=0\r\nTailFrames=%d\r\n' % config['tail']).encode('ascii'))
            native = timing.native_input(source, source_rate)
            if cut_buffers:
                host.status('正在为 %d 处瞬切添加缓冲' % len(cut_buffers))
                native = bridge_buffer.insert(native, cut_buffers)
            if preroll:
                native = timing.with_preroll(native, preroll)
            snapshot = job / 'input.vmd'
            with snapshot.open('wb') as stream:
                stream.write(native[:30] + model_header(staged_model))
                stream.write(memoryview(native)[50:])
            del native
            output, last_native = record_model(host, runtime, staged_model, snapshot, config['tail'], rate)
            if last_native - config['tail'] < preroll:
                raise ValueError('MMD 未读到完整的预热动作')
            last_native -= preroll
            if cut_buffers:
                if last_native - config['tail'] < cut_buffers[-1].tick + extra:
                    raise ValueError('MMD 没有完整读入瞬切缓冲，已停止本次烘焙')
                last_native -= extra
                host.status('正在移除瞬切缓冲帧')
            if (job / 'cancel').exists():
                raise InterruptedError('已取消烘焙')
            checksum = hashlib.sha256() if reusable else None
            published = finalize(output, source, model, motion, job / 'result.vmd', config.get('fallback'),
                                 source_rate, rate, last_native*rate//30, preroll, header_name, checksum, cut_buffers, half_steps)
            if reusable:
                last_bake = dict(key=key, digest=checksum.hexdigest(), path=str(published), end=last_native)
        write_state(job, message='已复用上次的物理烘焙' if reused else '烘焙完成', done=True,
                    output=str(published), end=last_native, cache=cache, credit=credit,
                    cut_source=cut_source, file_bake=last_bake, reused=reused, cut_buffers=cut_buffers)
        delivered = True
    finally:
        try:
            host.close()
        except Exception:
            if not delivered:
                raise
            # The published file and its metadata are already committed. A
            # cleanup failure still belongs in the worker log and exit status.
            traceback.print_exc()
            clean_exit = False
        finally:
            shutil.rmtree(runtime, ignore_errors=True)
            shutil.rmtree(temporary, ignore_errors=True)
    return clean_exit


if __name__ == '__main__':
    folder = Path(sys.argv[1])
    try:
        if not run(folder):
            sys.exit(1)
    except Exception as error:
        traceback.print_exc()
        write_state(folder, message=str(error), error=True)
        sys.exit(1)
    finally:
        if (folder / 'abandoned').exists() and folder.name.startswith('mmdtools-bridge-'):
            shutil.rmtree(folder, ignore_errors=True)
