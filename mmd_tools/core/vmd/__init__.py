# -*- coding: utf-8 -*-
import collections
import gc
from functools import lru_cache
from io import BytesIO
import logging
import struct
import os
import tempfile


class InvalidFileError(Exception):
    pass

## vmd仕様の文字列をstringに変換
def _toShiftJisString(byteString):
    return byteString.split(b'\x00')[0].decode('shift_jis', errors='replace')

def _toShiftJisBytes(string):
    return string.encode('shift_jis', errors='replace')


class Header:
    VMD_SIGN = b'Vocaloid Motion Data 0002'
    def __init__(self):
        self.signature = None
        self.model_name = ''

    def load(self, fin):
        self.signature, = struct.unpack('<30s', fin.read(30))
        if self.signature[:len(self.VMD_SIGN)] != self.VMD_SIGN:
            raise InvalidFileError('File signature "%s" is invalid.'%self.signature)
        self.model_name = _toShiftJisString(struct.unpack('<20s', fin.read(20))[0])

    def save(self, fin):
        fin.write(struct.pack('<30s', self.VMD_SIGN))
        fin.write(struct.pack('<20s', _toShiftJisBytes(self.model_name)))

    def __repr__(self):
        return '<Header model_name %s>'%(self.model_name)


class BoneFrameKey:
    _record = struct.Struct('<I3f4f64b')

    def __init__(self):
        self.frame_number = 0
        self.location = []
        self.rotation = []
        self.interp = []

    def load(self, fin):
        values = self._record.unpack(fin.read(self._record.size))
        self.frame_number = values[0]
        self.location = list(values[1:4])
        self.rotation = list(values[4:8])
        if not any(self.rotation):
            self.rotation = (0, 0, 0, 1)
        self.interp = list(values[8:])

    def save(self, fin):
        x, y, z = self.location
        qx, qy, qz, qw = self.rotation
        fin.write(self._record.pack(self.frame_number, x, y, z, qx, qy, qz, qw, *self.interp))

    def __repr__(self):
        return '<BoneFrameKey frame %s, loa %s, rot %s>'%(
            str(self.frame_number),
            str(self.location),
            str(self.rotation),
            )


class _ImportBoneFrameKey:
    """The importer edits timestamps but only reads transform and control tuples."""
    __slots__ = ('frame_number', 'location', '_rotation', 'interp')
    _quaternion = struct.Struct('<4f')
    _record = BoneFrameKey._record
    save = BoneFrameKey.save
    __repr__ = BoneFrameKey.__repr__

    @property
    def rotation(self):
        rotation = self._quaternion.unpack(self._rotation)
        return rotation if any(rotation) else (0, 0, 0, 1)


class ShapeKeyFrameKey:
    def __init__(self):
        self.frame_number = 0
        self.weight = 0.0

    def load(self, fin):
        self.frame_number, = struct.unpack('<L', fin.read(4))
        self.weight, = struct.unpack('<f', fin.read(4))

    def save(self, fin):
        fin.write(struct.pack('<L', self.frame_number))
        fin.write(struct.pack('<f', self.weight))

    def __repr__(self):
        return '<ShapeKeyFrameKey frame %s, weight %s>'%(
            str(self.frame_number),
            str(self.weight),
            )


class CameraKeyFrameKey:
    def __init__(self):
        self.frame_number = 0
        self.distance = 0.0
        self.location = []
        self.rotation = []
        self.interp = []
        self.angle = 0.0
        self.persp = True

    def load(self, fin):
        self.frame_number, = struct.unpack('<L', fin.read(4))
        self.distance, = struct.unpack('<f', fin.read(4))
        self.location = list(struct.unpack('<fff', fin.read(4*3)))
        self.rotation = list(struct.unpack('<fff', fin.read(4*3)))
        self.interp = list(struct.unpack('<24b', fin.read(24)))
        self.angle, = struct.unpack('<L', fin.read(4))
        self.persp, = struct.unpack('<b', fin.read(1))
        self.persp = (self.persp == 0)

    def save(self, fin):
        fin.write(struct.pack('<L', self.frame_number))
        fin.write(struct.pack('<f', self.distance))
        fin.write(struct.pack('<fff', *self.location))
        fin.write(struct.pack('<fff', *self.rotation))
        fin.write(struct.pack('<24b', *self.interp))
        fin.write(struct.pack('<L', self.angle))
        fin.write(struct.pack('<b', 0 if self.persp else 1))

    def __repr__(self):
        return '<CameraKeyFrameKey frame %s, distance %s, loc %s, rot %s, angle %s, persp %s>'%(
            str(self.frame_number),
            str(self.distance),
            str(self.location),
            str(self.rotation),
            str(self.angle),
            str(self.persp),
            )


class LampKeyFrameKey:
    def __init__(self):
        self.frame_number = 0
        self.color = []
        self.direction = []

    def load(self, fin):
        self.frame_number, = struct.unpack('<L', fin.read(4))
        self.color = list(struct.unpack('<fff', fin.read(4*3)))
        self.direction = list(struct.unpack('<fff', fin.read(4*3)))

    def save(self, fin):
        fin.write(struct.pack('<L', self.frame_number))
        fin.write(struct.pack('<fff', *self.color))
        fin.write(struct.pack('<fff', *self.direction))

    def __repr__(self):
        return '<LampKeyFrameKey frame %s, color %s, direction %s>'%(
            str(self.frame_number),
            str(self.color),
            str(self.direction),
            )


class SelfShadowFrameKey:
    def __init__(self):
        self.frame_number = 0
        self.mode = 0 # 0: none, 1: mode1, 2: mode2
        self.distance = 0.0

    def load(self, fin):
        self.frame_number, = struct.unpack('<L', fin.read(4))
        self.mode, = struct.unpack('<b', fin.read(1))
        if self.mode not in range(3):
            logging.warning(' * Invalid self shadow mode %d at frame %d', self.mode, self.frame_number)
            raise struct.error
        distance, = struct.unpack('<f', fin.read(4))
        self.distance = 10000 - distance*100000
        logging.info('    %s', self)

    def save(self, fin):
        fin.write(struct.pack('<L', self.frame_number))
        fin.write(struct.pack('<b', self.mode))
        distance = (10000 - self.distance)/100000
        fin.write(struct.pack('<f', distance))

    def __repr__(self):
        return '<SelfShadowFrameKey frame %s, mode %s, distance %s>'%(
            str(self.frame_number),
            str(self.mode),
            str(self.distance),
            )


class PropertyFrameKey:
    def __init__(self):
        self.frame_number = 0
        self.visible = True
        self.ik_states = [] # list of (ik_name, enable/disable)

    def load(self, fin):
        self.frame_number, = struct.unpack('<L', fin.read(4))
        self.visible, = struct.unpack('<b', fin.read(1))
        count, = struct.unpack('<L', fin.read(4))
        for i in range(count):
            ik_name = _toShiftJisString(struct.unpack('<20s', fin.read(20))[0])
            state, = struct.unpack('<b', fin.read(1))
            self.ik_states.append((ik_name, state))

    def save(self, fin):
        fin.write(struct.pack('<L', self.frame_number))
        fin.write(struct.pack('<b', 1 if self.visible else 0))
        fin.write(struct.pack('<L', len(self.ik_states)))
        for ik_name, state in self.ik_states:
            fin.write(struct.pack('<20s', _toShiftJisBytes(ik_name)))
            fin.write(struct.pack('<b', 1 if state else 0))

    def __repr__(self):
        return '<PropertyFrameKey frame %s, visible %s, ik_states %s>'%(
            str(self.frame_number),
            str(self.visible),
            str(self.ik_states),
            )


class _AnimationBase(collections.defaultdict):
    def __init__(self):
        collections.defaultdict.__init__(self, list)

    @staticmethod
    def frameClass():
        raise NotImplementedError

    def load(self, fin):
        count, = struct.unpack('<L', fin.read(4))
        logging.info('loading %s... %d', self.__class__.__name__, count)
        # Bone and morph tracks repeat the same encoded name on every frame.
        decode = lru_cache(maxsize=1024)(_toShiftJisString)
        cls = self.frameClass()
        for i in range(count):
            name = decode(struct.unpack('<15s', fin.read(15))[0])
            frameKey = cls()
            frameKey.load(fin)
            self[name].append(frameKey)

    def load_first_channel_keys(self, fin, name_record):
        """Read one real key per channel for matching a model before a bake."""
        count, = struct.unpack('<I', fin.read(4))
        frame_type = self.frameClass()
        seen = set()
        while count:
            records = min(count, 8192)
            data = fin.read(records * name_record.size)
            if len(data) != records * name_record.size:
                raise struct.error('incomplete VMD keyframes')
            for index, (raw_name,) in enumerate(name_record.iter_unpack(data)):
                if raw_name in seen:
                    continue
                seen.add(raw_name)
                name = _toShiftJisString(raw_name)
                if name not in self:
                    key = frame_type()
                    offset = index * name_record.size
                    key.load(BytesIO(data[offset + 15:offset + name_record.size]))
                    self[name].append(key)
            count -= records

    def save(self, fin):
        count = sum([len(i) for i in self.values()])
        fin.write(struct.pack('<L', count))
        for name, frameKeys in self.items():
            name_data = struct.pack('<15s', _toShiftJisBytes(name))
            for frameKey in frameKeys:
                fin.write(name_data)
                frameKey.save(fin)


class _AnimationListBase(list):
    def __init__(self):
        list.__init__(self)

    @staticmethod
    def frameClass():
        raise NotImplementedError

    def load(self, fin):
        count, = struct.unpack('<L', fin.read(4))
        logging.info('loading %s... %d', self.__class__.__name__, count)
        for i in range(count):
            cls = self.frameClass()
            frameKey = cls()
            frameKey.load(fin)
            self.append(frameKey)

    def save(self, fin):
        fin.write(struct.pack('<L', len(self)))
        for frameKey in self:
            frameKey.save(fin)


class BoneAnimation(_AnimationBase):
    name_record = struct.Struct('<15s96x')
    _import_record = struct.Struct('<15sI12s16s64s')
    def __init__(self):
        _AnimationBase.__init__(self)

    @staticmethod
    def frameClass():
        return BoneFrameKey

    def load_for_import(self, fin, *, bridge_batch=False, allow_sparse=False):
        """Read fixed-width records in blocks for the importer's read-only tracks."""
        count, = struct.unpack('<I', fin.read(4))
        logging.info('loading %s... %d', self.__class__.__name__, count)
        decode = lru_cache(maxsize=1024)(_toShiftJisString)
        if bridge_batch:
            from .dense_bridge import read_tracks
            start = fin.tell()
            packed = read_tracks(fin, count, decode, _ImportBoneFrameKey, allow_sparse=allow_sparse)
            if packed is not None:
                self.update(packed)
                return
            fin.seek(start)
        # Baked files often repeat the identical 64 handle bytes for every key.
        # Share immutable signed controls for import; File.load() keeps handing
        # editors independently mutable lists on its normal public path.
        controls = lru_cache(maxsize=256)(struct.Struct('<64b').unpack)
        # Physics bones commonly keep their rest translation for the entire
        # dance. Key by the raw bits so signed zeros survive a VMD round-trip.
        location = lru_cache(maxsize=256)(struct.Struct('<3f').unpack)
        record = self._import_record
        # These keys only reference immutable values. Repeated cyclic-GC
        # scans while constructing a large track visit the same live keys.
        pause_gc = count >= 65536 and gc.isenabled()
        if pause_gc:
            gc.disable()
        try:
            while count:
                batch = min(count, 8192)
                data = fin.read(batch * record.size)
                if len(data) != batch * record.size:
                    raise struct.error('incomplete VMD bone keyframes')
                for name, tick, xyz, rotation, interp in record.iter_unpack(data):
                    key = _ImportBoneFrameKey()
                    key.frame_number = tick
                    key.location = location(xyz)
                    key._rotation = rotation
                    key.interp = controls(interp)
                    self[decode(name)].append(key)
                count -= batch
        finally:
            if pause_gc:
                gc.enable()


class ShapeKeyAnimation(_AnimationBase):
    name_record = struct.Struct('<15s8x')
    def __init__(self):
        _AnimationBase.__init__(self)

    @staticmethod
    def frameClass():
        return ShapeKeyFrameKey


class CameraAnimation(_AnimationListBase):
    def __init__(self):
        _AnimationListBase.__init__(self)

    @staticmethod
    def frameClass():
        return CameraKeyFrameKey


class LampAnimation(_AnimationListBase):
    def __init__(self):
        _AnimationListBase.__init__(self)

    @staticmethod
    def frameClass():
        return LampKeyFrameKey


class SelfShadowAnimation(_AnimationListBase):
    def __init__(self):
        _AnimationListBase.__init__(self)

    @staticmethod
    def frameClass():
        return SelfShadowFrameKey


class PropertyAnimation(_AnimationListBase):
    def __init__(self):
        _AnimationListBase.__init__(self)

    @staticmethod
    def frameClass():
        return PropertyFrameKey


class _FingerprintReader:
    """Hash the exact bytes imported, including skipped sections, in one pass."""

    def __init__(self, stream):
        self._stream = stream
        self.tell = stream.tell
        from .bridge_timing import motion_hash
        self.digest = motion_hash()

    def read(self, size):
        data = self._stream.read(size)
        self.digest.update(data)
        return data

    def seek(self, size, whence):
        # The VMD reader only skips forward. Bound memory even for bad counts.
        if whence != 1 or size < 0:
            raise ValueError('expected a forward VMD skip')
        while size:
            chunk = self.read(min(size, 1 << 20))
            if not chunk:
                raise struct.error('incomplete skipped section')
            size -= len(chunk)

    def finish(self):
        while self.read(1 << 20):
            pass
        return self.digest.hexdigest()


class File:
    def __init__(self):
        self.filepath = None
        self.header = None
        self.boneAnimation = None
        self.shapeKeyAnimation = None
        self.cameraAnimation = None
        self.lampAnimation = None
        self.selfShadowAnimation = None
        self.propertyAnimation = None

    def load(self, **args):
        path = args['filepath']

        self.source_digest = ''
        with open(path, 'rb') as fin:
            end = os.fstat(fin.fileno()).st_size
            if args.get('fingerprint'):
                fin = _FingerprintReader(fin)
            self.filepath = path
            self.header = Header()
            self.boneAnimation = BoneAnimation()
            self.shapeKeyAnimation = ShapeKeyAnimation()
            self.cameraAnimation = CameraAnimation()
            self.lampAnimation = LampAnimation()
            self.selfShadowAnimation = SelfShadowAnimation()
            self.propertyAnimation = PropertyAnimation()

            try:
                self.header.load(fin)
            except struct.error as exc:
                raise InvalidFileError('VMD 文件头不完整：%s' % path) from exc
            sections = (('骨骼', self.boneAnimation), ('表情', self.shapeKeyAnimation),
                        ('相机', self.cameraAnimation), ('灯光', self.lampAnimation),
                        ('阴影', self.selfShadowAnimation), ('显示与 IK', self.propertyAnimation))
            wanted = args.get('sections')
            names = ('bone', 'morph', 'camera', 'lamp', 'shadow', 'property')
            strides = (111, 23, 61, 28, 9)
            for index, (label, section) in enumerate(sections):
                # Older writers omit trailing sections entirely.
                if index and fin.tell() == end:
                    break
                try:
                    if wanted is not None and names[index] not in wanted:
                        count, = struct.unpack('<I', fin.read(4))
                        if index < len(strides):
                            fin.seek(count * strides[index], 1)
                        else:
                            for _ in range(count):
                                _, _, switches = struct.unpack('<IBI', fin.read(9))
                                fin.seek(switches * 21, 1)
                        if fin.tell() > end:
                            raise struct.error('incomplete skipped section')
                    elif args.get('first_channel_keys_only') and isinstance(section, _AnimationBase):
                        section.load_first_channel_keys(fin, section.name_record)
                    elif args.get('compact_bone_keys') and isinstance(section, BoneAnimation):
                        section.load_for_import(
                            fin, bridge_batch=args.get("bridge_batch", False) and not args.get("fingerprint"),
                            allow_sparse=args.get("bridge_sparse", False))
                    else:
                        section.load(fin)
                except struct.error as exc:
                    raise InvalidFileError('VMD %s段不完整或无效：%s（字节 %d）' %
                                           (label, path, fin.tell())) from exc
            if isinstance(fin, _FingerprintReader):
                self.source_digest = fin.finish()

    def save(self, **args):
        path = args.get('filepath', self.filepath)

        header = self.header or Header()
        boneAnimation = self.boneAnimation or BoneAnimation()
        shapeKeyAnimation = self.shapeKeyAnimation or ShapeKeyAnimation()
        cameraAnimation = self.cameraAnimation or CameraAnimation()
        lampAnimation = self.lampAnimation or LampAnimation()
        selfShadowAnimation = self.selfShadowAnimation or SelfShadowAnimation()
        propertyAnimation = self.propertyAnimation or PropertyAnimation()

        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)),
                                             prefix='.mmd-vmd-', suffix='.tmp', delete=False) as stream:
                temporary = stream.name
                for section in (header, boneAnimation, shapeKeyAnimation, cameraAnimation,
                                lampAnimation, selfShadowAnimation, propertyAnimation):
                    section.save(stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            temporary = None
        finally:
            if temporary is not None:
                os.unlink(temporary)

