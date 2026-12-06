"""Per-Blender-profile operator presets. IDs never depend on a dropdown's order.

Only visible native presets seed the catalogue on first use. Historical drop
directories and JSON backups are opt-in recovery sources, never live entries.
"""
import ast
import json
import os
from pathlib import Path
import sqlite3
import unicodedata

import bpy

GENERAL = 'mmd_tools.import_vmd'
CAMERA = GENERAL + '_camera'
GROUPS = tuple('mmd_tools.' + n for n in (
    'import_model', 'import_vmd', 'import_vmd_camera', 'import_vpd', 'export_pmx', 'export_vmd',
    'export_vpd', 'rigid_body_add', 'joint_add'))
DEFAULT = '__DEFAULT__'
CURRENT = '__CURRENT__'
_db = _path = None
_enum_strings = {}
_warnings = []
read_error = ''


def group(op):
    op = op.replace('mmd_tools_drop.', 'mmd_tools.', 1).split('@')[0]
    if op == GENERAL + '_morph':
        op = GENERAL
    if op not in GROUPS:
        raise ValueError('未知的预设类别：' + op)
    return op


def key(name):
    return unicodedata.normalize('NFC', name).casefold()


def valid(name):
    return isinstance(name, str) and 0 < len(name.strip()) <= 128 and name.strip() not in {CURRENT, DEFAULT} and all(ord(c) >= 32 for c in name)


def literal_assignments(code):
    result = {}
    for node in ast.parse(code, mode='exec').body:
        if not isinstance(node, ast.Assign):
            continue
        try:
            val = ast.literal_eval(node.value)
        except (ValueError, TypeError, SyntaxError):
            continue
        if isinstance(val, tuple):
            val = list(val)
        if isinstance(val, set):
            val = sorted(val)
        if not isinstance(val, (str, float, int, tuple, list, bool)):
            continue
        for t in node.targets:
            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == 'op':
                result[t.attr] = val
    return result


def legacy_rows(op, extras=False):
    script = Path(bpy.utils.user_resource('SCRIPTS'))
    config = Path(bpy.utils.user_resource('CONFIG'))
    names = [op]
    if extras:
        if op == GENERAL:
            names += [GENERAL + '_morph']
        names += [n.replace('mmd_tools.', 'mmd_tools_drop.') for n in names.copy()]
    seen = set()
    for n in names:
        dirs = [script/'presets/operator'/n, *map(Path, bpy.utils.preset_paths('operator/' + n))]
        if extras:
            dirs.extend([config/'presets/operator'/n, *map(Path, bpy.utils.preset_paths(n))])
        for d in dirs:
            marker = os.path.normcase(str(d.resolve()))
            if marker in seen or not d.is_dir():
                continue
            seen.add(marker)
            for p in sorted(d.glob('*.py')):
                if p.name.startswith('.') or not valid(p.stem):
                    continue
                try:
                    fields = literal_assignments(p.read_text(encoding='utf-8-sig'))
                except (OSError, SyntaxError, ValueError, UnicodeError, RecursionError):
                    continue
                if fields:
                    yield p.stem, fields


def old_defaults():
    p = Path(bpy.utils.user_resource('CONFIG'))/'mmd_tools_public/default_operator_presets.json'
    try:
        data = json.loads(p.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _import(cx, extras):
    count = 0
    for g in GROUPS:
        excluded={k for k, in cx.execute("select nkey from deleted where grp=?",(g,))}
        for name, body in legacy_rows(g, extras):
            if key(name) in excluded:continue
            count += cx.execute('insert or ignore into library(grp,nkey,name,body) values(?,?,?,?)',
                                (g,key(name),name,json.dumps(body,ensure_ascii=False))).rowcount
    for slot, rec in old_defaults().items():
        if not isinstance(rec, dict) or not valid(rec.get('name')):
            continue
        try:
            g = group(slot)
        except ValueError:
            continue
        n = rec['name']
        if cx.execute('select 1 from deleted where grp=? and nkey=?',(g,key(n))).fetchone():continue
        if extras and isinstance(rec.get('code'), str):
            try:
                fields = literal_assignments(rec['code'])
            except (ValueError, SyntaxError, RecursionError):
                fields = {}
            if fields:
                count += cx.execute('insert or ignore into library(grp,nkey,name,body) values(?,?,?,?)',
                                    (g,key(n),n,json.dumps(fields,ensure_ascii=False))).rowcount
        if not extras:
            cx.execute('insert or ignore into defaults(slot,id) select ?,id from library where grp=? and nkey=?',
                       (slot,g,key(n)))
    return count


def connection():
    global _db, _path
    path = Path(bpy.utils.user_resource('CONFIG'))/'mmd_tools_public/operator_presets_v2.sqlite3'
    if _db is not None and _path == path:
        return _db
    close()
    path.parent.mkdir(parents=True, exist_ok=True)
    cx = sqlite3.connect(str(path),timeout=1)
    try:
        cx.execute('pragma foreign_keys=on')
        with cx:
            cx.execute('begin immediate')
            version, = cx.execute('pragma user_version').fetchone()
            if version == 0:
                cx.execute('create table library(id integer primary key autoincrement,grp text not null,nkey text not null,name text not null,body text not null,unique(grp,nkey))')
                cx.execute('create table defaults(slot text primary key,id integer not null references library(id) on delete cascade)')
                cx.execute('create table deleted(grp text,nkey text,primary key(grp,nkey))')
                _import(cx,False)
            elif version == 1:
                cx.execute('create table if not exists deleted(grp text,nkey text,primary key(grp,nkey))')
            elif version not in (2,3):
                raise ValueError('预设库版本不兼容，请保留预设库并更新插件')
            if version in (1,2):
                # A v2 row has no type provenance. Keep it as a model preset.
                # Restore camera data only from an actual camera directory or a
                # previously assigned camera default; never clone the whole list.
                cx.execute('insert or ignore into deleted select ?,nkey from deleted where grp=?',(CAMERA,GENERAL))
                dead={k for k, in cx.execute('select nkey from deleted where grp=?',(CAMERA,))}
                def camera_entry(name, body):
                    if key(name) in dead:return
                    cx.execute('insert or ignore into library(grp,nkey,name,body) values(?,?,?,?)',
                               (CAMERA,key(name),name,body))
                    return cx.execute('select id from library where grp=? and nkey=?',(CAMERA,key(name))).fetchone()[0]
                for name,fields in legacy_rows(CAMERA):
                    camera_entry(name,json.dumps(fields,ensure_ascii=False))
                for slot,name,body in cx.execute('select slot,name,body from defaults join library using(id) where slot in (?,?)',
                                                (CAMERA,CAMERA+'@60')).fetchall():
                    ident=camera_entry(name,body)
                    if ident:cx.execute('update defaults set id=? where slot=?',(ident,slot))
                    else:cx.execute('delete from defaults where slot=?',(slot,))
            cx.execute('pragma user_version=3')
    except Exception:
        cx.close()
        raise
    _db,_path = cx,path
    for g in GROUPS:
        tidy(g)
    return cx


def close():
    global _db,_path
    if _db is not None:
        _db.close()
    _db = _path = None
    _enum_strings.clear()


def recover():
    cx=connection()
    with cx:
        total=_import(cx,True)
    for g in GROUPS:tidy(g)
    return total


def _read(query, params):
    global read_error
    try:
        result = connection().execute(query, params).fetchall()
    except (OSError, sqlite3.Error, ValueError) as exc:
        # A damaged or read-only configuration must never prevent opening an
        # import dialog. Do not recreate a damaged DB or report a save success.
        read_error = str(exc)
        return []
    read_error = ''
    return result


def rows(op):
    return _read('select id,name from library where grp=? order by nkey',(group(op),))


def entry(op, ident):
    records=_read('select name,body from library where grp=? and id=?',(group(op),ident))
    return (records[0][0],json.loads(records[0][1])) if records else None


def add(op,name,body):
    name=name.strip()
    if not valid(name) or not body:
        raise ValueError('请输入有效名称，并确认有可保存的参数')
    cx=connection()
    try:
        with cx:
            ident=cx.execute('insert into library(grp,nkey,name,body) values(?,?,?,?)',
                              (group(op),key(name),name,json.dumps(body,ensure_ascii=False,allow_nan=False))).lastrowid
            cx.execute('delete from deleted where grp=? and nkey=?',(group(op),key(name)))
        tidy(group(op),key(name))
        return ident
    except sqlite3.IntegrityError as exc:
        raise ValueError('已有同名预设，请换个名称；原预设未被覆盖') from exc


def remove(op,ident):
    cx=connection()
    with cx:
        row=cx.execute('select nkey from library where grp=? and id=?',(group(op),ident)).fetchone()
        if not row:
            raise ValueError('预设已不存在')
        cx.execute('insert or ignore into deleted values(?,?)',(group(op),row[0]))
        cx.execute('delete from library where grp=? and id=?',(group(op),ident))
    tidy(group(op),row[0])


def default_id(slot):
    rows=_read('select id from defaults where slot=?',(slot,))
    return rows[0][0] if rows else 0


def callbacks(operator, property_name, slot=None):
    slot=slot or operator
    def get(_):
        return default_id(slot)
    def set_(_, value):
        cx=connection()
        with cx:
            if value and entry(operator,value):
                cx.execute('insert or replace into defaults values(?,?)',(slot,value))
            else:
                cx.execute('delete from defaults where slot=?',(slot,))
    return get,set_


def items(op,dialog=False):
    # RNA borrows Python strings. Retain complete tuples returned by all callbacks.
    def keep(item):
        return _enum_strings.setdefault(item,item)
    ret=[keep((DEFAULT,'默认','使用内置默认值',1 if dialog else 0))]
    if dialog:
        ret.insert(0,keep((CURRENT,'当前设置','当前窗口参数，不是已保存的预设',0)))
    return ret+[keep((name,name,'使用此预设',i+int(dialog))) for i,name in rows(op)]

def _owned(path, roots):
    # Never remove add-on files, linked directories, system or external presets.
    resolved=path.resolve()
    return (not bpy.utils.is_path_builtin(str(resolved)) and
            any(resolved.is_relative_to(root.resolve()) for root in roots) and
            os.path.normcase(os.path.abspath(path))==os.path.normcase(str(resolved)))


def tidy(op, only=None):
    # The database edit is already durable. A locked legacy file must not
    # make the operator claim that the *catalogue* edit was cancelled.
    try:
        prune(op,only)
    except OSError as exc:
        msg='预设库已更新，旧文件暂时无法清理：'+str(exc)
        print('MMD Tools:',msg)
        _warnings.append(msg)


def report_cleanup(operator):
    if _warnings:
        operator.report({'WARNING'},_warnings[-1])
        _warnings.clear()


def prune(op, only=None):
    """Remove obsolete copies only after the winning catalogue edit has committed."""
    cx=connection()
    active={k:json.loads(b) for k,b in cx.execute('select nkey,body from library where grp=?',(op,))}
    dead={k for k, in cx.execute('select nkey from deleted where grp=?',(op,))}
    cfg=Path(bpy.utils.user_resource('CONFIG'))
    scripts=Path(bpy.utils.user_resource('SCRIPTS'))
    owned=[scripts/'presets',cfg/'presets']
    names=[op]+([GENERAL+'_morph'] if op==GENERAL else [])
    names+= [n.replace('mmd_tools.','mmd_tools_drop.') for n in names.copy()]
    kept=set()
    for n in names:
        for base in owned:
            for d in (base/'operator'/n,base/n):
                if not d.is_dir():continue
                for path in sorted(d.glob('*.py')):
                    k=key(path.stem)
                    if only is not None and k!=only:continue
                    if not path.is_file() or not _owned(path,owned):continue
                    if k not in dead and k not in kept:
                        if k not in active:
                            # Unique drag-only file: retain it without making
                            # it a live preset. Later same-name aliases lose.
                            kept.add(k)
                            continue
                        try: equal=literal_assignments(path.read_text(encoding='utf-8-sig'))==active[k]
                        except (ValueError, SyntaxError, UnicodeError, RecursionError): equal=False
                        if equal:
                            kept.add(k)
                            continue
                    path.unlink()
    # Do not resurrect a selection through the old add-on's inline script backup.
    path=cfg/'mmd_tools_public/default_operator_presets.json'
    if path.is_file() and _owned(path,[cfg/'mmd_tools_public']):
        data=old_defaults()
        changed=False
        for slot,rec in list(data.items()):
            try: g=group(slot)
            except ValueError:continue
            if g!=op or not isinstance(rec,dict) or not valid(rec.get('name')):continue
            k=key(rec['name'])
            if only is not None and k!=only:continue
            if k in dead:
                del data[slot];changed=True
            elif (k in active or k in kept) and 'code' in rec:
                del rec['code'];changed=True
        if changed:
            import tempfile
            fd,temp=tempfile.mkstemp(dir=str(path.parent),suffix='.tmp')
            try:
                with os.fdopen(fd,'w',encoding='utf8') as f:
                    json.dump(data,f,ensure_ascii=False,indent=2)
                os.replace(temp,path)
            finally:
                if os.path.exists(temp):os.unlink(temp)
