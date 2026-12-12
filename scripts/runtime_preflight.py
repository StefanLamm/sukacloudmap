"""Offline build gates. The frontend sealing entry point only needs Python 3.9 stdlib."""
import argparse
import ast
import hashlib
import json
from pathlib import Path
import re
import shutil

SEAL = '.suka-build.json'


def _inventory(folder, *, exclude=()):
    if folder.is_symlink() or not folder.is_dir():
        raise RuntimeError('构建目录缺失或含链接：' + folder.name)
    result = {}
    for path in sorted(folder.rglob('*')):
        if path.is_symlink():
            raise RuntimeError('构建清单不能包含链接：' + path.name)
        name = path.relative_to(folder).as_posix()
        if path.is_file() and name not in exclude:
            result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def frontend_manifest(root):
    web = root / 'frontend'
    sources = {}
    for name in ('src', 'public'):
        sources.update({name + '/' + k: v for k, v in _inventory(web / name).items()})
    for name in ('package.json', 'pnpm-lock.yaml', 'index.html', 'vite.config.ts', 'tsconfig.json'):
        path = web / name
        if path.is_symlink() or not path.is_file():
            raise RuntimeError('前端构建输入缺失或含链接：' + name)
        sources[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    dist = web / 'dist'
    assets = _inventory(dist, exclude=(SEAL,))
    if 'index.html' not in assets:
        raise RuntimeError('前端构建缺少 index.html')
    references = re.findall(r'(?:src|href)=["\']/assets/([^"\']+)["\']', (dist / 'index.html').read_text())
    if not any(name.endswith('.js') for name in references) or any('assets/' + name not in assets for name in references):
        raise RuntimeError('前端构建缺少入口脚本或引用资源')
    return dict(schema=1, sources=sources, assets=assets)


def migration_head(folder):
    """Inspect literal revisions without importing a migration or opening a database."""
    graph = {}
    for path in sorted(folder.glob('*.py')):
        if path.name == '__init__.py':
            continue
        fields = {}
        try:
            for stmt in ast.parse(path.read_bytes()).body:
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                    names = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    for target in names:
                        if isinstance(target, ast.Name) and target.id in ('revision', 'down_revision'):
                            if target.id in fields:
                                raise ValueError()
                            fields[target.id] = ast.literal_eval(stmt.value)
            rev, parent = fields['revision'], fields['down_revision']
            parents = () if parent is None else (parent,) if isinstance(parent, str) else tuple(parent)
            if not isinstance(rev, str) or not rev or any(not isinstance(p, str) or not p for p in parents):
                raise ValueError()
        except (ValueError, TypeError, KeyError, SyntaxError) as exc:
            raise RuntimeError('迁移版本声明无效：' + path.name) from exc
        if rev in graph:
            raise RuntimeError('重复迁移 ID：' + rev)
        graph[rev] = parents
    references = {p for parents in graph.values() for p in parents}
    if references - graph.keys():
        raise RuntimeError('迁移链缺少前序版本')
    heads = graph.keys() - references
    if len(heads) != 1 or sum(not parents for parents in graph.values()) != 1:
        raise RuntimeError('迁移链必须有唯一根和单一 head')
    remaining = dict(graph)
    while remaining:
        ready = [rev for rev, parents in remaining.items() if remaining.keys().isdisjoint(parents)]
        if not ready:
            raise RuntimeError('迁移链存在循环')
        for rev in ready:
            del remaining[rev]
    return next(iter(heads))


def _dependencies(root, project, package):
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    pins = {}
    for line in (root / 'requirements.lock').read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        name, sep, version = line.partition('==')
        key = canonicalize_name(name)
        if not sep or not version or key in pins:
            raise RuntimeError('Python 依赖锁格式错误或重复：' + name)
        pins[key] = version
    for raw in project['dependencies']:
        req = Requirement(raw)
        locked = pins.get(canonicalize_name(req.name))
        if not locked or locked not in req.specifier:
            raise RuntimeError('Python 依赖锁不匹配：' + req.name)
    # This project uses one pnpm v9 importer. Compare its exact direct specifiers;
    # the seal independently covers the entire file including transitive resolutions.
    lock = (root / 'frontend/pnpm-lock.yaml').read_text()
    importer = lock.partition('\nimporters:\n')[2].partition('\npackages:')[0]
    expected = {(group, name): spec for group in ('dependencies', 'devDependencies')
                for name, spec in package.get(group, {}).items()}
    actual = {}
    group = name = None
    for line in importer.splitlines():
        if match := re.fullmatch(r'    (dependencies|devDependencies):', line):
            group = match[1]
        elif match := re.fullmatch(r'      (\S+):', line):
            name = match[1].strip("'\"")
        elif line.startswith('        specifier: '):
            actual[group, name] = line.split(': ', 1)[1].strip("'\"")
    if not expected or actual != expected or '\npackages:' not in lock:
        raise RuntimeError('前端依赖锁与 package.json 不一致')


def verify_project(root):
    import tomllib
    try:
        head = migration_head(root / 'migrations/versions')
        project = tomllib.loads((root / 'pyproject.toml').read_text())['project']
        web = root / 'frontend'
        package = json.loads((web / 'package.json').read_bytes())
        version = project['version']
        if version != package['version'] or ('>V' + version + '<') not in (web / 'src/main.tsx').read_text():
            raise RuntimeError('前后端版本不一致')
        _dependencies(root, project, package)
        manifest = frontend_manifest(root)
        if json.loads((web / 'dist' / SEAL).read_bytes()) != manifest:
            raise RuntimeError('前端源码或产物清单不一致，请从干净源码重新构建')
        if not any(('V' + version).encode() in (web / 'dist' / name).read_bytes()
                   for name in manifest['assets'] if name.endswith('.js')):
            raise RuntimeError('前端产物版本不一致')
        return {'migration_head': head, 'version': version,
                'locks': {name: hashlib.sha256((root / name).read_bytes()).hexdigest()
                          for name in ('requirements.lock', 'frontend/pnpm-lock.yaml')}}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError('构建预检失败，请核对依赖锁、版本与前端构建清单：' + str(exc)) from exc


def stage_committed(root, stage, blobs, commit):
    """Copy, hash and verify the exact bytes that will be installed, before any target write."""
    for name, expected in blobs.items():
        if name == '.env.example':
            continue
        source, dest = root / name, stage / name
        if (source.resolve() != source or source.is_symlink() or not source.is_file()
                or name.startswith(('data/', '.env', '.venv/', '.cache/', 'frontend/dist/'))):
            raise RuntimeError('源文件清单包含私有、链接或不可用文件：' + name)
        content = source.read_bytes()
        digest = hashlib.new('sha1' if len(commit) == 40 else 'sha256')
        digest.update(f'blob {len(content)}\0'.encode())
        digest.update(content)
        if digest.hexdigest() != expected:
            raise RuntimeError('源码与提交不一致：' + name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        shutil.copymode(source, dest)
    dist = root / 'frontend/dist'
    if dist.resolve() != dist or not (dist / 'index.html').is_file():
        raise RuntimeError('请先测试并构建当前 test 前端。')
    shutil.copytree(dist, stage / 'frontend/dist', symlinks=True)
    _inventory(stage / 'frontend/dist')
    if any((stage / name).exists() for name in ('pyproject.toml', 'frontend/package.json', 'app/main.py')):
        return verify_project(stage)
    if (stage / 'migrations/versions').exists():
        return {'migration_head': migration_head(stage / 'migrations/versions')}
    return {}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--seal-frontend', action='store_true', required=True)
    parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    manifest = frontend_manifest(root)
    (root / 'frontend/dist' / SEAL).write_text(json.dumps(manifest, sort_keys=True))
