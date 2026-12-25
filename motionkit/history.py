"""Persist Motion edits with atomic replacement and bounded undo/redo."""

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import select
import shutil
import stat
import tempfile
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

from .document import Document, MotionError
from .graph import media_urls


LIMIT = 50
_CACHE_COUNT = 8
_CACHE_BYTES = 64 * 1024 * 1024
_cache = OrderedDict()
_scanned = set()
_lock = RLock()
_hasher = ThreadPoolExecutor(1)

_clonefile = getattr(ctypes.CDLL(None, use_errno=True), 'clonefile', None)
if _clonefile is not None:
    _clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
    _clonefile.restype = ctypes.c_int

_NO_CLONE = {errno.EXDEV, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL}


class _Cached:
    def __init__(self, st, digest, data):
        self.set_content(st, digest, data)
        self.doc = self.source = None
        self.undo = deque(maxlen=LIMIT)
        self.redo = deque(maxlen=LIMIT)

    @property
    def size(self):
        source = self.source
        return len(self.data) + (len(source) if source is not None and source is not self.data else 0)

    def set_content(self, st, digest, data):
        self.st, self.digest, self.data = st, digest, data
        self.fingerprint = _fingerprint(st)

    def document(self, path):
        if self.doc is None:
            self.doc = Document._read(self.data, path)
            self.source = self.data
        return self.doc

    def discard_document(self):
        self.doc = self.source = None
        self.undo.clear()
        self.redo.clear()


@dataclass(frozen=True, slots=True)
class _Checkpoint:
    path: Path
    data: bytes
    digest: str
    state: dict


def _path(path):
    return Path(path).expanduser().resolve()


def _fingerprint(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read_file(path):
    # Motion adds a quarantine attribute when it opens a file, which changes ctime at any moment.
    for _ in range(3):
        with path.open('rb') as handle:
            before = os.fstat(handle.fileno())
            data = handle.read()
            if _fingerprint(before) == _fingerprint(path.stat()):
                return data, before
    raise MotionError('Document changed while being read')


def _unchanged(path, entry):
    return _fingerprint(path.stat()) == entry.fingerprint or _read_file(path)[0] == entry.data


@contextmanager
def _staged(path, data, mode=0o600):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.motionkit-')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
            yield fd, temp
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def _atomic(path, data, mode=0o600):
    with _staged(path, data, mode) as (_, temp):
        os.replace(temp, path)


def _install_new(stage, destination):
    """Move `stage` to `destination`, or raise FileExistsError when something is already there."""
    try:
        os.link(stage, destination)
        return
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
    # exFAT has neither hard links nor exclusive rename, so claim the name before renaming over it.
    os.close(os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        os.replace(stage, destination)
    except OSError:
        with suppress(OSError):
            os.unlink(destination)
        raise


def _has_import(ops):
    return isinstance(ops, (list, tuple)) and any(isinstance(op, dict) and op.get('op') == 'import' for op in ops)


@contextmanager
def _media_lock(media):
    # Documents in the same folder can reuse one another's imports.
    fd = os.open(media.resolve().parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _same_media(source, other):
    with source.open('rb') as a, other.open('rb') as b:
        left, right = os.fstat(a.fileno()), os.fstat(b.fileno())
        if os.path.samestat(left, right):
            return True
        if left.st_size != right.st_size:
            return False
        while block := a.read(256 * 1024):
            if block != b.read(256 * 1024):
                return False
        return not b.read(1)


def _stage_media(source, stage):
    if _clonefile is not None:
        try:
            _clone(source, stage)
        except OSError as exc:
            if exc.errno not in _NO_CLONE:
                raise
        else:
            return
    shutil.copyfile(source, stage)


@contextmanager
def _media_imports(media, dry_run=False):
    media = media.resolve()
    created = {}
    planned = {}
    directory = None

    def copy_media(source):
        nonlocal directory
        resolved = source.resolve()
        if resolved.is_relative_to(media):
            return 'Media/' + resolved.relative_to(media).as_posix()
        with ExitStack() as temps:
            stage = None
            number = 1
            while True:
                name = source.name if number == 1 else f'{source.stem} {number}{source.suffix}'
                candidate = media / name
                relative = 'Media/' + name
                existing = planned.get(candidate, candidate)
                if os.path.lexists(existing):
                    if existing.is_file() and _same_media(source, existing):
                        return relative
                    number += 1
                    continue
                if dry_run:
                    planned[candidate] = source
                    return relative
                if stage is None:
                    try:
                        media.mkdir()
                    except FileExistsError:
                        if not media.is_dir():
                            raise MotionError(f'Not a Media folder: {media}')
                    else:
                        directory = media.stat()
                    temporary = temps.enter_context(tempfile.TemporaryDirectory(dir=media, prefix='.motionkit-'))
                    stage = Path(temporary) / 'media'
                    _stage_media(source, stage)
                    with stage.open('rb') as handle:
                        os.fsync(handle.fileno())
                        staged = os.fstat(handle.fileno())
                try:
                    _install_new(stage, candidate)
                except FileExistsError:
                    continue
                created[candidate] = staged
                return relative

    try:
        yield copy_media
    except BaseException:
        for file, staged in created.items():
            with suppress(OSError):
                if os.path.samestat(staged, file.lstat()):
                    file.unlink()
        if directory is not None:
            with suppress(OSError):
                if os.path.samestat(directory, media.lstat()):
                    media.rmdir()
        raise


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _remember(path, entry):
    _cache[path] = entry
    _cache.move_to_end(path)
    size = sum(cached.size for cached in _cache.values())
    while len(_cache) > 1 and (len(_cache) > _CACHE_COUNT or size > _CACHE_BYTES):
        _, evicted = _cache.popitem(last=False)
        size -= evicted.size


def _cached(path):
    entry = _cache.get(path)
    try:
        if entry is not None and entry.fingerprint == _fingerprint(path.stat()):
            _cache.move_to_end(path)
            return entry
        data, st = _read_file(path)
    except FileNotFoundError:
        _cache.pop(path, None)
        raise
    if entry is not None and entry.data == data:
        entry.set_content(st, entry.digest, entry.data)
    else:
        entry = _Cached(st, _digest(data), data)
    _remember(path, entry)
    return entry


def _donor(source, editing=None):
    path = _path(source)
    if path == editing:
        return Document._read(path.read_bytes(), path)
    return _cached(path).document(path)


def _installed(path, entry, st, digest, data):
    if st is None:
        _cache.pop(path, None)
    else:
        entry.set_content(st, digest, data)
        _remember(path, entry)


def _home(path):
    setting = os.environ.get('MOTIONKIT_HOME')
    base = Path(setting).expanduser() if setting else Path.home() / 'Library/Application Support/MotionKit'
    return base / 'history' / hashlib.sha1(os.fsencode(path), usedforsecurity=False).hexdigest()


@contextmanager
def _locked(path):
    directory = _home(path)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / 'lock').open('ab') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory


def _state(directory, entry):
    state_path = directory / 'state.json'
    try:
        state = json.loads(state_path.read_bytes())
    except FileNotFoundError:
        return {'current': None, 'undo': [], 'redo': [], 'outside': []}
    except (ValueError, UnicodeError) as exc:
        raise MotionError('Invalid MotionKit history state') from exc
    if 'pending' in state:
        # The replacement never happened if the document is still the same file with the same content.
        same = entry.digest == state['pending'] and state.get('inode', entry.st.st_ino) == entry.st.st_ino
        state = state['before' if same else 'after']
    return state


def _save(directory, state):
    _atomic(directory / 'state.json', json.dumps(state, separators=(',', ':')).encode('utf-8'))


def _clone(source, destination):
    if _clonefile(os.fsencode(source), os.fsencode(destination), 0):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def _snapshot(directory, ident, data, source=None):
    path = directory / (ident + '.snapshot')
    if path.exists():
        return None
    if source is not None and _clonefile is not None:
        try:
            _clone(source, path)
        except OSError as exc:
            if exc.errno not in _NO_CLONE:
                raise
        else:
            try:
                with path.open('r+b') as handle:
                    os.fsync(handle.fileno())
            except OSError:
                with suppress(OSError):
                    path.unlink()
                raise
            return path
    _atomic(path, data)
    return path


def _read_snapshot(directory, ident):
    data = (directory / (ident + '.snapshot')).read_bytes()
    if _digest(data) != ident:
        raise MotionError('MotionKit history snapshot is damaged')
    return data


def _outside(state, actual):
    return state['current'] is not None and state['current'] != actual


def _retain(before, actual, current, undo, redo):
    archived = list(before['outside'])
    if _outside(before, actual):
        archived.append(before['current'])
    undo = undo[-LIMIT:]
    redo = redo[:LIMIT - len(undo)]
    used = {current, *undo, *redo}
    outside = []
    for item in reversed(archived):
        if item not in used and len(undo) + len(redo) + len(outside) < LIMIT:
            used.add(item)
            outside.append(item)
    return {'current': current, 'undo': undo, 'redo': redo, 'outside': list(reversed(outside))}


def _retained(state):
    return {state['current'], *state['undo'], *state['redo'], *state['outside']}


def _prune(directory, before, after):
    retained = _retained(after)
    if directory in _scanned:
        stale = (directory / (ident + '.snapshot') for ident in _retained(before) - retained if ident is not None)
    else:
        _scanned.add(directory)
        stale = (path for path in directory.glob('*.snapshot') if path.stem not in retained)
    for path in stale:
        path.unlink(missing_ok=True)


def _replace_document(path, fd, temp, entry):
    # Rename changes ctime. Watch the written inode until its new fingerprint is sampled.
    with closing(select.kqueue()) as watch:
        event = select.kevent(fd, select.KQ_FILTER_VNODE, select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                              select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND)
        watch.control([event], 0)
        written = _fingerprint(os.fstat(fd))
        if not _unchanged(path, entry):
            raise MotionError('Document changed before it could be replaced')
        os.replace(temp, path)
        with suppress(OSError):
            installed = os.fstat(fd)
            if _fingerprint(installed)[:-1] == written[:-1] and not watch.control(None, 1, 0):
                return installed
    return None


def _commit(path, directory, before, plan, entry, new, confirm=None):
    """Replace the document. `plan` returns the new state, `confirm` may refuse the prepared change by raising."""
    added = []
    try:
        with _staged(path, new) as (fd, temp):
            after = plan()
            added.append(_snapshot(directory, entry.digest, entry.data))
            added.append(_snapshot(directory, after['current'], new, temp))
            mode = stat.S_IMODE(entry.st.st_mode)
            if mode != 0o600:
                os.fchmod(fd, mode)
                os.fsync(fd)
            if confirm is not None:
                confirm()
            _save(directory, {'pending': entry.digest, 'inode': entry.st.st_ino, 'before': before, 'after': after})
            try:
                installed = _replace_document(path, fd, temp, entry)
            except BaseException:
                with suppress(OSError):
                    _save(directory, before)
                raise
    except BaseException:
        retained = _retained(before)
        for snapshot in added:
            if snapshot is not None and snapshot.stem not in retained:
                with suppress(OSError):
                    snapshot.unlink()
        raise

    with suppress(OSError):
        _prune(directory, before, after)
    return installed, after


def _result(path, state, **extra):
    return {'path': str(path), 'undoDepth': len(state['undo']), 'redoDepth': len(state['redo']), **extra}


def edit(path, ops, dry_run=False, confirm=None) -> dict:
    path = _path(path)
    media = path.parent / 'Media'
    importing = _has_import(ops)
    with (_lock, _media_lock(media) if importing and not dry_run else nullcontext(),
          (nullcontext(_home(path)) if dry_run else _locked(path)) as directory,
          (_media_imports(media, dry_run) if importing else nullcontext()) as copy_media):
        entry = _cached(path)
        actual = entry.digest
        state = _state(directory, entry)
        outside = _outside(state, actual)
        doc = entry.document(path)
        results = doc.apply(ops, load=lambda source: _donor(source, path), copy_media=copy_media)
        change = doc.change
        try:
            revised = doc.to_bytes()
            if dry_run or revised == entry.data:
                if change is not None:
                    doc.toggle(change, entry.data)
                    change = None
                _remember(path, entry)
                if confirm is not None and not dry_run:
                    confirm()
            else:
                hashed = _hasher.submit(_digest, revised)  # while the same bytes are being written
                st, state = _commit(path, directory, state, lambda: _retain(
                    state, actual, hashed.result(), [*state['undo'], actual], []), entry, revised, confirm)
                digest = state['current']
                entry.undo.append((actual, digest, change))
                entry.redo.clear()
                _installed(path, entry, st, digest, revised)
        except (MotionError, OSError, RuntimeError):
            if change is not None:
                doc.toggle(change, entry.data)
            raise
        except BaseException:
            _cache.pop(path, None)
            raise
        if dry_run:
            return _result(path, state, results=results, dryRun=True)
        return _result(path, state, results=results, outsideChange=outside)


def _restore(path, direction, confirm):
    path = _path(path)
    with _lock, _locked(path) as directory:
        entry = _cached(path)
        actual = entry.digest
        before = _state(directory, entry)
        undo_list, redo_list = before['undo'], before['redo']
        if direction == 'undo':
            if not undo_list:
                raise MotionError('Nothing to undo')
            target, undo_list, redo_list = undo_list[-1], undo_list[:-1], [actual, *redo_list]
            previous, following, edge = entry.undo, entry.redo, (target, actual)
        else:
            if not redo_list:
                raise MotionError('Nothing to redo')
            target, undo_list, redo_list = redo_list[0], [*undo_list, actual], redo_list[1:]
            previous, following, edge = entry.redo, entry.undo, (actual, target)
        restored = _read_snapshot(directory, target)
        state = _retain(before, actual, target, undo_list, redo_list)
        outside = _outside(before, actual)
        if target == actual:
            if confirm is not None:
                confirm()
            _save(directory, state)
        else:
            st, _ = _commit(path, directory, before, lambda: state, entry, restored, confirm)
            try:
                if previous and previous[-1][:2] == edge:
                    record = previous.pop()
                    entry.doc.toggle(record[2], restored)
                    following.append(record)
                else:
                    entry.discard_document()
                _installed(path, entry, st, target, restored)
            except BaseException:
                _cache.pop(path, None)
                raise
        result = _result(path, state, outsideChange=outside)
        if outside:
            result['outsideSnapshot'] = str(directory / (actual + '.snapshot'))
        return result


def undo(path, confirm=None) -> dict:
    return _restore(path, 'undo', confirm)


def redo(path, confirm=None) -> dict:
    return _restore(path, 'redo', confirm)


def history(path) -> dict:
    path = _path(path)
    with _lock:
        entry = _cached(path)
        actual = entry.digest
        state = _state(_home(path), entry)
        return _result(path, state, outsideChange=_outside(state, actual))


def read(path, query):
    path = _path(path)
    with _lock:
        return query(_cached(path).document(path))


def prepare(path):
    """Do now what the next edit of the file would otherwise have to wait for."""
    read(path, Document.prepare)


def checkpoint(path):
    path = _path(path)
    with _lock:
        entry = _cached(path)
        return _Checkpoint(path, entry.data, entry.digest, _state(_home(path), entry))


def rollback(path, checkpoint):
    path = _path(path)
    if path != checkpoint.path:
        raise MotionError('Checkpoint belongs to another document')
    with _lock, _locked(path) as directory:
        try:
            entry = _cached(path)
        except FileNotFoundError as exc:
            raise MotionError('Document changed outside MotionKit') from exc
        actual = entry.digest
        before = _state(directory, entry)
        changed = actual != checkpoint.digest
        if _outside(before, actual) or (changed and before['current'] is None):
            raise MotionError('Document changed outside MotionKit')
        available = {ident for ident in _retained(checkpoint.state)
                     if ident is not None and (directory / (ident + '.snapshot')).is_file()}
        after = {key: [ident for ident in checkpoint.state[key] if ident in available]
                 for key in ('undo', 'redo', 'outside')}
        after['current'] = checkpoint.digest if changed else before['current']
        if changed:
            outside = [ident for ident in after['outside'] if ident != actual]
            outside.append(actual)
            slots = max(1, LIMIT - len(after['undo']) - len(after['redo']))
            after['outside'] = outside[-slots:]
            st, _ = _commit(path, directory, before, lambda: after, entry, checkpoint.data)
            entry.discard_document()
            _installed(path, entry, st, checkpoint.digest, checkpoint.data)
        elif after != before:
            _save(directory, after)
            with suppress(OSError):
                _prune(directory, before, after)
            entry.discard_document()


def create(source, destination, ops=()) -> dict:
    source = _path(source)
    destination = Path(destination).expanduser().absolute()
    destination = destination.parent.resolve() / destination.name
    with _lock:
        return _create(source, destination, ops)


def _create(source, destination, ops):
    if os.path.lexists(destination):
        raise MotionError(f'Destination exists: {destination}')
    entry = _cached(source)
    data, st = entry.data, entry.st
    src = entry.document(source)
    media = [path for path in media_urls(src._root) if not path.is_absolute() and path.parts[:1] == ('Media',)]
    transfer = bool(media) and source.parent != destination.parent
    importing = _has_import(ops)
    destination_media = destination.parent / 'Media'
    with (_media_lock(destination_media) if transfer or importing else nullcontext(),
          tempfile.TemporaryDirectory(dir=destination.parent, prefix='.motionkit-create-') as temp):
        stage = Path(temp) / destination.name
        stage_media = stage.parent / 'Media'
        if transfer:
            if os.path.lexists(destination_media):
                raise MotionError(f'Destination Media exists: {destination_media}')
            shutil.copytree(source.parent / 'Media', stage_media, symlinks=True)
        elif media or importing or destination_media.is_dir():
            stage_media.symlink_to(destination_media, target_is_directory=True)
        if any(not (stage.parent / link).is_file() for link in media):
            raise MotionError('The source Media folder is missing referenced files')

        target = stage_media if transfer else destination_media
        with (_media_imports(target) if importing else nullcontext()) as copy_media:
            doc = Document._read(data, stage)
            results = doc.apply(ops, load=_donor, copy_media=copy_media)
            _atomic(stage, doc.to_bytes(), stat.S_IMODE(st.st_mode))
            staged = stage.stat()
            reserved = installed = False
            try:
                if transfer:
                    destination_media.mkdir()
                    reserved = True
                _install_new(stage, destination)
                installed = True
                # The path may carry the history of an earlier, deleted document.
                _cache.pop(destination, None)
                with _locked(destination) as directory:
                    (directory / 'state.json').unlink(missing_ok=True)
                    for snapshot in directory.glob('*.snapshot'):
                        snapshot.unlink()
                    _scanned.add(directory)
                if transfer:
                    os.replace(stage_media, destination_media)
            except BaseException:
                if installed:
                    with suppress(OSError):
                        if os.path.samestat(staged, destination.lstat()):
                            destination.unlink()
                if reserved:
                    with suppress(OSError):
                        destination_media.rmdir()
                raise
    return {'path': str(destination), 'results': results, 'undoDepth': 0, 'redoDepth': 0}
