"""Edits a document file and shows the result in Motion when it is open there."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Condition, Lock, Thread

from . import app, history


class _State:
    def __init__(self):
        self.lock = Lock()
        self.accepted = None
        self.saved = self.confirmed = 0
        self.waiters = []
        self.users = 0
        self.running = False
        self.error = None


# Each path lock serializes changes and rollback. The condition guards the registry and completion state.
_changed = Condition()
_states = {}
# Separate pools: an edit holds the history lock while it waits for a check, and loading needs that lock.
_checks = ThreadPoolExecutor(8)
_loader = ThreadPoolExecutor(1)


def _path(path):
    return Path(path).expanduser().resolve()


def _prune(path, state):
    if not (state.users or state.running or state.error):
        del _states[path]


@contextmanager
def _locked(path):
    with _changed:
        state = _states.get(path)
        if state is None:
            state = _states[path] = _State()
        state.users += 1
    try:
        with state.lock:
            yield state
    finally:
        with _changed:
            state.users -= 1
            _prune(path, state)


def _take_error(path, state):
    error = state.error
    if error is not None:
        state.error = None
        _prune(path, state)
    return error


def prepare(path):
    """Load the file in the background, so that the first edit does not have to."""
    _loader.submit(history.prepare, path)


def raise_live_error(path):
    """Report a previous reload failure without waiting for the current reload."""
    path = _path(path)
    with _changed:
        _raise_error(path, _states.get(path))


def _raise_error(path, state):
    if state is not None and (error := _take_error(path, state)) is not None:
        raise app.AppError(error.code, str(error))


def flush(path=None):
    """Wait for pending reloads and report one saved error, if any."""
    path = None if path is None else _path(path)
    with _changed:
        if path is None:
            _changed.wait_for(lambda: not any(state.running for state in _states.values()))
            path = next((key for key, state in _states.items() if state.error is not None), None)
        else:
            _changed.wait_for(lambda: path not in _states or not _states[path].running)
        _raise_error(path, _states.get(path))


def _reload_error(error):
    code = error.code if isinstance(error, app.AppError) else "reload_failed"
    return app.AppError(code, f"The edits are saved in the file but Motion does not show them: {error}")


def _failure(path, state, error):
    if not isinstance(error, app.AppError):
        return _reload_error(error)
    if error.code == "not_open":
        return None
    if error.code not in {"reload_failed", "unsaved_changes"}:
        return _reload_error(error)

    count = state.saved - state.confirmed
    edits = f"{count} edit{'s' if count != 1 else ''}"
    try:
        history.rollback(path, state.accepted)
    except Exception as rollback:
        code = rollback.code if isinstance(rollback, app.AppError) else "reload_failed"
        return app.AppError(code, f"Could not roll back {edits}; the file may still contain edits "
                                  f"Motion does not show: {rollback}")

    message = f"Rolled back {edits}. {error}"
    if error.code == "unsaved_changes":
        return app.AppError(error.code, message)
    try:
        app.dialog("default")
        app.reload(path)
    except Exception as recovery:
        code = recovery.code if isinstance(recovery, app.AppError) else "reload_failed"
        return app.AppError(code, f"{message} Motion did not reload the restored file: {recovery}")
    return app.AppError("rejected_by_motion", message)


def _complete(path, state, covered, outcome):
    state.confirmed = covered
    with _changed:
        done = 0
        for sequence, ticket in state.waiters:
            if sequence > covered:
                break
            ticket.append(outcome)
            done += 1
        del state.waiters[:done]
        if state.saved == covered:
            state.accepted = None
            state.running = False
            if isinstance(outcome, app.AppError):
                state.error = outcome
            _prune(path, state)
        _changed.notify_all()


def _reload(path, state):
    while True:
        try:
            with state.lock:
                candidate = history.checkpoint(path)
                covered = state.saved
            result = app.reload(path)
        except Exception as error:
            with state.lock:
                _complete(path, state, state.saved, _failure(path, state, error))
            return
        # Motion changed the file's attributes while reading it; check that now, not during the next edit.
        with suppress(OSError, history.MotionError):
            history.prepare(path)
        with state.lock:
            state.accepted = candidate
            _complete(path, state, covered, result)
            if covered == state.saved:
                return


def _is_open(path, document, save_first):
    if document["edited"]:
        if not save_first:
            raise app.AppError("unsaved_changes", "Motion has unsaved changes to this document; "
                               "pass save_first to save them before editing")
        app.save(path)
    return document["open"]


def _apply(path, change, save_first, wait):
    ticket = [] if wait else None
    while True:
        with _locked(path) as state:
            with _changed:
                _raise_error(path, state)
                pending = state.running
            if not (save_first and pending):
                if pending:
                    result = change(path)
                else:
                    document = _checks.submit(app.document_state, path)
                    if save_first and not _is_open(path, document.result(), True):
                        return change(path)
                    accepted = history.checkpoint(path)
                    # Prepare the new file while Motion answers; the answer is required before replacing the file.
                    is_open = True

                    def confirm():
                        nonlocal is_open
                        is_open = _is_open(path, document.result(), False)

                    result = change(path, None if save_first else confirm)
                    if not is_open:
                        return result
                state.saved += 1
                if ticket is not None:
                    state.waiters.append((state.saved, ticket))
                if not pending:
                    state.accepted = accepted
                    with _changed:
                        state.running = True
                    try:
                        Thread(target=_reload, args=(path, state), daemon=False).start()
                    except RuntimeError as error:
                        _complete(path, state, state.saved, None)
                        raise _reload_error(error) from error
                break
        flush(path)

    if not wait:
        result["live"] = {"pending": True}
        return result
    with _changed:
        _changed.wait_for(lambda: ticket)
        outcome, = ticket
        if isinstance(outcome, app.AppError):
            if state.error is outcome:
                _take_error(path, state)
            raise app.AppError(outcome.code, str(outcome))
    if outcome is not None:
        result["live"] = outcome
    return result


def edit(path, ops, dry_run=False, save_first=False, wait=False):
    path = _path(path)
    if dry_run:
        with _locked(path) as state:
            with _changed:
                _raise_error(path, state)
            return history.edit(path, ops, dry_run=True)
    return _apply(path, lambda p, confirm=None: history.edit(p, ops, confirm=confirm), save_first, wait)


def undo(path, save_first=False, wait=False):
    return _apply(_path(path), history.undo, save_first, wait)


def redo(path, save_first=False, wait=False):
    return _apply(_path(path), history.redo, save_first, wait)


def create(source, destination, ops=(), show=False):
    result = history.create(source, destination, ops)
    if show:
        result["live"] = app.open_document(Path(destination))
    return result
