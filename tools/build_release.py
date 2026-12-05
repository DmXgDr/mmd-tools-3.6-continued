"""Build the install and source archives from this checkout, including the private runtime."""
import argparse
import ast
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
DOCS = ('README.md', 'CHANGELOG.md', 'RELEASE.md', 'LICENSE')
RUNTIME = 'mmd_tools/_vendor/quickvmd/runtime.zip'
SOLVER = 'mmd_tools/_vendor/mmd932/bin/win_amd64/mmd_physics_solver_mmd_abi6.dll'
NATIVE_SOURCE = 'third_party/MMD-Station-MMD932-solver-source-74001a7.zip'


def members(folder):
    for path in sorted(folder.rglob('*')):
        if (path.is_file() and '__pycache__' not in path.parts
                and path.suffix.lower() not in ('.pyc', '.pyo', '.blend', '.blend1', '.log')):
            yield path.relative_to(ROOT).as_posix(), path


def write_zip(path, files, prefix=''):
    with ZipFile(path, 'w') as archive:
        for name, src in sorted(files.items()):
            info = ZipInfo(prefix + name)
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, src.read_bytes(), compress_type=ZIP_STORED if name.endswith('.zip') else ZIP_DEFLATED)
    with ZipFile(path) as archive:
        if archive.testzip() or len(archive.namelist()) != len(files):
            raise ValueError(f'Damaged ZIP: {path.name}')


def build(output):
    output.mkdir(parents=True, exist_ok=True)
    addon = dict(members(ROOT/'mmd_tools'))
    shared = dict(members(ROOT/'docs')) | {name:ROOT/name for name in DOCS}
    for name, src in shared.items():
        target = 'mmd_tools/' + name
        if target not in addon or src.read_bytes() != addon[target].read_bytes():
            raise ValueError(f'Plugin and repository documentation differ: {name}')
    tree = ast.parse(addon['mmd_tools/__init__.py'].read_bytes())
    info = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node,ast.Assign)
                and any(isinstance(t,ast.Name) and t.id=='bl_info' for t in node.targets))
    version = '.'.join(map(str, info['version']))
    data = addon[RUNTIME].read_bytes()
    with ZipFile(addon[RUNTIME]) as runtime:
        if runtime.testzip() or not {'MikuMikuDance_CHS.exe','d3d9.dll','QuickVMD-source/bridge-menu.patch'}.issubset(runtime.namelist()):
            raise ValueError('Incomplete MMDBridge runtime')
    if sha256(addon[SOLVER].read_bytes()).hexdigest() != 'e84d26602b9e6aae36a8c396f1f2e658dea10a9194cc9065d024832eeed05aee':
        raise ValueError('Unexpected local solver binary')
    for name, src in addon.items():
        if name.endswith('.py'):
            compile(src.read_bytes(), name, 'exec')
    base = 'MMD-Tools-3.6-Continued'
    install = base + '-v' + version + '.zip'
    source = base + '-Source-v' + version
    files = addon | shared | dict(members(ROOT/'tools')) | {NATIVE_SOURCE:ROOT/NATIVE_SOURCE,'.gitignore':ROOT/'.gitignore'}
    with TemporaryDirectory(dir=output) as temporary:
        temp = Path(temporary)
        write_zip(temp/install, addon)
        write_zip(temp/(source+'.zip'), files, source+'/')
        with ZipFile(temp/install) as archive:
            if archive.read(RUNTIME) != data:
                raise ValueError('Private MMD runtime did not survive packaging')
        checks = ''.join(f'{sha256((temp/name).read_bytes()).hexdigest()}  {name}\n' for name in (install,source+'.zip'))
        (temp/'SHA256SUMS.txt').write_bytes(checks.encode('ascii'))
        for name in (install, source+'.zip','SHA256SUMS.txt'):
            (temp/name).replace(output/name)
        print(checks, end='')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output',type=Path, default=ROOT/'dist')
    build(parser.parse_args().output.resolve())
