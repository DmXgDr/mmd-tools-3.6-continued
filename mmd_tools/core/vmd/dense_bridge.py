"""Optional conversion of private bridge data to standard editable Blender curves.
Only regular, dense quaternion tracks use it. Everything else takes the original path.
"""
import hashlib
import logging
import os
import struct
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

import numpy as np

_DIGEST = '2152672333557ac3648066873dbe3b575b91960767bb8a80ca19bcdde9d9454b'
_RECORD = struct.Struct('<15s32s64s')
_KEY = struct.Struct('<I3f16s')


_library = None


def unregister():
    # Auto-load calls this on the same main thread as VMD import. The helper
    # owns no threads or live resources. Drop the entry point before closing
    # our one loader reference so an in-place ZIP upgrade can remove the DLL.
    global _library
    _kernel.cache_clear()
    if _library is not None:
        import _ctypes
        lib, _library = _library, None
        _ctypes.FreeLibrary(lib._handle)


@lru_cache(maxsize=1)
def _kernel():
    global _library
    if os.name != 'nt' or struct.calcsize('P') != 8:
        return None
    import ctypes as ct
    import bpy
    if bpy.app.version[:2] != (3, 6):
        return None
    path = Path(__file__).resolve().parents[2] / '_vendor' / ('dense36_' + _DIGEST[:12] + '.dll')
    try:
        if hashlib.sha256(path.read_bytes()).hexdigest() != _DIGEST:
            return None
        # No dependency on Blender's C ABI. Only fixed size, contiguous arrays;
        # no Blender-owned memory and no user-selected paths passed to the DLL.
        if _library is None:
            _library = ct.CDLL(str(path), winmode=0x800)
        transform = _library.dense36_v1
        ptr = np.ctypeslib.ndpointer
        transform.argtypes = [ptr(dtype=np.uint8, ndim=1, flags='C_CONTIGUOUS'), ct.c_size_t,
                              ptr(dtype=np.float32, ndim=1, flags='C_CONTIGUOUS'), ct.c_size_t,
                              ptr(dtype=np.float32, ndim=2, flags=('C_CONTIGUOUS','WRITEABLE')), ct.c_size_t]
        transform.restype = ct.c_int
        return transform
    except (OSError, AttributeError, ValueError):
        logging.debug('Optional bridge accelerator unavailable', exc_info=True)
        return None


class PackedTrack:
    """Time-ordered, one key per tick, constant interpolation only."""
    __slots__ = ('raw', 'control', 'frame', 'step', 'start', 'ticks')

    def __init__(self, raw, control, frame, start):
        self.raw = raw
        self.control = control
        self.frame = frame
        self.step = 1
        self.start = start
        self.ticks = None

    def __len__(self):
        return len(self.raw) // _KEY.size

    def __iter__(self):
        # Non-quaternion targets, nonstandard transforms, or parent checks.
        for t, x, y, z, q in _KEY.iter_unpack(self.raw):
            item = self.frame()
            item.frame_number = t * self.step
            item.location, item._rotation, item.interp = (x, y, z), q, self.control
            yield item

    def may_have_cut(self):
        """Reject only dense tracks safely below both default cut floors.

        Use deliberately *lower* limits for this screen. An ambiguous sample
        always takes the regular detector with its full temporal context.
        """
        if self.ticks is not None or len(self) > 65536 or self.step != 1:
            return True
        pose = np.frombuffer(self.raw, dtype='<f4').reshape(-1,8)[:,1:].astype(np.float64)
        if not np.isfinite(pose).all():
            return True
        dif = np.diff(pose[:,:3], axis=0)
        if np.any(np.einsum('ij,ij->i',dif,dif) >= .099**2):
            return True
        q = pose[:,3:]
        mag = np.einsum('ij,ij->i',q,q)
        if np.any(mag <= 0):
            return True
        dot = np.einsum('ij,ij->i',q[:-1],q[1:])
        # abs(dot) <= cos(6 degrees) for a turn >=12 degrees; .995
        # includes slightly smaller turns as well. Never filter on sign.
        return bool(np.any(dot*dot <= .995**2 * mag[:-1]*mag[1:]))

    def values(self, matrix, scale, previous):
        fn = _kernel()
        if fn is None:
            return None
        raw = np.frombuffer(self.raw, dtype=np.uint8)
        params = np.array([a for row in matrix for a in row] +
                          [scale, previous is not None, *(previous if previous is not None else (0.,)*4)],
                          dtype=np.float32)
        output = np.empty((len(self), 7), dtype=np.float32)
        if fn(raw, raw.nbytes, params, params.size, output, output.size) == 1:
            return output
        return None


def _group_chunks(fin, count):
    """Read up to 128K records at a time; the optional helper only groups
    identical wire labels. Decoding, duplicates and sparse tracks stay here.
    """
    import ctypes as ct
    group = _library.dense_group_v1
    group.argtypes = [ct.c_char_p,ct.c_size_t,ct.POINTER(ct.c_char),ct.c_size_t,
                      ct.POINTER(ct.c_uint32),ct.c_size_t]
    group.restype = ct.c_int
    spans = (ct.c_uint32*(32768*3))()
    batch_size = min(count,131072)
    staging = bytearray(batch_size*_KEY.size)
    view = memoryview(staging)
    chunks, pattern = defaultdict(bytearray), None
    while count:
        n = min(count,batch_size)
        data = fin.read(n*_RECORD.size)
        if len(data)!=n*_RECORD.size:
            raise struct.error('incomplete VMD bone keyframes')
        if pattern is None:
            pattern = data[47:111]
        elif data[47:111] != pattern:
            return None
        total = group(data,len(data),(ct.c_char * len(staging)).from_buffer(staging),n*_KEY.size,spans,len(spans))
        if not 0 < total <= 32768:
            return None
        pos = 0
        for i in range(total):
            index, start, end = spans[3*i], spans[3*i+1], spans[3*i+2]
            if not (index < n and pos==start < end <= n):
                return None
            off = index*_RECORD.size
            chunks[data[off:off+15]].extend(view[start*32:end*32])
            pos = end
        if pos!=n or len(chunks)>32768:
            return None
        count -= n
        del data
    return chunks, pattern


def read_tracks(fin, count, decode, frame, *, allow_sparse=False):
    """Try the common bridge layout in bounded chunks, never trust channel order.
    Caller rewinds to the bone section on a layout miss. Return no partial tracks.
    """
    if count < 32768 or count > 16000000 or _kernel() is None:
        return None
    import ctypes as ct
    try:
        packed = _group_chunks(fin,count)
    except (ct.ArgumentError, AttributeError, TypeError, ValueError):
        logging.debug('Optional VMD grouping unavailable', exc_info=True)
        return None
    if packed is None:
        return None
    chunks, pattern = packed
    result = {}
    control = struct.unpack('<64b', pattern)
    for label, raw in chunks.items():
        name = decode(label)
        if name in result:  # multiple byte spellings of one bone: preserve original merge order
            return None
        ticks = np.frombuffer(raw, dtype='<u4')[::8]
        seq = PackedTrack(raw, control, frame, int(ticks[0]))
        if len(ticks) < 32:
            result[name] = list(seq)
            continue
        if (int(ticks[-1]) - int(ticks[0]) != len(ticks)-1 or
                not np.all(ticks[1:] == ticks[:-1]+1)):
            # The bridge can remove repeated values from the middle of
            # 30 Hz tracks. The native transform uses values in time order,
            # not frame deltas. Preserve every real timestamp for RNA.
            if not allow_sparse or not np.all(ticks[1:] > ticks[:-1]):
                result[name] = list(seq)
                continue
            seq.ticks = ticks
        result[name] = seq
    return result
