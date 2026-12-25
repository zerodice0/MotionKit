"""MCP server: `python -m motionkit serve`."""

import functools
import json

from mcp.server.fastmcp import FastMCP, Image

from . import app, history, workflow
from .document import MotionError
from .donors import find_donors

server = FastMCP("motionkit", instructions=(
    "Edits Apple Motion documents (.motn .moti .moef .motr) and controls the installed Motion app. "
    "Read the file with motion_inspect and motion_params; edits return when the file is saved. "
    "live.pending means Motion is re-reading it in the background. If Motion rejects the edits, they are rolled "
    "back and the next call for that document reports the error. Finish a series of edits with wait=true or "
    "a tool that talks to Motion, such as motion_screenshot or motion_render, to wait for the reload."))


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
    workflow.flush()
    return app.status()


@tool
def motion_open(path: str):
    """Open a document in Motion, starting Motion if needed."""
    workflow.flush(path)
    workflow.prepare(path)
    return app.open_document(path)


@tool
def motion_save(path: str, upgrade: bool = False):
    """Save an open document. upgrade=True accepts Motion's one-way conversion of files from older versions."""
    workflow.flush(path)
    return app.save(path, upgrade)


@tool
def motion_close(path: str):
    """Close an open document. Refuses when it has unsaved changes."""
    workflow.flush(path)
    return app.close(path)


@tool
def motion_inspect(path: str, depth: int | None = None):
    """Project settings, published parameters and layer tree (ids, names, types, timing) read from the file."""
    workflow.raise_live_error(path)
    result = history.read(path, lambda document: {"info": document.info(), "tree": document.tree(depth)})
    workflow.prepare(path)
    return result


@tool
def motion_params(path: str, node: str, param: str | None = None, depth: int = 2):
    """Read parameters of a node (id, unique name or A/B path) from the file. With param, its value or keyframes."""
    def query(document):
        if param:
            try:
                return document.get(node, param)
            except MotionError:
                pass
        return document.params(node, param or None, depth)

    workflow.raise_live_error(path)
    result = history.read(path, query)
    workflow.prepare(path)
    return result


@tool
def motion_edit(path: str, ops: list[dict], dry_run: bool = False, save_first: bool = False, wait: bool = False):
    """Save edits as one undo step. live.pending means Motion reloads in the background; wait=True waits for it.

    node: id, unique name or A/B path. param: alias (position, position.x, scale, rotation in degrees,
    opacity 0..1, anchor, crop.left, blendMode) or a path of names or ids such as Properties/Transform/Position/X.
    ops:
      {"op":"set","node":..,"param":..,"value":..}
      {"op":"keyframes","node":..,"param":..,"keys":[{"time":0.5 | "frame":15,"value":..,"interp":..}],"replace":true}
        interp shapes the way to the next key: easeOut (fast, then settles), easeIn, easeInOut, snap (strong easeOut),
        overshoot (passes the value and returns), [x1,y1,x2,y2] as in CSS cubic-bezier, linear, constant, or
        bezier (default; slow at both ends). Entrances look best with easeOut, snap or overshoot over 0.3-0.7 s.
      {"op":"clearKeyframes","node":..,"param":..,"value":..}
      {"op":"text","node":..,"text":..}
      {"op":"style","node":..,"font":..,"size":..,"color":[r,g,b,a]}
      {"op":"timing","node":..,"in":..,"out":..,"offset":..}  seconds, or inFrame/outFrame/offsetFrame
      {"op":"rename","node":..,"name":..}  {"op":"enable","node":..,"enabled":false}
      {"op":"duplicate","node":..,"name":..}  {"op":"delete","node":..}  {"op":"move","node":..,"parent":..,"index":..}
      {"op":"copyFrom","source":file,"node":..,"parent":..}  copies a layer, filter, behavior or shape from another document
      {"op":"import","file":photo or video,"parent":layer,"name":..}  copies the file to Media/ beside the document and
        adds it centered at full size; the result has width and height, so set scale to fit.
        The sound of a video becomes a track; the result's audio is its node, with Object/Level (1 = 100%), Pan and Mute.
        The track follows timing, duplicate and delete of the layer. "audio":false leaves the sound out.
        index: 0 is the front (default); copyFrom without index goes behind the other layers.
      {"op":"project","width":..,"height":..,"durationFrames":..,"background":[r,g,b,a],
        "motionBlur":true | false | {"samples":16,"shutterAngle":180}}  blurs moving layers in renders and in Final Cut Pro
      {"op":"publish","node":..,"param":..,"name":..}  {"op":"unpublish","node":..,"param":..}
    save_first saves unsaved changes made in Motion before editing; without it such a document is refused.
    """
    return workflow.edit(path, ops, dry_run, save_first, wait)


@tool
def motion_undo(path: str, save_first: bool = False, wait: bool = False):
    """Undo the last MotionKit edit. An open document reloads in the background unless wait=True."""
    return workflow.undo(path, save_first, wait)


@tool
def motion_redo(path: str, save_first: bool = False, wait: bool = False):
    """Redo the last undone MotionKit edit. An open document reloads in the background unless wait=True."""
    return workflow.redo(path, save_first, wait)


@tool
def motion_create(source: str, destination: str, ops: list[dict] | None = None, open_in_motion: bool = False):
    """Copy a document or template to a new file, optionally edit and open it. Never overwrites."""
    if open_in_motion:
        workflow.flush(destination)
    return workflow.create(source, destination, ops or [], open_in_motion)


@tool
def motion_find_donors(kind: str, name: str | None = None, limit: int = 50):
    """Find nodes in the installed templates, for use with copyFrom.

    kind: filter, behavior, shape, text, generator, emitter, replicator, camera, light, mask, layer and so on.
    """
    return find_donors(kind, name, limit=limit)


@tool
def motion_reload(path: str):
    """Make Motion re-read an open document after another program changed the file."""
    workflow.flush(path)
    return app.reload(path)


@tool
def motion_playhead(path: str | None = None, value: str | None = None):
    """Read the playhead, or move it to a frame number or timecode (in the format Motion displays)."""
    workflow.flush(path)
    return app.playhead(path, value)


@tool
def motion_layers(path: str | None = None):
    """Rows visible in Motion's layer list, with selection and visibility."""
    workflow.flush(path)
    return app.layers(path)


@tool
def motion_select(path: str | None = None, name: str | None = None, index: int | None = None):
    """Select one row of the layer list in Motion by name or index, and read its on-screen controls."""
    workflow.flush(path)
    return {"selected": app.select(path, name, index), **app.inspector(path)}


@tool
def motion_menu(contains: str | None = None, path: list[str] | None = None, document: str | None = None):
    """List menu commands (filtered by text or action name), or run the one at `path`, e.g. ["File","Save"]."""
    workflow.flush(document)
    return app.press_menu(path, document) if path else app.menu(contains, document)


@tool
def motion_dialog(button: str | None = None, value: str | None = None, field: int = 0):
    """Answer the open dialog: fill text field number `field` and/or press "default", "cancel" or a button label."""
    workflow.flush()
    return app.dialog(button, value, field)


@tool
def motion_render(output: str, path: str | None = None, frame: str | None = None, destination: str | None = None,
                  overwrite: bool = False):
    """Render to `output`: the current (or given) frame as an image, or a movie with a named share destination.

    To look at several moments use motion_preview, which takes as long as a single frame.
    If Motion crashes meanwhile, the documents are reopened and the render is repeated once.
    """
    workflow.flush(path)
    return app.export(output, path, destination, frame, overwrite=overwrite)


@tool
def motion_preview(path: str, output: str, times: list[float] | None = None, width: int | None = None,
                   destination: str | None = None):
    """See the result: render once, save the moments at `times` (seconds) as one PNG and return it.

    Use this after edits to check layout and motion. Without times: nine moments across the project.
    Several moments cost the same as one. A checkerboard marks transparent areas. width: pixels per moment
    (default fits 1920 in total); for detail, pass one time. Opens the document in Motion if needed.
    destination: a share destination that exports a movie, only if the standard one was removed.
    """
    return Image(path=workflow.preview(path, output, times, width, destination)["path"])


@tool
def motion_destinations(path: str | None = None):
    """Names of the share destinations that motion_render accepts."""
    workflow.flush(path)
    return app.destinations(path)


@tool
def motion_screenshot(output: str, path: str | None = None):
    """Capture the document window as it is on screen. Needs Screen Recording permission; motion_preview does not."""
    workflow.flush(path)
    return Image(path=app.screenshot(output, path)["path"])
