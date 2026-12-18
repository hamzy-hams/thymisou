"""Bank-local I/O anchored to directory descriptors (Linux, no symlink traversal)."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import uuid

from .brand import env_get


LAYOUT_MARKER = '.myself-layout'
LAYOUT_SCHEMA = 'myself.layout/v2'
V1_FAIL_MESSAGE = 'v1 layout detected; run `myself.py migrate --to <bank>`'


def code_root() -> Path:
    """Directory containing the memory engine code (or bundled templates/docs inside a wheel)."""
    pkg_dir = Path(__file__).resolve().parent
    parent = pkg_dir.parent
    bundled = pkg_dir / '_bundled'
    if not (parent / 'templates').is_dir() and (bundled / 'templates').is_dir():
        return bundled
    return parent


def config_dir() -> Path:
    """Per-user configuration directory holding the default bank pointer."""
    override = env_get('CONFIG_HOME')
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get('XDG_CONFIG_HOME', '').strip()
    base = (Path(xdg).expanduser() if xdg else (Path.home() / '.config')).resolve()
    tymis_dir = base / 'tymis'
    myself_dir = base / 'myself'
    if tymis_dir.exists() and not myself_dir.exists():
        return tymis_dir
    if myself_dir.exists():
        return myself_dir
    return myself_dir if (code_root() / 'personal_app').is_dir() else tymis_dir


def bank_pointer_file() -> Path:
    return config_dir() / 'bank'


def _read_bank_pointer() -> Path | None:
    pointer = bank_pointer_file()
    try:
        if not pointer.is_file():
            return None
        for line in pointer.read_text(encoding='utf-8').splitlines():
            stripped = line.strip()
            if stripped:
                return Path(stripped).expanduser().resolve()
    except OSError:
        return None
    return None


def bank_root(default: Path | None = None) -> Path:
    """Resolve active memory bank root: TYMIS_BANK_ROOT / MYSELF_BANK_ROOT -> config pointer -> code_root."""
    env_root = env_get('BANK_ROOT')
    if env_root:
        return Path(env_root).expanduser().resolve()
    if default is None:
        pointed = _read_bank_pointer()
        if pointed is not None:
            return pointed
        return code_root().resolve()
    return Path(default).expanduser().resolve()


def is_v1_layout(root: Path | None = None, *, c_root: Path | None = None) -> bool:
    """Detect whether code and bank are still combined in the v1 layout."""
    b = Path(root).resolve() if root is not None else bank_root()
    c = Path(c_root).resolve() if c_root is not None else code_root()
    return b == c and (b / 'facts').is_dir() and not (b / LAYOUT_MARKER).is_file()


def check_v1_allowed(root: Path, raw_argv: list[str], *, standalone_memory: bool = False) -> bool:
    """Fail-closed guard for v1 layout: allow only migrate, doctor, hooks status, hook, or help."""
    if not is_v1_layout(root):
        return True
    if any(arg in ('-h', '--help') for arg in raw_argv):
        return True
    tokens: list[str] = []
    skip_next = False
    for arg in raw_argv:
        if skip_next:
            skip_next = False
            continue
        if arg == '--root':
            skip_next = True
            continue
        if arg.startswith('--root='):
            continue
        tokens.append(arg)
    if not tokens:
        return False
    if standalone_memory:
        return tokens[0] == 'doctor'
    if tokens[0] in ('migrate', 'hook', 'doctor'):
        return True
    if len(tokens) >= 2 and tokens[:2] in (['memory', 'doctor'], ['hooks', 'status'], ['hooks', 'doctor']):
        return True
    return False


class BankFiles:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def relative(self, path):
        path = Path(path)
        if path.is_absolute():
            path = path.relative_to(self.root)
        if not path.parts or any(p in ('..', '') for p in path.parts):
            raise ValueError(f'Path outside bank or invalid: {path}')
        return path

    @contextmanager
    def parent(self, path, create=False):
        path = self.relative(path)
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in path.parts[:-1]:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd, path.name
        finally:
            os.close(fd)

    def read(self, path):
        path=self.read_alias(path)
        with self.parent(path) as (parent, name):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, 'rb') as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise ValueError(f'Source must be a regular file: {path}')
                raw = stream.read()
                after = os.fstat(stream.fileno())
                fields = ('st_mtime_ns', 'st_ctime_ns', 'st_size', 'st_ino', 'st_dev')
                if any(getattr(before, k) != getattr(after, k) for k in fields):
                    raise ValueError(f'Source changed while reading; retry: {path}')
                # Also detect an atomic replacement while the open descriptor was read.
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if any(getattr(after, k) != getattr(current, k) for k in fields):
                    raise ValueError(f'Source changed while reading; retry: {path}')
                return raw, after

    def stat(self, path):
        path=self.read_alias(path)
        with self.parent(path) as (parent, name):
            result = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(result.st_mode):
                raise ValueError(f'Source must be a local regular file without symlinks: {path}')
            return result

    def write(self, path, text):
        """Replace one regular file, never follow parents or the destination symlink."""
        self.write_bytes(path, text.encode('utf-8'))

    def write_bytes(self, path, content):
        """Preserve exact evidence bytes with the same atomic/path protections."""
        if not isinstance(content, bytes):
            raise TypeError('content must be bytes')
        if self.read_alias(path)!=self.relative(path):
            raise ValueError('Legacy path is a read-only alias; write to the new canonical location')
        with self.parent(path, create=True) as (parent, name):
            try:
                current = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(current.st_mode):
                    raise ValueError(f'Destination must be a regular file without symlinks: {path}')
            except FileNotFoundError:
                pass
            temporary = '.' + name + '.' + uuid.uuid4().hex + '.tmp'
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
            stream = None
            try:
                stream = os.fdopen(fd, 'wb')
                with stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                if stream is None:
                    os.close(fd)
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass

    def read_alias(self,path):
        from .relocations import read_alias
        return read_alias(self,path)

    def walk_markdown(self, directory, *, max_depth: int | None = None):
        """One stat per entry; reject symlink directories instead of silently omitting them."""
        def walk(fd, relative, depth: int):
            with os.scandir(fd) as entries:
                for entry in entries:
                    path = relative / entry.name
                    if entry.is_symlink():
                        if max_depth is None or depth < max_depth or entry.name.endswith('.md'):
                            raise ValueError(f'Source must be a local file without symlinks: {path}')
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if max_depth is not None and depth >= max_depth:
                            continue
                        child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                        dir_fd=fd)
                        try:
                            yield from walk(child, path, depth + 1)
                        finally:
                            os.close(child)
                    elif entry.name.endswith('.md') and entry.is_file(follow_symlinks=False):
                        yield str(path), entry.stat(follow_symlinks=False)
        try:
            rel_dir = self.relative(directory)
            with self.parent(rel_dir / '_') as (fd, _):
                yield from walk(fd, rel_dir, 0)
        except FileNotFoundError:
            return
