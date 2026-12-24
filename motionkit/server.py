"""MCP server: `python -m motionkit serve`."""

import functools
import json

from mcp.server.fastmcp import FastMCP, Image

from . import app, workflow
from .document import Document, MotionError
from .donors import find_donors

server = FastMCP("motionkit", instructions=(
    "Edits Apple Motion documents (.motn .moti .moef .motr) and controls the installed Motion app. "
    "Read with motion_inspect and motion_params, change with motion_edit; an open document reloads by itself. "
    "Check the result with motion_render (real render) or motion_screenshot (window as shown)."))


def tool(function):
    """Register a tool that returns errors as data, so the caller sees the code."""
    @functools.wraps(function)
    def guarded(*args, **kwargs):
        try:
            result = function(*args, **kwargs)
        except app.AppError as error:
            result = {"error": error.code, "message": str(error)}
        except (MotionError, OSError) as error:
            result = {"error": type(error).__name__, "message": str(error)}
        return result if isinstance(result, Image) else json.dumps(result, ensure_ascii=False)
    server.add_tool(guarded)
    return function


@tool
def motion_status():
    """Running state, open documents (path, unsaved changes) and open dialogs with their text and buttons."""
    return app.status()


@tool
def motion_open(path: str):
    """Open a document in Motion, starting Motion if needed."""
    return app.open_document(path)


@tool
def motion_save(path: str, upgrade: bool = False):
    """Save an open document. upgrade=True accepts Motion's one-way conversion of files from older versions."""
    return app.save(path, upgrade)


@tool
def motion_close(path: str):
    """Close an open document. Refuses when it has unsaved changes."""
    return app.close(path)


@tool
def motion_inspect(path: str, depth: int | None = None):
    """Project settings, published parameters and the layer tree (ids, names, types, timing) read from the file."""
    document = Document.load(path)
    return {"info": document.info(), "tree": document.tree(depth)}


@tool
def motion_params(path: str, node: str, param: str | None = None, depth: int = 2):
    """Parameters of a node (id, unique name or A/B path). With param, its value or keyframes."""
    document = Document.load(path)
    if param:
        try:
            return document.get(node, param)
        except MotionError:
            return document.params(node, param, depth)
    return document.params(node, None, depth)


@tool
def motion_edit(path: str, ops: list[dict], dry_run: bool = False, save_first: bool = False):
    """Apply edits to the file as one undo step and reload it in Motion if it is open there.

    node: id, unique name or A/B path. param: alias (position, position.x, scale, rotation in degrees,
    opacity 0..1, anchor, crop.left, blendMode) or a path of names or ids such as Properties/Transform/Position/X.
    ops:
      {"op":"set","node":..,"param":..,"value":..}
      {"op":"keyframes","node":..,"param":..,"keys":[{"time":0.5 | "frame":15,"value":..,"interp":"bezier|linear|constant"}],"replace":true}
      {"op":"clearKeyframes","node":..,"param":..,"value":..}
      {"op":"text","node":..,"text":..}
      {"op":"style","node":..,"font":..,"size":..,"color":[r,g,b,a]}
      {"op":"timing","node":..,"in":..,"out":..,"offset":..}  seconds, or inFrame/outFrame/offsetFrame
      {"op":"rename","node":..,"name":..}  {"op":"enable","node":..,"enabled":false}
      {"op":"duplicate","node":..,"name":..}  {"op":"delete","node":..}  {"op":"move","node":..,"parent":..,"index":..}
      {"op":"copyFrom","source":file,"node":..,"parent":..}  copies a layer, filter, behavior or shape from another document
      {"op":"project","width":..,"height":..,"durationFrames":..,"background":[r,g,b,a]}
      {"op":"publish","node":..,"param":..,"name":..}  {"op":"unpublish","node":..,"param":..}
    save_first saves unsaved changes made in Motion before editing; without it such a document is refused.
    """
    return workflow.edit(path, ops, dry_run, save_first)


@tool
def motion_undo(path: str, save_first: bool = False):
    """Undo the last MotionKit edit of this file and reload it."""
    return workflow.undo(path, save_first)


@tool
def motion_redo(path: str, save_first: bool = False):
    """Redo the last undone MotionKit edit of this file and reload it."""
    return workflow.redo(path, save_first)


@tool
def motion_create(source: str, destination: str, ops: list[dict] | None = None, open_in_motion: bool = False):
    """Copy a document or template to a new file, optionally edit and open it. Never overwrites."""
    return workflow.create(source, destination, ops or [], open_in_motion)


@tool
def motion_find_donors(kind: str, name: str | None = None, limit: int = 50):
    """Find filters, behaviors, shapes and other nodes in the installed templates, for use with copyFrom."""
    return find_donors(kind, name, limit=limit)


@tool
def motion_reload(path: str):
    """Make Motion re-read an open document after another program changed the file."""
    return app.reload(path)


@tool
def motion_playhead(path: str | None = None, value: str | None = None):
    """Read the playhead, or move it to a frame number or timecode (in the format Motion displays)."""
    return app.playhead(path, value)


@tool
def motion_layers(path: str | None = None):
    """Rows visible in Motion's layer list, with selection and visibility."""
    return app.layers(path)


@tool
def motion_select(path: str | None = None, name: str | None = None, index: int | None = None):
    """Select one row of the layer list in Motion by name or index, and read its on-screen controls."""
    return {"selected": app.select(path, name, index), **app.inspector(path)}


@tool
def motion_menu(contains: str | None = None, path: list[str] | None = None, document: str | None = None):
    """List menu commands (filtered by text or action name), or run the one at `path`, e.g. ["File","Save"]."""
    return app.press_menu(path, document) if path else app.menu(contains, document)


@tool
def motion_dialog(button: str | None = None, value: str | None = None, field: int = 0):
    """Answer the open dialog: fill text field number `field` and/or press "default", "cancel" or a button label."""
    return app.dialog(button, value, field)


@tool
def motion_render(output: str, path: str | None = None, frame: str | None = None, destination: str | None = None,
                  overwrite: bool = False):
    """Render to `output`: the current (or given) frame as an image, or a movie with a named share destination."""
    return app.export(output, path, destination, frame, overwrite=overwrite)


@tool
def motion_destinations(path: str | None = None):
    """Names of the share destinations that motion_render accepts."""
    return app.destinations(path)


@tool
def motion_screenshot(output: str, path: str | None = None):
    """Capture the document window as an image file and return it."""
    return Image(path=app.screenshot(output, path)["path"])
