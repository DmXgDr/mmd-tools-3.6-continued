"""Drive only the private MMD instance on its own non-interactive desktop."""
import ctypes as c
import contextlib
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
enum_thread = api(user, 'EnumThreadWindows', w.BOOL, w.DWORD, enum_proc, w.LPARAM)
watch_out = api(kernel, 'FindFirstChangeNotificationW', handle, string, w.BOOL, w.DWORD)
end_watch = api(kernel, 'FindCloseChangeNotification', w.BOOL, handle)
enum_children = api(user, 'EnumChildWindows', w.BOOL, handle, enum_proc, w.LPARAM)
window_pid = api(user, 'GetWindowThreadProcessId', w.DWORD, handle, c.POINTER(w.DWORD))
get_class = api(user, 'GetClassNameW', c.c_int, handle, w.LPWSTR, c.c_int)
item = api(user, 'GetDlgItem', handle, handle, c.c_int)
control_id = api(user, 'GetDlgCtrlID', c.c_int, handle)
is_visible = api(user, 'IsWindowVisible', w.BOOL, handle)
is_enabled = api(user, 'IsWindowEnabled', w.BOOL, handle)
is_window = api(user, 'IsWindow', w.BOOL, handle)
show = api(user, 'ShowWindow', w.BOOL, handle, c.c_int)
show_async = api(user, 'ShowWindowAsync', w.BOOL, handle, c.c_int)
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


def send(hwnd, msg, wp=0, lp=0, *, poll=False):
    value = c.c_size_t()
    # Only read-only scalar progress/error requests on the private child
    # may time out early. Never use this option with an output buffer.
    if poll:
        if msg!=0x843e or wp not in (5,6) or lp:
            raise ValueError('invalid capture poll')
        c.set_last_error(0)
    ok=send_timeout(hwnd, msg, wp, lp, 2, 32 if poll else 3000, c.byref(value))
    if poll and not ok and c.get_last_error() in (0,1460):
        return None
    checked(ok)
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


def composed_session():
    """Only prefer the tested hidden-window path on a composed local desktop.
    This is a startup hint. The per-process window still has to prove that it
    is cloaked before ShowWindow; otherwise launch tries the other backend.
    """
    try:
        if sys.getwindowsversion().build < 17763:
            return False
        metric=api(user,'GetSystemMetrics',c.c_int,c.c_int)
        if metric(0x1000):  # SM_REMOTESESSION
            return False
        composed=w.BOOL()
        query=api(c.WinDLL('dwmapi',winmode=0x800),'DwmIsCompositionEnabled',w.LONG,c.POINTER(w.BOOL))
        return query(c.byref(composed))==0 and bool(composed.value)
    except (AttributeError,OSError,ValueError):
        return False


_CAPTURE_FIELDS = ('ticks','direct','readbacks','black','stretches','draws','begins','clears',
                   'width','height','format','no_stretch','early_presents','input_calls',
                   'input_blocks','input_seeks','input_files','input_bytes')
_CAPTURE_RECEIPT = struct.Struct('<4sII18I')


def capture_receipt(runtime, pid, mode, expected):
    """Optional per-job counters; never a substitute for a complete VMD.

    Each private runtime has a new out folder, including retry and standby.
    An older DLL, stale file, truncated receipt or mismatch uses the original
    in-process counters. Validate the direct count again in verified_capture.
    """
    if mode!=3 or not pid:
        return None
    try:
        with (runtime/'out'/'capture-v1.bin').open('rb') as f:
            raw=f.read(_CAPTURE_RECEIPT.size+1)
        magic, owner, path, *values=_CAPTURE_RECEIPT.unpack(raw)
    except (OSError,struct.error):
        return None
    if ((magic,owner,path)!=(b'QVC1',pid,mode) or values[0]!=expected
            or values[1]!=expected or values[2]!=expected or not expected):
        return None
    return dict(zip(_CAPTURE_FIELDS,values))


def capture_snapshot(runtime, pid, mode, expected, window, check_cancel):
    """A VMD can be closed just before the final disposable AVI readback.

    A complete receipt is a single snapshot. Live counters are separate RPCs
    and may straddle that readback, especially on a busy desktop. Prefer the
    checked final snapshot; never calculate, round or synthesize a count.
    Keep the old RPC fallback and the independent VMD/direct checks.
    """
    stats = {'mode': mode, 'expected': expected}

    def arrived(delays=()):
        receipt = capture_receipt(runtime, pid, mode, expected)
        if not receipt:
            for delay in delays:
                check_cancel()
                time.sleep(delay)
                check_cancel()
                receipt = capture_receipt(runtime, pid, mode, expected)
                if receipt:
                    break
        if receipt:
            stats.update(receipt)
            stats['receipt'] = True
        return bool(receipt)

    # Usually the first read succeeds: no new sleep or synchronous UI call.
    # Bound the rare gap, and check cancellation at least every requested 64 ms.
    if mode == 3 and pid and arrived((.001, .003, .008, .016, .032, .064, .064, .064)):
        return stats
    try:
        for j, name in enumerate(_CAPTURE_FIELDS[:12]):
            stats[name] = send(window, 0x843e, 5, j)
            if (j == 2 and mode == 3 and pid and stats['ticks'] == expected and
                    stats['direct'] == expected and stats['readbacks'] in (expected - 1, expected) and arrived()):
                return stats
        stats['early_presents'] = send(window, 0x843e, 5, 17)
        for index, field in enumerate(_CAPTURE_FIELDS[13:]):
            stats[field] = send(window, 0x843e, 7, index)
    except OSError:
        pass
    if (mode == 3 and pid and stats.get('direct', expected) == expected and
            stats.get('ticks', expected) == expected and not stats.get('early_presents') and
            stats.get('readbacks', expected) in (expected - 1, expected)):
        # A read made in the penultimate state is not a final accounting.
        # Do not mask contradictory live sample counts or an early present.
        late = stats.get('readbacks') == expected - 1
        if not arrived((.008, .016, .032) + (.064,) * 31 if late else ()) and late:
            # This older/failed recorder might not emit a file. Read the
            # actual counters once more; a real deficit stays a deficit.
            check_cancel()
            try:
                back = send(window, 0x843e, 5, 2)
                if back == expected:
                    blank = send(window, 0x843e, 5, 3)
                    early = send(window, 0x843e, 5, 17)
                    stats.update(readbacks=back, black=blank, early_presents=early)
            except OSError:
                pass
    return stats


class _CounterSkew(ValueError):
    pass


# On AC-powered homogeneous multi-L3 systems, use the launch-to-record
# interval as the load sample. Limit only our private MMD child's recording
# thread. Never change system/process settings, CPU priority or physics.
class RecordingPlacement:
    def __init__(self,host):
        self.log={'picks':[], 'pid':int(host.process.pid),'restored':None}
        self.original=0
        self.cpu=None
        self.watch=False
        self.streak=0
        self.pending=None
        self.sample_skipped=False
        self.pace_point=self.pace_use=None
        self.pace_best=float('inf')
        self.pace_streak=0
        self.last_window=None
        self.retry_budget=0
        self.enabled=False
        try:
            self.open(host)
        except Exception as exc:
            self.log['reason']='setup: '+repr(exc)

    def open(self,host):
        k=self.k=c.WinDLL('kernel32',use_last_error=True)
        if host.capture_path!=3 or host.retrying or c.sizeof(c.c_void_p)!=8 or k.GetActiveProcessorGroupCount()!=1:
            return
        power=(c.c_ubyte*12)()
        if not k.GetSystemPowerStatus(power) or power[0]!=1:
            return
        h=self.h=c.c_void_p(host.process.thread)
        proc=self.proc=c.c_void_p(host.process.process)
        if not h.value or not proc.value or k.GetThreadId(h)!=host.process.tid or k.GetProcessIdOfThread(h)!=host.process.pid:
            return
        mask=c.c_size_t()
        allcpus=c.c_size_t()
        group=c.create_string_buffer(16)
        if not k.GetProcessAffinityMask(proc,c.byref(mask),c.byref(allcpus)) or not k.GetThreadGroupAffinity(h,group):
            return
        self.system=allcpus.value
        n=self.system.bit_count()
        if n<8 or self.system!=(1<<n)-1 or mask.value!=self.system or struct.unpack_from('<QH',group.raw)!=(self.system,0):
            return
        used=c.c_ulong()
        for fn,handle in ((k.GetThreadSelectedCpuSets,h),(k.GetProcessDefaultCpuSets,proc)):
            if not fn(handle,None,0,c.byref(used)) or used.value:
                return
        self.tid=host.process.tid
        self.size=n
        self.cores,self.clusters=self.layout()
        if len(self.clusters)<2 or min(map(len,self.clusters))<4:
            return
        self.fn=k.SetThreadAffinityMask
        self.fn.restype=c.c_size_t
        self.fn.argtypes=(c.c_void_p,c.c_size_t)
        self.counter=c.WinDLL('ntdll').NtQuerySystemInformation
        self.counter.argtypes=(c.c_ulong,c.c_void_p,c.c_ulong,c.POINTER(c.c_ulong))
        self.counter.restype=c.c_long
        self.first=self.read()
        self.enabled=True

    def layout(self):
        n=c.c_ulong()
        fn=self.k.GetSystemCpuSetInformation
        fn(None,0,c.byref(n),self.proc,0)
        if not (0<n.value<=65536):raise ValueError('topology length')
        buf=c.create_string_buffer(n.value)
        if not fn(buf,n.value,c.byref(n),self.proc,0):raise ValueError('topology read')
        pos=0
        bycore={}
        bycache={}
        classes=set()
        indexes=set()
        while pos<n.value:
            step,kind,_,grp,cpu,core,cache,_,eff,flags=struct.unpack_from('<IIIHBBBBBB',buf,pos)
            if step<24 or step>n.value-pos or kind or grp or flags&3 or cpu in indexes:raise ValueError('nonstandard or reserved CPU')
            classes.add(eff)
            bycore.setdefault(core,[]).append(cpu)
            bycache.setdefault(cache,[]).append(cpu)
            indexes.add(cpu)
            pos+=step
        if indexes!=set(range(self.size)) or len(classes)!=1 or len({len(l) for l in bycore.values()})!=1:
            raise ValueError('mixed CPU topology')
        return list(bycore.values()),list(bycache.values())

    def read(self):
        # Cumulative idle, kernel (including idle), user time. No process enumeration.
        n=c.c_ulong()
        buf=c.create_string_buffer(48*self.size)
        if self.counter(8,buf,len(buf),c.byref(n)) or n.value!=len(buf):raise ValueError('per-cpu counters')
        cpu=[(k+u,idle) for idle,k,u in struct.iter_unpack('<qqq24x',buf.raw)]
        times=(c.c_ulonglong*4)()
        if not self.k.GetThreadTimes(self.h,*(c.byref(times,i*8) for i in range(4))):raise ValueError('thread time')
        return time.monotonic(),cpu,times[2]+times[3]

    @staticmethod
    def delta(start,end,own):
        wall=end[0]-start[0]
        if not .20<=wall<=10:raise ValueError('sample window')
        use=[]
        for i,((t0,a0),(t,a)) in enumerate(zip(start[1],end[1])):
            total=t-t0
            if not wall*7e6<total<wall*13e6 or a<a0 or a-a0>total+320000:raise _CounterSkew('invalid tick delta')
            work=total-(a-a0)
            if own==i:
                work-=max(0,end[2]-start[2])
            use.append(max(0.,min(work/total,1.)))
        return use

    def mark(self):
        # While the model is being loaded, also retain the beginning of
        # motion import. This is not an extra sampling wait.
        if self.enabled:
            try:self.last_window=self.read()
            except Exception:self.last_window=None

    def scores(self,use):
        # Competition on the same logical CPU is more expensive than load
        # on its sibling. Also prefer the less busy cache domain.
        cache={i:sum(use[j] for j in ids)/len(ids) for ids in self.clusters for i in ids}
        core={i:sum(use[j] for j in ids) for ids in self.cores for i in ids}
        return [(.70*core[i]+.95*cache[i]+1.40*u,i,core[i],cache[i]) for i,u in enumerate(use)]

    def choose(self,use):
        scores=self.scores(use)
        # Keep existing preferences for a whole idle core. Under pressure
        # allow one lightly used sibling only when the domain has real
        # headroom and is distinctly less occupied than the alternative.
        peak=max(q[3] for q in scores)
        spread=max(q[2] for q in scores)
        quiet=[q for q in scores if q[2]<=.24 and q[3]<=.45]
        pool=quiet or [q for q in scores if q[2]<=.66 and use[q[1]]<=.19
                       and q[3]<=.48 and peak-q[3]>=.105]
        if not pool:
            self.streak=0
            return None
        score,i,busy,cluster=min(pool)
        if self.cpu is None:
            if peak-cluster<.075 and spread<.50:return None
            return i
        old=scores[self.cpu]
        if (old[2]>.50 or use[self.cpu]>.24) and old[0]-score>.34 and i!=self.cpu:
            self.streak+=1
        else:self.streak=0
        return i if self.streak>=2 else self.cpu

    def relocate(self,i,t):
        if self.cpu==i:return
        if not self.still_owned():raise OSError('retired worker')
        mask=c.c_size_t()
        allcpus=c.c_size_t()
        if not self.k.GetProcessAffinityMask(self.proc,c.byref(mask),c.byref(allcpus)) or mask.value!=self.system:
            raise OSError('changed process mask')
        old=self.fn(self.h,1<<i)
        if not old:raise OSError('set recording cpu')
        expected=self.system if self.cpu is None else 1<<self.cpu
        if old!=expected:
            # Respect an externally changed mask and stop experimenting.
            self.original=old
            raise ValueError('mask changed externally')
        if not self.original:self.original=old
        self.log['picks'].append({'cpu':i,'at':round(t-self.begin,3)})
        self.streak=0
        self.cpu=i

    def still_owned(self):
        return (self.k.GetProcessIdOfThread(self.h)==self.log['pid'] and
                self.k.GetThreadId(self.h)==self.tid)

    def start(self):
        if not self.enabled:return
        try:
            if not self.still_owned():return
            now=self.read()
            self.begin=now[0]
            recent=self.last_window
            self.retry_budget=2
            self.overload=0
            self.previous=now
            self.watch=True
            if now[0]-self.first[0]>10:
                if recent is None or not .25<=now[0]-recent[0]<=10:
                    self.log['reason']='awaiting fresh sample'
                    return
                use=self.delta(recent,now,None)
            elif now[0]-self.first[0]<.20:
                self.log['reason']='awaiting full sample'
                return
            else:
                use=self.delta(self.first,now,None)
                if recent is not None and .35<=now[0]-recent[0]<=10:
                    short=self.delta(recent,now,None)
                    # Damp import-time spikes, without relying on a stale
                    # sample collected before the user confirmed.
                    use=[a*.5+b*.5 for a,b in zip(use,short)]
                    self.log['recent']=round(now[0]-recent[0],3)
            self.log['load']=[round(sum(use[i] for i in group)/len(group),3) for group in self.clusters]
            self.log['least']=round(min(sum(use[i] for i in group) for group in self.cores),3)
            self.log['window']=round(now[0]-self.first[0],3)
            pick=self.choose(use)
            if pick is None:
                self.log['reason']='no clear idle candidate'
                return
            self.log['route']='quiet' if self.scores(use)[pick][2]<=.24 else 'shared'
            self.relocate(pick,self.begin)
            self.previous=self.read()
        except _CounterSkew:
            # The first pair of counters can already be inconsistent while
            # MMD is importing. Stay unbound and use the existing bounded
            # recheck. A second invalid interval still ends selection.
            self.log['reason']='awaiting coherent counters'
        except Exception as exc:
            self.log['reason']='select: '+repr(exc)
            self.restore()

    def update(self):
        if not self.watch or time.monotonic()-self.previous[0]<.55:return
        try:
            now=self.read()
            try:
                used=self.delta(self.previous,now,self.cpu)
            except _CounterSkew:
                # One incoherent OS snapshot does not indicate contention.
                # Keep the last GOOD baseline to span the bad sample, never
                # migrate on untrusted data. A second failure falls back.
                if self.cpu is None or self.sample_skipped or not self.still_owned():raise
                self.sample_skipped=True
                self.streak=self.overload=self.pace_streak=0
                self.pace_point=self.pace_use=None
                self.log['skipped']=self.log.get('skipped',0)+1
                return
            self.sample_skipped=False
            self.pace_use=used if self.cpu is not None else None
            self.previous=now
            pick=self.choose(used)
            scores=self.scores(used)
            if self.cpu is None:
                # The importer may be briefly busy at launch. Recheck twice
                # using progress polls already required by MMD, never sleep.
                self.retry_budget-=1
                if pick is not None and now[0]-self.begin<3.5:
                    self.log['route']='late'
                    self.log.pop('reason',None)
                    self.relocate(pick,now[0])
                    self.previous=self.read()
                elif self.retry_budget<=0:self.watch=False
                return
            if pick is None:
                self.streak=0
                self.overload=self.overload+1 if scores[self.cpu][2]>.72 or used[self.cpu]>.36 else 0
                if self.overload>=2:
                    self.log['reason']='saturated';self.restore()
            else:
                self.overload=0
                if pick!=self.cpu:
                    if len(self.log['picks'])>=3:
                        self.log['reason']='contention';self.restore()
                    else:self.relocate(pick,now[0])
        except Exception as exc:
            self.log['reason']='resample: '+repr(exc)
            self.restore()

    def progress(self,ticks,total):
        # Use only existing recording polls. A moderately busy SMT sibling
        # can steal throughput even while our logical CPU looks idle. Require
        # both measured slowdown and persistent contention, not one slow frame.
        if not self.watch or self.cpu is None or len(self.log['picks'])!=1:
            return
        use=self.pace_use
        self.pace_use=None
        before=self.pace_point
        self.pace_point=(ticks,time.perf_counter(),use)
        if not before or not use or not before[2] or before[0]<=0:
            self.pace_streak=0
            return
        elapsed=self.pace_point[1]-before[1]
        count=ticks-before[0]
        if not .40<=elapsed<=1.5 or count<24 or ticks>=total:
            self.pace_streak=0
            return
        step=elapsed/count
        core=next(group for group in self.cores if self.cpu in group)
        sibling=sum(use[i] for i in core if i!=self.cpu)
        if sibling<.27:
            self.pace_streak=0
            if use[self.cpu]<.16:
                self.pace_best=min(step,self.pace_best)
            return
        if step<self.pace_best*1.12 or (total-ticks)*step<1.25:
            self.pace_streak=0
            return
        self.pace_streak+=1
        if self.pace_streak<2:return
        # Select a whole core that was quiet in BOTH observations. Restrict
        # this extra escape to one move within the same cache group.
        domain=next(group for group in self.clusters if self.cpu in group)
        both=[max(a,b) for a,b in zip(use,before[2])]
        scores=self.scores(both)
        pool=[q for q in scores if q[1] in domain and q[1] not in core
              and q[2]<=.15 and q[3]<=.42]
        if not pool:return
        best=min(pool)
        if scores[self.cpu][0]-best[0]<.16:return
        try:
            if not self.still_owned():return
            group=c.create_string_buffer(16)
            if (not self.k.GetThreadGroupAffinity(self.h,group) or
                    struct.unpack_from('<QH',group.raw)!=(1<<self.cpu,0)):
                return
            for fn,handle in ((self.k.GetThreadSelectedCpuSets,self.h),
                              (self.k.GetProcessDefaultCpuSets,self.proc)):
                used=c.c_ulong()
                if not fn(handle,None,0,c.byref(used)) or used.value:return
            self.relocate(best[1],time.monotonic())
            self.log['sibling_move']=dict(tick=ticks,load=round(sibling,3),
                baseline_ms=round(1000*self.pace_best,3),current_ms=round(1000*step,3))
            self.previous=self.read()
            self.overload=0
        except Exception as exc:
            self.log['reason']='pace: '+repr(exc)
            self.restore()


    def restore(self):
        self.watch=False
        if not self.original:return
        try:
            if not self.still_owned():return
            # A user utility may have replaced our temporary mask since the
            # last check. Do not undo an unrelated subsequent restriction.
            active=c.create_string_buffer(16)
            if (self.cpu is not None and self.original==self.system and
                    self.k.GetThreadGroupAffinity(self.h,active) and
                    struct.unpack_from('<QH',active.raw)!=(1<<self.cpu,0)):
                self.log['reason']='external affinity'
                self.original=0
                return
            prev=self.fn(self.h,self.original)
            self.log['restored']=bool(prev)
            if prev:self.original=0
        except Exception:
            self.log['restored']=False

    def finish(self):
        self.restore()

        if self.log['picks']:
            try:
                print('QuickVMD recording placement:', [p['cpu'] for p in self.log['picks']],
                      'restored:',self.log['restored'],self.log.get('reason',''),flush=True)
            except Exception:
                pass


def _quiet_workspace(runtime):
    """Applies only to the bundled, compact 8 x 8 private replay, never an editor."""
    try:
        for name, size, digest in (
            ('Data/mmconfig.ini', 182, 'fc7c163ec38289a896f92c981e071824d84f38d5f26e77e95fedae418d538671'),
            ('MikuMikuDance_CHS.exe', 1723392, '882c97dc2ee706acb3501277bf5facc66b82606a006d5337ecb50e2bd4387156'),
            ('d3d9.dll', 1043968, '1114589997a82ecc65b45ff598e39da0ccd35bf6692dddf33afcd8b24ff9efa9'),
        ):
            source = runtime / name
            if source.stat().st_size != size or hashlib.sha256(source.read_bytes()).hexdigest() != digest:
                return False
    except (OSError, ValueError, MemoryError):
        return False
    return True


def _local_visibility(hwnd):
    # IsWindowVisible also considers the parent, which deliberately lacks
    # WS_VISIBLE during a quiet startup. Only defer a list whose OWN style
    # was visible: WM_SETREDRAW(TRUE) would otherwise reveal a hidden control.
    try:
        style = api(user, 'GetWindowLongW', w.LONG, handle, c.c_int)
        return bool(style(hwnd, -16) & 0x10000000)
    except (AttributeError, OSError, ValueError):
        return False


class Host:
    def __init__(self, job, parent):
        self.job = job
        self.parent = checked(open_process(0x100000, False, parent))
        self.parent_pid = parent
        self.request_pipe = self.parked = None
        self.booting = None
        self._quiet_request = self._quiet_boot = False
        self._cloak_ready = None
        self.started_early = False
        self.warm_hit = False
        self.first_ready = None
        self.snapshot_attempted = False
        self.snapshot = None
        self.overlapped = False
        self.desktop = self.group = None
        self.process = Process()
        self.original = thread_desktop(thread_id())
        self.phase = ''
        self.retrying = False
        self.prefer_compat = False
        self.capture_path = 3
        self._scan_again = 0.
        self._out_event = None
        self.capture_stats = {}
        self.last_progress = None
        self.recording_status = ''

    def check_cancel(self):
        if wait_process(self.parent,0)==0:
            (self.job/'abandoned').touch()
            raise InterruptedError('Blender 已关闭')
        if (self.job/'cancel').exists() or (self.job/'abandoned').exists():
            raise InterruptedError('已取消烘焙')

    def status(self, text, **details):
        self.phase = text
        if self.retrying:
            text = '重新启动后台 MMD · ' + text
        print(text, flush=True)
        write_state(self.job, message=text, **details)

    def start(self, runtime, private):
        name = None
        os.environ['MMD_TOOLS_PRIVATE_BAKE'] = '2' if private else '1'
        os.environ['MMD_TOOLS_BUFFERED_INPUT'] = '1' if self.capture_path == 3 else '0'
        os.environ['MMD_TOOLS_START_BATCH'] = '1' if self.capture_path == 3 else '0'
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
        if self.capture_path==3 and sys.getwindowsversion().build>=19041:
            # A confirmed, short compute job can look like an idle app to
            # Windows because its own MMD window is always cloaked. Ask for
            # standard execution speed only for that child, only on AC power.
            # No priority, affinity, timer, editor or system policy changes.
            try:
                power=(c.c_ubyte*12)()
                status=api(kernel,'GetSystemPowerStatus',w.BOOL,ptr)
                if status(power) and power[0]==1:
                    info=(w.DWORD*3)(1,1,0)
                    setting=api(kernel,'SetProcessInformation',w.BOOL,handle,c.c_int,ptr,w.DWORD)
                    setting(self.process.process,4,info,c.sizeof(info))
            except (AttributeError,OSError):
                pass
        if resume(self.process.thread) == 0xffffffff:
            raise c.WinError(c.get_last_error())

    def prefetch_edit(self, job, *, cold=False):
        """Overlap a requested action export with an unfinished model preload.

        The parent has already closed the private scene.blend and submitted
        a single job via the command line or the anonymous pipe. Never launch on speculation:
        if there is no edit, or the installation layout is unusual, use the
        ordinary sequential path. The early child is never a second MMD.
        """
        self.snapshot_attempted = True
        try:
            config = json.loads((job/'request.json').read_text('utf-8'))
            if (not isinstance(config, dict) or not config.get('edit')
                    or config.get('parent') != self.parent_pid
                    or not (self.prefer_compat or (cold and composed_session()))
                    or Path(config['input']) != job/'edited.vmd' or not (job/'scene.blend').is_file()
                    or (job/'cancel').exists() or (job/'abandoned').exists()):
                return
            binary = Path(sys.executable).resolve().parents[3] / 'blender.exe'
            if not binary.is_file() or Path(config['blender']).resolve() != binary.resolve():
                return
            cmd = helper_command(config, 'prepare_motion.py', job)
            process = launch_helper(job, cmd)
            if not getattr(process, '_snapshot_group', None):
                stop_helper(process)
                return
            self.snapshot = (job, config, process)
            try:
                write_state(job, message='正在准备模型并导出当前动作', startup=True)
            except OSError:
                pass
        except (OSError, KeyError, ValueError, TypeError, IndexError, subprocess.SubprocessError):
            return  # An optimization must not prevent the regular job.

    def retire_snapshot(self):
        saved, self.snapshot = self.snapshot, None
        if saved:
            stop_helper(saved[2])

    def begin_boot(self, runtime):
        # Launch an empty instance while reading the actual new motion.
        # Private desktop binding remains exclusively in launch(). The extra
        # path never posts an import, touches a PMX, or enables physics.
        if (self.process.pid or self.capture_path!=3 or self.retrying or
                not (self.prefer_compat or composed_session())):
            return
        self.check_cancel()
        try:
            self.start(runtime, False)
            self.booting=runtime
            self.started_early=True
        except OSError:
            self.stop_process()

    def stop_process(self):
        self._quiet_request = self._quiet_boot = False
        self._cloak_ready = None
        self.booting=None
        self.parked = self.first_ready = None
        stopped=True
        if self.process.process:
            terminate(self.process.process, 0)
            stopped=wait_process(self.process.process, 5000)==0
        for h in (self.process.thread, self.process.process, self.group):
            if h:
                close(h)
        self.process, self.group = Process(), None
        if self.desktop:
            checked(set_desktop(self.original))
            close_desktop(self.desktop)
            self.desktop = None
        return stopped

    def close(self):
        try:
            try:
                self.retire_snapshot()
            finally:
                self.stop_process()
        finally:
            if self.parent:
                close(self.parent)
                self.parent = None

    def windows(self, cls=None, visible=True):
        # Normal PMX/VMD and AVI dialogs are owned by the MMD UI thread.
        # Never enumerate the whole desktop on every 20 ms poll. Still scan
        # periodically for error dialogs on other threads and on fallback.
        now = time.monotonic()
        handles = ()
        if not self.desktop and self.process.tid and self.capture_path == 3 and now < self._scan_again:
            handles = enumerate_windows(enum_thread, self.process.tid)
        if not handles:
            handles = enumerate_windows(enum_desktop, self.desktop or self.original)
            self._scan_again = now + .5
        result = []
        for h in handles:
            pid = w.DWORD()
            window_pid(h, c.byref(pid))
            if pid.value == self.process.pid and (cls is None or class_name(h) == cls) and (not visible or is_visible(h)):
                result.append(h)
        return result

    def wait(self, predicate, seconds=60):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.request_pipe is not None:
                queued=self.request_pipe.check()
                if queued and ((queued/'cancel').exists() or (queued/'abandoned').exists()):
                    self.retire_snapshot()
                    raise InterruptedError('已取消烘焙')
                if queued and not self.snapshot_attempted:
                    self.check_cancel()
                    self.prefetch_edit(queued)
            self.check_cancel()
            if self.last_progress is not None and time.monotonic()-self.last_progress>120:
                raise TimeoutError('后台 MMD 超过两分钟没有产生新帧')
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
            # React promptly to startup and import dialogs. Keep normal capture
            # polling light; do not spin during a long model load.
            if self._out_event is not None:
                # Wake on publication without synchronous IPC to the rendering
                # thread. A change is only a wakeup: completed() still checks the
                # file, error state and deadline. Fall back on any spurious event.
                if wait_process(self._out_event, 80) != 258:  # WAIT_TIMEOUT
                    end_watch(self._out_event)
                    self._out_event = None
                continue
            time.sleep(.02 if self.last_progress is None and deadline-time.monotonic()>seconds-2 else .08)
        raise TimeoutError(self.phase + '超时')

    def load_file(self, path, ready):
        # Use the same Unicode file-drop entry point as dragging onto MMD.
        payload = struct.pack('<IiiII', 20, 0, 0, 0, 1) + (str(path)+'\0\0').encode('utf-16-le')
        # Completed after the native Unicode drop handler returns, not upon posting.
        before=send(self.main,0x843e,3)
        blob = checked(alloc(0x42, len(payload)))
        try:
            address = checked(lock(blob))
            c.memmove(address, payload, len(payload))
            unlock(blob)
            checked(post(self.main, 0x233, blob, 0))
        except Exception:
            free(blob)
            raise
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
            return is_enabled(self.main) and send(self.main,0x843e,3)!=before and (ready is None or ready())
        self.wait(confirm, 180)

    def main_window(self):
        for dialog in self.windows('#32770'):
            parts = [read(dialog)]
            for control in enumerate_windows(enum_children, dialog):
                if class_name(control) == 'Static':
                    parts.append(read(control))
            raise RuntimeError('MMD 启动对话框：' + ' '.join(filter(None, parts))[:500])
        return next(iter(self.windows('Polygon Movie Maker', False)), None)

    def _reopen_workspace(self):
        """Let a slow driver finish via the original, still cloaked launch path."""
        if not self._quiet_boot:
            return
        self.check_cancel()
        pid = w.DWORD()
        if (not self.process.pid or not self.main or
                window_pid(self.main, c.byref(pid)) != self.process.tid or
                pid.value != self.process.pid or not self._cloak_ready or not self._cloak_ready()):
            raise RuntimeError('无法确认后台 MMD 窗口已隐藏')
        self._quiet_boot = False
        if not is_visible(self.main) and not show_async(self.main, 4):
            show(self.main, 4)
        print('QuickVMD workspace: original startup', flush=True)

    def _wait_workspace(self, predicate, seconds):
        if not self._quiet_boot:
            return self.wait(predicate, seconds)
        # No extra sleep. Let the existing wait loop fall back while there
        # is still time on its original deadline. Never do this in a PMX
        # file drop, with a list frozen, or once recording has started.
        limit = time.monotonic() + 3.0
        def ready():
            if self._quiet_boot and time.monotonic() >= limit:
                self._reopen_workspace()
            return predicate()
        return self.wait(ready, seconds)

    def launch(self, runtime):
        errors = []
        modes = ((True, '独立桌面'), (False, '兼容模式'))
        # Avoid a failed device creation on a second desktop for the common local case.
        # Still try the other mode if the first cannot initialize or stay hidden.
        prefer_hidden = self.booting is not None or self.prefer_compat or composed_session()
        if prefer_hidden:
            modes = modes[::-1]
        d3d_failed = False
        for private, mode in modes:
            self._quiet_boot = False
            self._cloak_ready = None
            try:
                self.status('启动后台 MMD（%s）' % mode, startup=True)
                if self.booting is not None:
                    if private or self.booting!=runtime or not self.process.pid:
                        raise RuntimeError('后台启动任务不匹配')
                    self.booting=None
                else:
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
                    # A synchronous show can block the worker throughout
                    # MMD initialization. Keep servicing the cancel pipe while
                    # the already-cloaked host finishes creating its controls.
                    if self._quiet_request and not is_visible(self.main):
                        # Our compact, fresh PMX recorder can create and fill
                        # its controls without the initial workspace layout.
                        # The same DWM cloak has already been confirmed.
                        self._quiet_boot = True
                        self._cloak_ready = cloaked
                    elif not show_async(self.main, 4):
                        show(self.main, 4)
                # A hidden MMD can finish building its controls after the
                # first ShowWindow. Wait for them only once it is cloaked.
                self.status('等待 MMD 操作面板（%s）' % mode, startup=True)
                self._wait_workspace(lambda: self.main_window() and item(self.main, 435), 30)
                self.prefer_compat = not private and (prefer_hidden or d3d_failed)
                return
            except InterruptedError:
                raise
            except (OSError, RuntimeError) as error:
                if private and 'Direct3D::Init CreateDevice Failed!' in str(error):
                    d3d_failed = True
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
        return self._wait_workspace(lambda: next((h for h in self.windows('#32770') if item(h, 23409)), None), 60)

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
            edit(field, 8 if self.capture_path==3 else 32)
        checked(post(item(dlg, 1), 0xf5, 0, 0))
        self.wait(lambda: not is_window(dlg))

    def _startup_cpu(self):
        # Existing thread handle of this private MMD. No priority or affinity change.
        try:
            h=self.process.thread
            stamp=(c.c_ulonglong*4)()
            if h and kernel.GetThreadTimes(ptr(h),*(c.byref(stamp,i*8) for i in range(4))):
                return stamp[2]+stamp[3]
        except (AttributeError, OSError, TypeError, ValueError):
            pass
        return None

    def _wait_bridge_ready(self):
        # During costly graphics initialisation the control window may exist
        # before the bridge can answer. Never restart a working instance solely
        # because its first read-only handshake exceeded the 12 s soft budget.
        main=self.main
        process=self.process
        unexpected=False
        def ready():
            nonlocal unexpected
            result=send(main,0x843e)
            if result not in (0,0x5142):
                unexpected=True
            return result==0x5142
        start=time.monotonic()
        cpu=self._startup_cpu()
        try:
            return self._wait_workspace(ready,12)
        except TimeoutError:
            self.check_cancel()
            elapsed=time.monotonic()-start
            used=self._startup_cpu()
            owner=w.DWORD()
            if (unexpected or not (12.0<=elapsed<30.0) or cpu is None or
                    used is None or used-cpu<312500 or not main or self.main!=main or
                    self.process is not process or not process.pid or not process.tid or
                    not process.process or wait_process(process.process,0)!=258 or
                    window_pid(main,c.byref(owner))!=process.tid or owner.value!=process.pid):
                raise
            # Continue polling the SAME child with the normal cancellation,
            # liveness and error checks. Never repost a PMX, motion or sample.
            # Budget includes time already spent; not an extra fixed sleep.
            self._perf['startup_extension']=round(elapsed,3)
            print('QuickVMD: waiting for busy MMD startup',flush=True)
            return self.wait(ready,min(18.0,30.0-elapsed))

    def prepare(self,runtime,model):
        self._perf={'prepare':time.monotonic()}
        self._quiet_request = (self.capture_path == 3 and not self.retrying and
                               model.name == 'physics.pmx' and _quiet_workspace(runtime))
        try:
            self.launch(runtime)
        finally:
            self._quiet_request = False
        self._perf['launch']=time.monotonic()
        self.placement=RecordingPlacement(self)
        self._wait_bridge_ready()
        if send(self.main,0x843e,4,self.capture_path)!=1:
            raise RuntimeError('后台 MMD 桥版本不匹配')
        if send(self.main,0x843e,1)!=1:
            raise RuntimeError('无法暂停 MMD 物理，已停止烘焙')
        self._perf['pmx']=time.monotonic()
        self._perf['workspace']='normal'
        self.status('载入模型')
        def model_loaded():
            return send(item(self.main,436),0x147)==1
        # The paused private editor repaints its timeline repeatedly while
        # constructing the model. For the PMX drop only, also defer painting
        # the one list that MMD 9.32 repopulates hundreds of times. The list
        # still receives every entry. Leave all context-dependent controls,
        # modal prompts and the later motion drop alone.
        # Never change drawing during playback, physics, or a recovery pass.
        unshown = self._quiet_boot and not is_visible(self.main)
        if (self.capture_path != 3 or self.retrying or self.desktop or
                model.name != 'physics.pmx' or (not unshown and not is_visible(self.main))):
            self.load_file(model, model_loaded)
            self._perf['pmx_done']=time.monotonic()
            return
        owner = w.DWORD()
        window_pid(self.main, c.byref(owner))
        if not self.process.pid or owner.value != self.process.pid:
            raise RuntimeError('后台 MMD 窗口已关闭')
        main = self.main
        # IsWindowVisible includes the parent; check before the parent is
        # frozen. WM_SETREDRAW(TRUE) must not reveal a previously hidden list.
        def owns(hwnd):
            pid = w.DWORD()
            return (hwnd and window_pid(hwnd,c.byref(pid))==self.process.tid
                    and pid.value and pid.value==self.process.pid)
        def same_list(hwnd):
            return (owns(hwnd) and item(main,434)==hwnd and class_name(hwnd)=='ComboBox')
        box = item(main,434)
        if not (same_list(box) and (_local_visibility(box) if unshown else is_visible(box))):
            box = None
        try:
            # Never send WM_SETREDRAW(TRUE) to an initially hidden owner.
            if not unshown:
                send(main, 11, 0, 0)  # WM_SETREDRAW
            try:
                if box:
                    send(box, 11, 0, 0)
                self.load_file(model, model_loaded)
            finally:
                if box and owns(main) and same_list(box):
                    send(box, 11, 1, 0)
            self._perf['pmx_done']=time.monotonic()
        finally:
            if not unshown and owns(main):
                send(main, 11, 1, 0)
        if (not owns(main) or (not unshown and not is_visible(main)) or
                not is_enabled(main) or not model_loaded()):
            raise RuntimeError('后台 MMD 没有完成模型载入')
        if unshown:
            # Only the checksum-matched private workspace, paused after a
            # successful PMX load. Drop the guides and *visual* shadow passes
            # in the temporary 8x8 movie. Ground physics (285) stays untouched.
            try:
                menu = api(user, 'GetMenu', handle, handle)(main)
                state = api(user, 'GetMenuState', w.UINT, handle, w.UINT, w.UINT)
                active = 0x08  # MF_CHECKED
                flags = active | 0x03  # MF_GRAYED | MF_DISABLED
                if menu and state(menu, 272, 0) & flags == active:
                    for display in (215, 221, 279):
                        if (state(menu, display, 0) & flags == active and
                                owns(main) and not is_visible(main)):
                            send(main, 0x111, display, 0)
            except (AttributeError, OSError):
                pass  # Display-only. The normal recorder needs none of this.
            self._perf['workspace']='unshown-list' if box else 'unshown'
            print('QuickVMD workspace: compact; deferred list:', bool(box), flush=True)

    def accept(self,model):
        if not self.parked or model.name!='physics.pmx':
            return False
        try:
            with model.open('rb') as stream:
                if digest_stream(stream)!=self.prepared_hash:
                    return False
            # The private file is also opened by QuickVMD during export. Check
            # both copies rather than trusting only the preloader's old digest.
            with (self.parked/'UserFile/Model/physics.pmx').open('rb') as stream:
                if digest_stream(stream)!=self.prepared_hash:
                    return False
            if wait_process(self.process.process,0)!=258:
                return False
            owner=w.DWORD()
            window_pid(self.main,c.byref(owner))
            if not (owner.value==self.process.pid and is_window(self.main) and is_enabled(self.main) and
                    send(self.main,0x843e,2,0)==1 and send(item(self.main,436),0x147)==1 and
                    send(item(self.main,436),0x146)==2 and send(self.main,0x843e,3)==1):
                return False
            if any((self.parked/'out').glob('*.vmd')):
                return False
            return True
        except OSError:
            return False

    def bake(self, runtime, model, motion, tail, rate):
        self.check_cancel()
        self.recording_status = ''
        self.warm_hit = self.parked==runtime
        if self.first_ready == (runtime, model):
            # Same job and exact PMX, never a prediction from a previous bake.
            self.first_ready = None
        elif not self.warm_hit:
            self.prepare(runtime,model)
        else:
            self.parked=None
            self.status('已准备好原模型')
        if rate==60 and getattr(self,'placement',None):
            self.placement.mark()
        perf=getattr(self,'_perf',{})
        perf['vmd']=time.monotonic()
        self.status('载入 VMD 动作')
        self.load_file(motion, None)
        perf['vmd_done']=time.monotonic()
        self.status('准备烘焙')
        panel = self.open_panel()
        def capture_size():
            label = item(panel, 23422)
            return read(label).split()[-3:] if label else []
        side = '8' if self.capture_path==3 else '32'
        if capture_size() != [side,'×',side]:
            checked(post(panel, 0x10, 0, 0))
            self.wait(lambda: not is_window(panel))
            self._reopen_workspace()
            self.set_capture_size()
            panel = self.open_panel()
            effective = capture_size()
            if effective != [side,'×',side]:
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
        if self.capture_path==3:
            stage_scratch_plan(runtime, getattr(self,'scratch_plan',()), (last+tail+1)*rate//30, rate)
        self.status('烘焙第 0–%d 帧' % (last + tail))
        self.wait(lambda: is_enabled(item(panel, 1)))
        checked(post(item(panel, 1), 0xf5, 0, 0))
        self.last_progress=time.monotonic()
        perf['go']=self.last_progress
        placement=getattr(self,'placement',None)
        self.placement=None
        if self.retrying or self.capture_path!=3 or rate!=60 or last+tail<90:
            placement=None
        next_query, observed, retry_query = 0., 0, False
        expected=(last+tail+1)*rate//30
        def published():
            return next((runtime / 'out').glob('*.vmd'), None)
        def completed():
            nonlocal next_query, observed, retry_query
            # QuickVMD validates each staged VMD, then publishes it into the
            # private out directory with a non-replacing atomic rename.
            result = published()
            if result:
                return result
            now=time.monotonic()
            if observed and now < next_query and not is_enabled(item(panel, 1)):
                return None
            if now>=next_query:
                if placement:placement.update()
                next_query=now+0.6
                # MMD may already be tearing down AVI when a scheduled poll
                # reaches its message loop. Yield to file notifications instead
                # of waiting on the GUI. With no file, the next poll uses the
                # usual full timeout; a timeout by itself is never success.
                brief=self.capture_path==3 and observed>0 and not retry_query
                retry_query=False
                ticks=send(self.main,0x843e,5,0,poll=brief)
                if ticks is None:
                    retry_query=True
                    return published()
                if placement:placement.progress(ticks,expected)
                if ticks>0 and 'seen' not in perf:
                    perf['seen']=time.monotonic()
                    perf['first_count']=ticks
                advanced=ticks>observed
                if advanced:
                    self.last_progress=now
                    observed=ticks
                # A progress RPC can overlap publication. The next synchronous
                # window query would then wait for AVI teardown, even though
                # the atomic file is ready. Never accept the count alone.
                if self.capture_path==3 and ticks:
                    result=published()
                    if result or (advanced and ticks>=expected):
                        return result
                failed=send(self.main,0x843e,6,poll=brief)
                if failed is None:
                    retry_query=True
                    return published()
                if failed==2:
                    raise _ResetDrift('MMD 首帧物理步数异常')
                if failed:
                    raise RuntimeError('后台无法导出 VMD，请检查模型骨骼名称和临时目录')
                if self.capture_path==3 and advanced and not is_enabled(item(panel, 1)):
                    # A disabled button and advancing ticks already prove the
                    # recorder is busy. Keep error, stall and cancellation checks,
                    # but don't ask its UI thread for a redundant status string.
                    return published()
            status = read(item(panel, 23413))
            if status and status != self.recording_status:
                self.recording_status = status
                print('QuickVMD:', status, flush=True)
            if is_enabled(item(panel, 1)) and status and not any(s in status for s in ('核对', '准备', '同步', '回到', '已导出')):
                raise RuntimeError(status)
            # A status RPC can span the final write. The same atomic publication
            # is sufficient; avoid another whole sleep in that case.
            if time.monotonic() - now >= .015:
                return published()
        try:
            if self.capture_path == 3:
                # One existing private directory, nonrecursive, file-name changes
                # only. Install before the first file check, after confirming AVI.
                event = watch_out(str(runtime / 'out'), False, 1)
                if event and event != ptr(-1).value:
                    self._out_event = event
            try:
                if placement:placement.start()
                result = self.wait(completed, max(300, 120 + (last + tail) * 8))
            finally:
                if placement:placement.finish()
                perf['end']=time.monotonic()
        except RuntimeError:
            result = next((runtime/'out').glob('*.vmd'),None)
            if not result:
                # A very short recording may close its panel between polls.
                try:
                    owner=w.DWORD()
                    if (self.process.pid and self.process.process and
                            wait_process(self.process.process,0)==258 and
                            window_pid(self.main,c.byref(owner))==self.process.tid and
                            owner.value==self.process.pid and send(self.main,0x843e,6,poll=True)==2):
                        raise _ResetDrift('MMD 首帧物理步数异常')
                except OSError:
                    pass
                raise
        finally:
            if self._out_event is not None:
                end_watch(self._out_event)
                self._out_event = None
            self.last_progress=None
        self.check_cancel()
        stats = capture_snapshot(runtime, self.process.pid, self.capture_path, expected,
                                 self.main, self.check_cancel)
        self.capture_stats=stats
        print('QuickVMD capture:',stats,flush=True)
        try:
            dt=lambda x,y:round(perf[y]-perf[x],5) if x in perf and y in perf else None
            report=dict(launch=dt('prepare','launch'),pmx=dt('pmx','pmx_done'),
                        startup_to_pmx=dt('launch','pmx'),after_pmx=dt('pmx_done','vmd'),
                        workspace=perf.get('workspace'),quiet_active=self._quiet_boot,
                        prepare_to_vmd=dt('prepare','vmd'),motion=dt('vmd','vmd_done'),
                        panel=dt('vmd_done','go'),record=dt('go','end'),
                        first_poll=dt('go','seen'),observed=perf.get('first_count'),
                        capture_check=round(time.monotonic()-perf['end'],5),
                        placement=placement.log if placement else None)
            if 'startup_extension' in perf:report['startup_extension']=perf['startup_extension']
            if getattr(self,'_reset_retries',0):report['reset_retries']=self._reset_retries
            print('QuickVMD phases:',json.dumps(report,separators=(',',':')),flush=True)
        except Exception:
            pass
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


def publish(write_vmd, model, motion, fallback, check=None):
    stem = model.stem + motion.parent.name
    for folder in dict.fromkeys((motion.parent, Path(fallback))):
        staging = None
        try:
            with tempfile.NamedTemporaryFile(dir=folder, prefix='.mmdbridge-', suffix='.tmp', delete=False) as stream:
                staging = Path(stream.name)
                write_vmd(stream)
            index = 0
            while True:
                if check:check()  # cancellation boundary immediately before the atomic commit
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
    """Retain the original records and append one key only for an idle tail."""
    count = len(block) // 111
    if last is None:
        return count, [block]
    runs = []
    start = 0
    latest = -1
    offset = 0
    # The usual 60 Hz recording has just one surplus half tick. Read a batch
    # of time stamps together, but check *every* one: the trim and buffer
    # passes can append boundary records and need not be time ordered.
    if count >= 4096 and len(block) % 111 == 0:
        group = struct.Struct('<' + '15xI92x' * 512)
        while offset + group.size <= len(block):
            ticks = group.unpack_from(block, offset)
            high = max(ticks)
            if high <= last:
                if high > latest:
                    latest = high
                    final_offset = offset + ticks.index(high) * 111
            elif min(ticks) > last:
                if start < offset:
                    runs.append(block[start:offset])
                start = offset + group.size
                count -= len(ticks)
            else:
                # Preserve the first instance of a repeated maximum, the
                # original tie rule. Continue with the general walker below.
                break
            offset += group.size
    for index, (tick,) in enumerate(struct.iter_unpack('<15xI92x', memoryview(block)[offset:]), offset // 111):
        if tick > last:
            pos = index * 111
            if start < pos:
                runs.append(block[start:pos])
            start = pos + 111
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


def _private_trim():
    if os.name != 'nt' or c.sizeof(c.c_void_p) != 8:
        return None
    try:
        path = Path(__file__).resolve().parents[1]/('dense36_'+timing.DENSE_DIGEST[:12]+'.dll')
        if hashlib.sha256(path.read_bytes()).hexdigest() != timing.DENSE_DIGEST:
            return None
        # The isolated worker exits after this one job. Its library reference
        # cannot outlive the process. No Blender/Python ABI dependencies.
        fn = c.CDLL(str(path), winmode=0x800).dense_trim_v1
        fn.argtypes = [c.c_char_p,c.c_size_t,c.c_uint32,c.c_size_t,c.POINTER(c.c_char),
                       c.c_size_t,c.POINTER(c.c_uint32),c.c_size_t]
        fn.restype = c.c_int
        return fn
    except (OSError, AttributeError, ValueError):
        return None


def finalize(output, source, model, motion, result, fallback, source_rate=30, output_rate=30, last=None,
             preroll=0, header_name=None, checksum=None, cut_buffers=(), half_steps=None, check=None):
    raw = output.read_bytes()
    header = raw[:30] + (model_header(model) if header_name is None else header_name)
    trim = _private_trim() if preroll and len(raw) >= 32768*111 else None
    blocks, props = timing.trimmed_tracks(raw, preroll * output_rate // 30, trim=trim)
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
        if check:check()
        stream.writelines(parts)
        if check:check()
    if fallback:
        # Stage on the destination volume. A full-size VMD only needs one write,
        # even when the worker's temporary directory lives on a different drive.
        print('保存 VMD',flush=True)
        return publish(write_vmd, model, motion, fallback, check)
    with result.open('xb') as stream:
        write_vmd(stream)
    return result


def helper_command(config, script, *args):
    helper = Path(__file__).with_name(script)
    return [config['blender'], '-b', '--factory-startup', '--disable-autoexec', '-noaudio',
            '--python-exit-code', '1', '--python', str(helper), '--', *map(str,args)]


def blender_helper(job,config,host,script,*args):
    if script == 'prepare_motion.py' and host.snapshot:
        folder, submitted, process = host.snapshot
        if folder != job or config != submitted:
            host.retire_snapshot()
            raise ValueError('动作文件已变更，请重新烘焙')
        host.snapshot = None
        host.overlapped = True
        print('正在准备模型并导出当前动作', flush=True)
        wait_helper(job, host, process)
    else:
        run_helper(job, host, helper_command(config,script,*args))


def launch_helper(job, command):
    # The preloader's OS handles point at DEVNULL. A redirect of sys.stdout
    # alone would lose Blender's traceback when the warm path is used.
    env = os.environ.copy()
    env.update(TEMP=str(job), TMP=str(job), TMPDIR=str(job))
    with (job/'helper.log').open('ab') as log:
        process = subprocess.Popen(command, cwd=job, stdout=log, stderr=subprocess.STDOUT,
                                   env=env, stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    # Own only the helper just created. If Blender has to stop this worker
    # during a stuck MMD call, the exported-scene helper must not be orphaned.
    group = create_job(None, None)
    if group:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (set_job(group, 9, c.byref(limits), c.sizeof(limits))
                and assign_job(group, int(process._handle))):
            process._snapshot_group = group
        else:
            close(group)  # Nested jobs can be unavailable in sandboxed hosts.
    return process


def stop_helper(process):
    try:
        if process.poll() is None:
            process.terminate()
            process.wait()
    finally:
        group = getattr(process, '_snapshot_group', None)
        if group:
            close(group)
            process._snapshot_group = None


def wait_helper(job, host, process):
    try:
        while True:
            host.check_cancel()
            try:
                process.wait(timeout=.2)
                break
            except subprocess.TimeoutExpired:
                continue
        if process.returncode:
            raise ValueError('后台处理失败，请导出错误日志')
    finally:
        stop_helper(process)


def run_helper(job, host, command):
    wait_helper(job, host, launch_helper(job, command))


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


def scratch_spans(preroll, cuts, rate):
    # Exactly the same half-open ranges as trimmed_tracks() followed by remove().
    # Only interior bone records are disposable. The bridge keeps both anchors,
    # all property keys and the continuous simulation, including the warmup.
    if rate not in (30,60) or len(cuts)>64 or preroll<0:
        return ()
    factor = rate // 30
    shift = preroll*factor
    spans = [(0,shift)] if shift else []
    for tick,frames,early in cuts:
        start = tick*factor+shift-int(early and factor==2)
        if frames<1 or start<shift or (spans and start<spans[-1][1]):
            return ()
        spans.append((start,start+frames*factor))
        shift += frames*factor
    return spans


def stage_scratch_plan(runtime, spans, expected, rate):
    # Each private runtime is single-use. No plan, a write failure or an unknown
    # binary simply leaves the full original data for the existing finalizer.
    if not spans or expected<=spans[-1][1] or expected>0xffffffff:
        return
    raw = struct.pack('<4I',0x31575651,len(spans),expected,rate)
    raw += b''.join(struct.pack('<II',a,b) for a,b in spans)
    try:
        with (runtime/'quickvmd-windows-v1.bin').open('xb') as f:
            f.write(raw)
    except FileExistsError:
        # A rejected initial step can leave only this input-side plan.
        # It may be retained if it is precisely the plan for the same job.
        with (runtime/'quickvmd-windows-v1.bin').open('rb') as f:
            if f.read(len(raw)+1)!=raw:
                raise _ResetFailure('后台 MMD 的临时帧范围不一致，已停止烘焙')
    except OSError:
        print('QuickVMD: using full scratch tracks',flush=True)


class _ResetFailure(Exception):
    """Do not route an unsafe private retry to the legacy fallback."""


class _ResetDrift(_ResetFailure):
    """Rejected before any sample was offered to the private writer."""


def _capture_with_reset_guard(host, runtime, model, motion, tail, rate):
    # Restart only the private child, never the editor. Repeat the same loading,
    # checks (including the standalone key readback), pre-roll and frame range.
    # A distinct exception keeps an exhausted guard out of recorder fallback.
    for attempt in range(3):
        try:
            return host.bake(runtime,model,motion,tail,rate)
        except _ResetDrift as reason:
            host.check_cancel()
            if attempt>=2 or not host.process.pid:
                raise _ResetDrift('后台 MMD 首帧物理不稳定，已停止烘焙，请重试') from reason
            print('QuickVMD: rejected irregular first step, retry',attempt+1,flush=True)
            if not host.stop_process():
                raise _ResetDrift('上一次后台 MMD 尚未退出，已停止烘焙') from reason
            host.check_cancel()
            # Nothing may be published on rejection. Never silently reuse or
            # delete a stale output. The unchanged scratch plan remains valid.
            out=runtime/'out'
            if (not out.is_dir() or any(out.glob('*.vmd')) or
                    (out/'capture-v1.bin').exists()):
                raise _ResetDrift('后台 MMD 的临时输出不为空，已停止烘焙') from reason
            host.capture_stats={}
            host.last_progress=None
            host._scan_again=0.
            host._reset_retries=attempt+1
            host.status('正在重新准备首帧物理')
            host.check_cancel()


def verified_capture(host, runtime, model, motion, tail, rate):
    result,last=_capture_with_reset_guard(host,runtime,model,motion,tail,rate)
    with result.open('rb') as stream:
        header=stream.read(54)
    if len(header)!=54 or not header.startswith(b'Vocaloid Motion Data 0002'):
        raise ValueError('后台 MMD 导出的 VMD 文件头不完整')
    count=struct.unpack_from('<I',header,50)[0]
    if result.stat().st_size<54+111*count+4:
        raise ValueError('后台 MMD 导出的骨骼数据不完整')
    if not count:
        with motion.open('rb') as stream:
            stream.seek(50)
            if int.from_bytes(stream.read(4),'little'):
                raise ValueError('后台 MMD 导出的 VMD 没有骨骼关键帧')
    stats=host.capture_stats
    if stats.get('mode')==3 and stats.get('receipt') and (
            stats.get('early_presents')!=0 or
            any(stats.get(k)!=stats['expected'] for k in ('ticks','direct','readbacks'))):
        raise ValueError('后台 MMD 采样顺序或帧数异常')
    if stats.get('mode')==3 and 'direct' in stats and stats['direct']!=stats['expected']:
        raise ValueError('后台 MMD 采样帧数不完整')
    return result,last


def record_model(host, runtime, model, motion, tail, rate):
    try:
        return verified_capture(host,runtime,model,motion,tail,rate)
    except InterruptedError:
        raise
    except (RuntimeError, OSError, ValueError) as error:
        host.check_cancel()
        # Never retry an ordinary bad input before the MMD process even starts.
        if not host.process.pid or host.retrying or host.capture_path==0:
            raise
        print('QuickVMD: fallback to normal recording:',type(error).__name__,error,flush=True)
    # Retry once, in a clean instance. No partially written AVI or VMD, stale
    # UI state, or physics results from the first attempt are accepted.
    host.retrying=True
    host.last_progress=None
    host.capture_path=0
    host.capture_stats={}
    host.stop_process()
    host.check_cancel()
    host.status('正在使用兼容方式重新烘焙')
    retry=host.job/'retry'
    fresh=retry/'UserFile/Model'/model.name
    stage_host(retry,tail,32)
    shutil.copyfile(model,fresh)
    host.check_cancel()
    return verified_capture(host,retry,fresh,motion,tail,rate)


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


def compact_private_window(raw, lines, side):
    """Only change the private editor workspace, never the movie size or timing."""
    if side != 8 or len(raw) != 188:
        return
    # The two bundled, pristine 9.32 templates are byte-identical. Do not infer
    # the meaning of a line from somebody else's version of mmconfig.ini.
    if hashlib.sha256(raw).hexdigest() != '02bece28144f108b68c253a3043ef0f0e7a4ab5412e768d774f3d8c55b01afe0':
        return
    # Prevent maximized layout on a large monitor followed by a second layout
    # when the cloaked editor is restored. Keep normal Direct3D initialization.
    lines[2:5] = [b'960\n', b'680\n', b'0\n']


def stage_runtime(archive, runtime, side=8, *, native_only=False):
    # This is a fresh embedded Python per bake. Its standard library is
    # importable from python312.zip, without hundreds of transient .py files.
    runtime.mkdir(exist_ok=True)
    if 'python312.zip' in archive.namelist():
        # Only the known bundled private mode 3 captures directly in C++.
        # Don't expand the standalone Python interpreter's libraries for a
        # new VMD import. Keep python312.dll (link dependency), bridge scripts,
        # MMD data and all native runtime dependencies. Unknown builds,
        # preloading, edited scenes and normal recorder retries extract all.
        def known_build():
            try:
                bridge = archive.getinfo('d3d9.dll')
                exe = archive.getinfo('MikuMikuDance_CHS.exe')
                return ((bridge.file_size,bridge.CRC)==(1043968,0xcaf7d9e3) and
                        (exe.file_size,exe.CRC)==(1723392,0xbb756122))
            except KeyError:
                return False
        if native_only and side==8 and known_build():
            skip = ('DLLs/','Lib/','QuickVMD-source/','mmdbridge_alembic_assign_scripts/')
            for entry in archive.infolist():
                if (entry.filename not in ('python312.zip','pythonw.exe','python.exe')
                        and not entry.filename.startswith(skip)):
                    archive.extract(entry,runtime)
        else:
            archive.extractall(runtime)
    else:  # A preceding build or a source checkout with a loose Lib directory.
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
        raw = settings.read_bytes()
        lines = raw.splitlines(keepends=True)
        if [line.strip() for line in lines[:7]] == [b'0', b'0', b'1920', b'1080', b'1', b'640', b'360']:
            compact_private_window(raw, lines, side)
            for index in (5, 6):
                lines[index] = str(side).encode('ascii') + lines[index][len(lines[index].rstrip(b'\r\n')):]
            settings.write_bytes(b''.join(lines))


def digest_stream(stream, digest=None):
    if digest is None:
        digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


class PreviousBakeUnavailable(Exception):
    pass


def reuse_bake(previous, key, model, motion, fallback, job, check=None):
    if (not isinstance(previous,dict) or previous.get('key')!=key or
            not isinstance(previous.get('path'),str) or not isinstance(previous.get('digest'),str)
            or type(previous.get('end')) is not int or previous['end']<0):
        return None
    kind = previous.get('digest_kind','sha256')
    if kind not in ('sha256','blake2b-256'):
        return None
    def copy_verified(destination):
        try:
            stream = open(previous['path'], 'rb')
        except OSError as error:
            raise PreviousBakeUnavailable from error
        digest = hashlib.blake2b(digest_size=32) if kind=='blake2b-256' else hashlib.sha256()
        with stream:
            while True:
                try:
                    chunk = stream.read(1024 * 1024)
                except OSError as error:
                    raise PreviousBakeUnavailable from error
                if not chunk:
                    break
                if check:check()
                digest.update(chunk)
                destination.write(chunk)
        if digest.hexdigest() != previous['digest']:
            raise PreviousBakeUnavailable
        if (job / 'cancel').exists():
            raise InterruptedError('已取消烘焙')
    try:
        return publish(copy_verified, model, motion, fallback, check)
    except PreviousBakeUnavailable:
        return None


def run(job, prepared=None):
    config = json.loads((job / 'request.json').read_text('utf-8'))
    # Keep dialogs for missing media or an abnormal host exit off the desktop.
    set_error_mode = api(kernel, 'SetErrorMode', w.UINT, w.UINT)
    old_mode = set_error_mode(0)
    set_error_mode(old_mode | 0x0001 | 0x0002 | 0x8000)
    runtime = job / 'runtime'
    temporary = job / 'temp'
    temporary.mkdir()
    os.environ['TMP'] = os.environ['TEMP'] = str(temporary)
    host = prepared or Host(job,config['parent'])
    if host.parent_pid!=config['parent']:
        raise ValueError('烘焙请求来自其他工程')
    if not host.parked:
        host.prefer_compat=config.get('prefer_compat') is True
    delivered = False
    clean_exit = True
    try:
        host.check_cancel()
        host.status('准备 MMDBridge')
        (runtime / 'UserFile/Model').mkdir(parents=True)
        # Mode 1 preserves group/bone morphs; original controls can be copied
        # exactly at the native 30 fps, including deliberately redundant keys.
        motion = Path(config['motion'])
        cache, credit = '', 0
        staged_model = None
        model = Path(config['model'])
        # MMD 9.32's legacy file loader does not reliably round-trip Japanese
        # filenames on a Chinese Windows code page. Physics uses the model data.
        # Import the same PMX codec as Blender in this isolated worker.
        addon_path = str(Path(__file__).resolve().parents[2])
        if addon_path not in sys.path:
            sys.path.insert(0, addon_path)
        buffered = bool(config.get('cut_buffer'))
        inspected = {} if buffered else None
        # Cold start only after a real click. Start the isolated snapshot
        # first, then use its CPU time to launch our one MMD and load the PMX.
        # Scene-exported models and PMD retain the sequential helper order.
        cold_overlap = False
        if (prepared is None and config.get('edit') and not config.get('model_export')
                and model.suffix.lower()=='.pmx'):
            host.prefetch_edit(job,cold=True)
            if host.snapshot:
                host.check_cancel()
                staged_model = prepare_model(model, runtime, job, config, host, inspected)
                stage_host(runtime,config['tail'])
                try:
                    host.prepare(runtime,staged_model)
                    host.first_ready = runtime, staged_model
                    cold_overlap = True
                except InterruptedError:
                    raise
                except (RuntimeError, OSError, ValueError) as error:
                    # A busy machine may not be able to start two applications
                    # together. Wait for the accepted export, then retry cleanly.
                    print('QuickVMD: serial launch:',error,flush=True)
                    host.stop_process()
                    host.check_cancel()
                    shutil.rmtree(runtime/'out',ignore_errors=True)
                    staged_model = None
                host.check_cancel()
        if config.get('edit'):
            host.status('正在将 Blender 中的角色动作导出为 VMD')
            blender_helper(job,config,host,'prepare_motion.py',job)
        host.check_cancel()
        print('校验动作',flush=True)
        source = Path(config.get('input',motion)).read_bytes()
        original_size=len(source)
        digest = config.get('input_digest')
        if digest and timing.motion_hash(source, digest).hexdigest() != digest:
            raise ValueError('动作文件已变更，请重新烘焙')
        if config.get('edit'):
            settings = config['edit']
            end = json.loads((job/'snapshot-end.json').read_text('utf-8'))/2
            if settings['previous_end'] >= 0 and abs(end-settings['previous_end']) <= .5:
                credit = min(settings['previous_tail'],config['tail'])
                config['tail'] -= credit
            # The Blender recipe records whether this snapshot includes morphs.
            cache = cache_motion(source, settings['cache'])
        if not config.get('include_morphs', True):
            start_morph, end_morph = morph_section(source)
            if end_morph > start_morph + 4:
                source = source[:start_morph] + bytes(4) + source[end_morph:]
                digest = None
        source_rate, rate = config.get('source_rate',30), config.get('rate',30)
        preroll = int(config.get('preroll', timing.DEFAULT_PREROLL))
        # Never speculate on another job, cache hit or user-edited scene.
        staged_early=(prepared is None and host.capture_path==3 and
                      config.get('file_import') and not config.get('edit') and
                      not config.get('previous_bake') and not config.get('model_export')
                      and model.suffix.lower()=='.pmx')
        if staged_early:
            stage_host(runtime,config['tail'],native_only=True)
            host.begin_boot(runtime)
        if staged_model is None:
            if config.get('model_export'):
                host.status('正在从工程副本导出骨架和物理')
                blender_helper(job,config,host,'prepare_scene_model.py',job)
            print('准备原模型',flush=True)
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
            key = ['stable-avi-v1','display-track-v1', model_hash, header_name.hex(), digest or timing.motion_hash(source).hexdigest(),
                   source_rate, rate, preroll, config['tail']]
            if buffered:
                key.extend(['cut-buffer-v1', [list(c) for c in cut_buffers]])
            previous = config.get('previous_bake')
            published = reuse_bake(previous, key, model, motion, config['fallback'], job, host.check_cancel)
            if published:
                last_native = previous['end']
                last_bake = dict(previous, path=str(published))
        reused = published is not None
        if not reused:
            if (job/'cancel').exists() or wait_process(host.parent,0)==0:
                raise InterruptedError('已取消烘焙')
            if host.first_ready == (runtime, staged_model):
                actual_runtime,actual_model=runtime,staged_model
            elif staged_early:
                actual_runtime,actual_model=runtime,staged_model
            elif host.accept(staged_model):
                actual_runtime=host.parked
                actual_model=actual_runtime/'UserFile/Model/physics.pmx'
            else:
                if host.process.pid:
                    host.stop_process()
                actual_runtime,actual_model=runtime,staged_model
                stage_host(runtime,config['tail'],native_only=bool(
                    prepared is None and config.get('file_import') and not config.get('edit')
                    and host.capture_path==3))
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
            # finalize() restores the original morphs. The temporary VMD need not duplicate them.
            os.environ['MMD_TOOLS_RESTORE_SOURCE_MORPHS'] = '1'
            host.scratch_plan = scratch_spans(preroll,cut_buffers,rate)
            output, last_native = record_model(host, actual_runtime, actual_model, snapshot, config['tail'], rate)
            if last_native - config['tail'] < preroll:
                raise ValueError('MMD 未读到完整的预热动作')
            last_native -= preroll
            if cut_buffers:
                if last_native - config['tail'] < cut_buffers[-1].tick + extra:
                    raise ValueError('MMD 没有完整读入瞬切缓冲，已停止本次烘焙')
                last_native -= extra
                host.status('正在移除瞬切缓冲帧', finishing=True)
            if (job / 'cancel').exists():
                raise InterruptedError('已取消烘焙')
            # Only the optional, session-local previous-file check. All bytes
            # are still checked before reuse; published archive hashes are unrelated.
            checksum = hashlib.blake2b(digest_size=32) if reusable else None
            print('处理烘焙结果',flush=True)
            published = finalize(output, source, model, motion, job / 'result.vmd', config.get('fallback'),
                                 source_rate, rate, last_native*rate//30, preroll, header_name, checksum, cut_buffers, half_steps, check=host.check_cancel)
            if reusable:
                last_bake = dict(key=key, digest=checksum.hexdigest(), digest_kind='blake2b-256', path=str(published), end=last_native, input_size=original_size)
        write_state(job, message='已复用上次的物理烘焙' if reused else '烘焙完成', done=True,
                    prefer_compat=host.prefer_compat, prepared_model=host.warm_hit,
                    started_early=host.started_early,
                    capture=host.capture_stats, recovered=host.retrying, overlap=host.overlapped, cold_overlap=cold_overlap,
                    output=str(published), end=last_native, cache=cache, credit=credit,
                    cut_source=cut_source, file_bake=last_bake, reused=reused, cut_buffers=cut_buffers)
        delivered = True
        if config.get('allow_preload') and not reused and not host.retrying:
            remember_model(job,staged_model,host.prefer_compat)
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
            shutil.rmtree(job/'retry',ignore_errors=True)
            shutil.rmtree(temporary, ignore_errors=True)
    return clean_exit


def stage_host(runtime,tail,side=8,*,native_only=False):
    with ZipFile(Path(__file__).with_name('runtime.zip')) as archive:
        stage_runtime(archive, runtime, side, native_only=native_only)
    for name in ('Model','Motion','Accessory','Pose','Wave'):
        (runtime/'UserFile'/name).mkdir(parents=True,exist_ok=True)
    (runtime/'out').mkdir(exist_ok=True)
    ini = runtime/'mmdbridge_settings'/'MikuMikuDance_CHS.exe.ini'
    with ini.open('ab') as f:
        f.write(('\r\n[QuickVMD]\r\nUseMotionFolder=0\r\nCloseAfterSuccess=0\r\nTailFrames=%d\r\n'%tail).encode('ascii'))
    os.environ['MMD_TOOLS_RESTORE_SOURCE_MORPHS'] = '1'


def remember_model(job, staged, compat):
    # A single, disposable, physics-only prediction for this exact Blender process.
    if staged.name != 'physics.pmx' or (job/'cancel').exists():
        return
    try:
        if staged.stat().st_size > 64*1024*1024:
            return
        partial=job/'next.partial'
        shutil.copyfile(staged, partial)
        if compat:
            (job/'compat').touch()
        partial.replace(job/'next.pmx')
    except OSError:
        pass


class RequestPipe:
    """One folder via the Blender parent's anonymous stdin pipe. Not addressable by other sessions."""
    def __init__(self,root,parent):
        self.handle=msvcrt.get_osfhandle(sys.stdin.fileno())
        self.peek=api(kernel,'PeekNamedPipe',w.BOOL,handle,ptr,w.DWORD,ptr,c.POINTER(w.DWORD),ptr)
        self.root,self.parent=root,parent
        self.start=time.monotonic()
        self.job=None

    def check(self):
        if self.job is not None:
            return self.job
        available=w.DWORD()
        if not self.peek(self.handle,None,0,None,c.byref(available),None):
            raise InterruptedError('工程已关闭')
        if available.value:
            data=sys.stdin.buffer.readline(3073)
            if not data.endswith(b'\n') or len(data)>3072:
                raise InterruptedError('无效的后台请求')
            path=Path(data[:-1].decode('utf-8'))
            if (not path.is_absolute() or path.parent.resolve()!=self.root.parent.resolve() or
                    not path.name.startswith('mmdtools-bridge-') or not (path/'request.json').is_file() or
                    path.resolve().parent!=self.root.parent.resolve()):
                raise InterruptedError('无效的烘焙目录')
            self.job=path
            return path
        if time.monotonic()-self.start >= 60:
            raise InterruptedError('预备时间已结束')
        return None


def standby(root,parent,compat,first_pmx=None):
    if (not root.name.startswith('mmdtools-next-') or not root.is_absolute() or
            root.resolve()!=root.parent.resolve()/root.name or (first_pmx is None and not (root/'physics.pmx').is_file())):
        raise ValueError('Invalid spare directory')
    pipe=RequestPipe(root,parent)
    host=None
    job=None
    try:
        setmode=api(kernel,'SetErrorMode',w.UINT,w.UINT)
        setmode(setmode(0)|0x8003)
        os.environ['TMP']=os.environ['TEMP']=str(root/'temp')
        (root/'temp').mkdir()
        runtime=root/'runtime'
        model=runtime/'UserFile/Model/physics.pmx'
        host=Host(root,parent)
        host.prefer_compat=compat
        host.request_pipe=pipe
        try:
            pipe.check()
            if first_pmx is not None:
                if first_pmx.suffix.lower()!='.pmx' or not first_pmx.is_absolute():
                    raise ValueError('Expected a PMX path')
                # Hint only. The accepted import re-runs model selection and
                # constructs the authoritative PMX, including any mapped names.
                sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
                from core.pmx.bake_mesh import physics_only
                stage_host(runtime,0,native_only=True)
                pipe.check()
                host.begin_boot(runtime)
                data=physics_only(first_pmx)
                if not data:raise ValueError('No safe reduced model')
                (root/'physics.pmx').write_bytes(data)
                del data
                pipe.check()
            else:
                stage_host(runtime,0)
            (root/'physics.pmx').replace(model)
            with model.open('rb') as stream:
                host.prepared_hash=digest_stream(stream)
            host.prepare(runtime,model)
            if send(host.main,0x843e,2,1)!=1:
                raise RuntimeError('无法暂停预览')
            host.parked=runtime
            (root/'ready').touch()
        except InterruptedError:
            if not pipe.job:
                return 0
            host.stop_process()
        except Exception:
            # A speculative startup failure must not abort the next real bake.
            host.stop_process()
            (root/'unavailable').touch()
        while True:
            if wait_process(host.parent,0)==0:
                return 0
            job=pipe.check()
            if job:break
            time.sleep(.025 if first_pmx is not None else .07)
        host.request_pipe=None
        host.job=job
        with (job/'worker.log').open('a',encoding='utf-8') as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            code = dispatch(job,host)
            if code and not (job/'cancel').exists():
                # This MMD was launched in the preloader's directory. Its
                # native log otherwise disappears when that directory retires.
                try:
                    with (root/'native.log').open('rb') as stream:
                        stream.seek(max(0, os.fstat(stream.fileno()).st_size-49152))
                        (job/'preload.log').write_bytes(stream.read(49152))
                except OSError:
                    pass
            return code
    except InterruptedError:
        return 0
    finally:
        if host:host.close()
        shutil.rmtree(root,ignore_errors=True)


def dispatch(folder, prepared=None):
    try:
        return 0 if run(folder,prepared) else 1
    except Exception as error:
        traceback.print_exc()
        if folder.is_dir():
            write_state(folder, message=str(error), error=True)
        return 1
    finally:
        if (folder/'abandoned').exists() and folder.name.startswith('mmdtools-bridge-'):
            shutil.rmtree(folder,ignore_errors=True)


if __name__=='__main__':
    if sys.argv[1]=='--first':
        sys.exit(standby(Path(sys.argv[2]),int(sys.argv[3]),True,Path(sys.argv[4])))
    if sys.argv[1]=='--next':
        sys.exit(standby(Path(sys.argv[2]),int(sys.argv[3]),sys.argv[4]=='1'))
    sys.exit(dispatch(Path(sys.argv[1])))
