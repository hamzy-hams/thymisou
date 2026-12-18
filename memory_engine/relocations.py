"""Explicit read aliases for relocated sources, without following symlinks."""
import json
import os
import stat

from pathlib import Path

MANIFEST='data/relocations.json'
LEGACY_MANIFEST='personal_app/data/relocations.json'
ALLOWED_OLD=('router/','personal_context/','activity/','android-companion/','personal_app/','tests/','scripts/',
             'memory/','knowledge/','archive/','design/','artifacts/','assets/','bspwm_pamela_setup.md',
             'active_state.md','profile.md','preferences.md','projects.md','finance.md','interests.md',
             'log_history.md','pending_questions.md')
ALLOWED_TARGETS=('personal_app','rules','reference','history','views','data')
_MANIFEST_CACHE: dict[str, tuple[tuple[str, int, int, int, int, int], dict[str, str]]] = {}


def _load_manifest_files(files) -> dict[str, str]:
    manifest = None
    for candidate in (MANIFEST, LEGACY_MANIFEST):
        try:
            with files.parent(candidate) as (directory, name):
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, 'rb') as stream:
                    stamp = os.fstat(stream.fileno())
                    if not stat.S_ISREG(stamp.st_mode) or stamp.st_size > 1024 * 1024:
                        raise ValueError('Relocation manifest must be a regular file up to 1MiB')
                    key = (candidate, stamp.st_mtime_ns, stamp.st_ctime_ns, stamp.st_size, stamp.st_ino, stamp.st_dev)
                    root_key = str(files.root)
                    cached = _MANIFEST_CACHE.get(root_key)
                    if cached and cached[0] == key:
                        return cached[1]
                    manifest = json.load(stream)
                    break
        except FileNotFoundError:
            continue
        except ValueError as exc:
            raise ValueError('Invalid relocation manifest') from exc
    if manifest is None:
        _MANIFEST_CACHE.pop(str(files.root), None)
        return {}
    if not isinstance(manifest, dict) or manifest.get('schema') != 'myself.relocations/v1' or not isinstance(manifest.get('files'), dict):
        raise ValueError('Invalid relocation manifest')
    mapping: dict[str, str] = {}
    for k, v in manifest['files'].items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError('Invalid relocation manifest')
        mapping[k] = v
    _MANIFEST_CACHE[root_key] = (key, mapping)
    return mapping


def read_alias(files, path):
    relative = files.relative(path)
    if not any(str(relative) == p.rstrip('/') or str(relative).startswith(p) for p in ALLOWED_OLD) or str(relative) in (MANIFEST, LEGACY_MANIFEST):
        return relative
    mapping = _load_manifest_files(files)
    target = mapping.get(str(relative))
    if target is None:
        for parent in relative.parents:
            if parent != Path('.') and str(parent) in mapping:
                target = f"{mapping[str(parent)]}/{relative.relative_to(parent)}"
                break
    if target is None:
        return relative
    target = files.relative(target)
    if target.parts[0] not in ALLOWED_TARGETS or str(target) in (MANIFEST, LEGACY_MANIFEST):
        raise ValueError('Alias target must reside in a valid bank or application directory')
    return target
