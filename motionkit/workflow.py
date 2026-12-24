"""Edits a document file and shows the result in Motion when it is open there."""

from pathlib import Path

from . import app, history


def _live(path):
    """The open document's state, or None when Motion does not have it open."""
    state = app.status()
    if not state.get("running") or not state.get("trusted"):
        return None
    return app._document(path, state)


def _apply(path, change, inverse, save_first):
    document = _live(path)
    if document and document["edited"]:
        if not save_first:
            raise app.AppError("unsaved_changes",
                               "Motion has unsaved changes to this document; pass save_first to save them before editing")
        app.save(path)
    result = change()
    if not document:
        return result
    try:
        result["live"] = app.reload(path)
    except app.AppError as error:
        if error.code != "reload_failed":
            raise
        # Motion kept its old version, so put the file back to match.
        inverse()
        app.dialog("default")
        app.reload(path)
        raise app.AppError("rejected_by_motion", f"The change was rolled back. {error}") from error
    return result


def edit(path, ops, dry_run=False, save_first=False):
    if dry_run:
        return history.edit(path, ops, dry_run=True)
    return _apply(path, lambda: history.edit(path, ops), lambda: history.undo(path), save_first)


def undo(path, save_first=False):
    return _apply(path, lambda: history.undo(path), lambda: history.redo(path), save_first)


def redo(path, save_first=False):
    return _apply(path, lambda: history.redo(path), lambda: history.undo(path), save_first)


def create(source, destination, ops=(), show=False):
    result = history.create(source, destination, ops)
    if show:
        result["live"] = app.open_document(Path(destination))
    return result
