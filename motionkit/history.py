"""Persist Motion edits with atomic replacement and bounded undo/redo."""

import fcntl
import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path
from xml.etree import ElementTree as ET

from .document import Document, MotionError
from .graph import media_urls


LIMIT = 50


def _path(path):
    return Path(path).expanduser().resolve()


def _fingerprint(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read_file(path):
    with path.open('rb') as handle:
        before = os.fstat(handle.fileno())
        data = handle.read()
        if _fingerprint(before) != _fingerprint(os.fstat(handle.fileno())):
            raise MotionError('Document changed while being read')
    return data, before


def _atomic(path, data, mode=0o600, expected=None):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix='.motionkit-')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        if expected is not None and _fingerprint(path.stat()) != _fingerprint(expected):
            raise MotionError('Document changed before it could be replaced')
        os.replace(temp, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temp)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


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


def _state(directory, actual):
    state_path = directory / 'state.json'
    try:
        state = json.loads(state_path.read_bytes())
    except FileNotFoundError:
        return {'current': None, 'undo': [], 'redo': [], 'outside': []}
    except (ValueError, UnicodeError) as exc:
        raise MotionError('Invalid MotionKit history state') from exc
    if 'pending' in state:
        state = state['before' if actual == state['pending'] else 'after']
    return state


def _save(directory, state):
    _atomic(directory / 'state.json', json.dumps(state, separators=(',', ':')).encode('utf-8'))


def _snapshot(directory, ident, data):
    path = directory / (ident + '.snapshot')
    if not path.exists():
        _atomic(path, data)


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


def _commit(path, directory, state, new_state, expected, old, new, st):
    _snapshot(directory, expected, old)
    _snapshot(directory, new_state['current'], new)
    _save(directory, {'pending': expected, 'before': state, 'after': new_state})
    try:
        _atomic(path, new, stat.S_IMODE(st.st_mode), expected=st)
    except (MotionError, OSError):
        with suppress(OSError):
            _save(directory, state)
        raise
    # If finalizing fails, the pending record still selects the correct state.
    try:
        _save(directory, new_state)
        retained = {new_state['current'], *new_state['undo'], *new_state['redo'], *new_state['outside']}
        for p in directory.glob('*.snapshot'):
            if p.stem not in retained:
                p.unlink()
    except OSError:
        pass


def _result(path, state, **extra):
    return {'path': str(path), 'undoDepth': len(state['undo']), 'redoDepth': len(state['redo']), **extra}


def _validated(doc):
    data = doc.to_bytes()
    try:
        ET.fromstring(data)
    except ET.ParseError as exc:
        raise MotionError(f'Edited Motion XML is invalid: {exc}') from exc
    return data


def edit(path, ops, dry_run=False) -> dict:
    path = _path(path)
    if dry_run:
        data, _ = _read_file(path)
        state = _state(_home(path), _digest(data))
        doc = Document._read(data, path)
        results = doc.apply(ops)
        _validated(doc)
        return _result(path, state, results=results, dryRun=True)
    with _locked(path) as directory:
        data, st = _read_file(path)
        actual = _digest(data)
        state = _state(directory, actual)
        doc = Document._read(data, path)
        results = doc.apply(ops)
        revised = _validated(doc)
        outside = _outside(state, actual)
        if revised != data:
            after = _retain(state, actual, _digest(revised), [*state['undo'], actual], [])
            _commit(path, directory, state, after, actual, data, revised, st)
            state = after
        return _result(path, state, results=results, outsideChange=outside)


def _restore(path, direction):
    path = _path(path)
    with _locked(path) as directory:
        data, st = _read_file(path)
        actual = _digest(data)
        before = _state(directory, actual)
        undo_list, redo_list = before['undo'], before['redo']
        if direction == 'undo':
            if not undo_list:
                raise MotionError('Nothing to undo')
            target, undo_list, redo_list = undo_list[-1], undo_list[:-1], [actual, *redo_list]
        else:
            if not redo_list:
                raise MotionError('Nothing to redo')
            target, undo_list, redo_list = redo_list[0], [*undo_list, actual], redo_list[1:]
        restored = _read_snapshot(directory, target)
        state = _retain(before, actual, target, undo_list, redo_list)
        outside = _outside(before, actual)
        if target == actual:
            _save(directory, state)
        else:
            _commit(path, directory, before, state, actual, data, restored, st)
        result = _result(path, state, outsideChange=outside)
        if outside:
            result['outsideSnapshot'] = str(directory / (actual + '.snapshot'))
        return result


def undo(path) -> dict:
    return _restore(path, 'undo')


def redo(path) -> dict:
    return _restore(path, 'redo')


def history(path) -> dict:
    path = _path(path)
    data, _ = _read_file(path)
    actual = _digest(data)
    state = _state(_home(path), actual)
    return _result(path, state, outsideChange=_outside(state, actual))


def create(source, destination, ops=()) -> dict:
    source = _path(source)
    destination = Path(destination).expanduser().absolute()
    destination = destination.parent.resolve() / destination.name
    if os.path.lexists(destination):
        raise MotionError(f'Destination exists: {destination}')
    data, st = _read_file(source)
    src = Document._read(data, source)
    media = [path for path in media_urls(src._root) if not path.is_absolute() and path.parts[:1] == ('Media',)]
    shared_media = source.parent == destination.parent
    destination_media = destination.parent / 'Media'
    if media and not shared_media and os.path.lexists(destination_media):
        raise MotionError(f'Destination Media exists: {destination_media}')
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.motionkit-create-') as temp:
        stage = Path(temp) / destination.name
        stage_media = stage.parent / 'Media'
        if media:
            if shared_media:
                stage_media.symlink_to(source.parent / 'Media', target_is_directory=True)
            else:
                shutil.copytree(source.parent / 'Media', stage_media, symlinks=True)
            if any(not (stage.parent / link).is_file() for link in media):
                raise MotionError('The source Media folder is missing referenced files')
        doc = Document._read(data, stage)
        results = doc.apply(ops)
        _atomic(stage, _validated(doc), stat.S_IMODE(st.st_mode))
        if media and not shared_media:
            destination_media.mkdir()
        try:
            os.link(stage, destination)
        except OSError:
            if media and not shared_media:
                with suppress(OSError):
                    destination_media.rmdir()
            raise
        if media and not shared_media:
            try:
                os.replace(stage_media, destination_media)
            except OSError:
                if os.path.samestat(stage.stat(), destination.stat()):
                    destination.unlink()
                with suppress(OSError):
                    destination_media.rmdir()
                raise
        # The path may carry the history of an earlier, deleted document.
        with _locked(destination) as directory:
            (directory / 'state.json').unlink(missing_ok=True)
            for snapshot in directory.glob('*.snapshot'):
                snapshot.unlink()
    return {'path': str(destination), 'results': results, 'undoDepth': 0, 'redoDepth': 0}
