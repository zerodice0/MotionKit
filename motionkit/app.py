"""Controls the installed, unmodified Motion through its public interfaces.

Documents are opened with an Apple event; menus, dialogs, selection and the
playhead use the accessibility API (helper/, built on first use).
"""

from functools import lru_cache
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
import time
import uuid

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "build" / "motion-ax"
MOTION = Path("/Applications/Motion.app")
SHARE_FOLDER_KEY = "FFShareLastCurrentDirectory"

# Item ids in Motion's MainMenu.strings, with the English title from the base nib.
COMMANDS = {
    "save": ("75", "Save"),
    "close": ("73", "Close"),
    "revert": ("112", "Revert to Saved"),
}


class AppError(RuntimeError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _build_helper():
    sources = sorted((ROOT / "helper").glob("*.swift"))
    if HELPER.exists() and HELPER.stat().st_mtime >= max(s.stat().st_mtime for s in sources):
        return
    HELPER.parent.mkdir(exist_ok=True)
    # Build aside so a failed or parallel build never leaves a broken helper.
    partial = HELPER.with_name(f"motion-ax.{uuid.uuid4().hex}")
    done = subprocess.run(["swiftc", "-O", "-o", str(partial), *map(str, sources)], capture_output=True, text=True)
    if done.returncode:
        partial.unlink(missing_ok=True)
        raise AppError("helper_build_failed", done.stderr[-2000:])
    partial.replace(HELPER)


def call(command, timeout=90, **options):
    _build_helper()
    options = {k: v for k, v in options.items() if v is not None}
    done = subprocess.run([str(HELPER), command, json.dumps(options)], capture_output=True, text=True, timeout=timeout)
    if not done.stdout.strip():
        raise AppError("helper_crashed", done.stderr[-1000:] or f"motion-ax exited with {done.returncode}")
    answer = json.loads(done.stdout)
    if not answer["ok"]:
        raise AppError(answer["error"], answer["message"])
    return answer["result"]


@lru_cache(maxsize=None)
def _translations(table, key):
    """The value of `key` in every language Motion ships."""
    found = set()
    for path in MOTION.glob(f"Contents/{table}"):
        with path.open("rb") as stream:
            value = plistlib.load(stream).get(key)
        if value:
            found.add(value)
    return tuple(sorted(found))


def _command_titles(name):
    key, english = COMMANDS[name]
    return [english, *_translations("Resources/*.lproj/MainMenu.strings", f"{key}.title")]


def _absolute(path):
    return str(Path(path).expanduser().resolve())


def status():
    return call("status")


def _document(path, state=None):
    path = _absolute(path)
    for document in (state or status()).get("documents", []):
        if document.get("path") and _absolute(document["path"]) == path:
            return document
    return None


def _dialog_text(state):
    return "; ".join(" ".join(filter(None, [d["title"], *d["texts"], f"[{', '.join(d['buttons'])}]"]))
                     for d in state.get("dialogs", []))


def _wait(check, seconds, code, message):
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() >= end:
            state = status()
            raise AppError(code, message + (f" (dialog: {_dialog_text(state)})" if state.get("dialogs") else ""))
        time.sleep(0.15)


def _clear_startup(notices, timeout=90):
    """Close the project browser, and with `notices` also windows that only inform (no cancel button)."""
    browser = {"Project Browser", *_translations(
        "Frameworks/Ozone.framework/Versions/A/Resources/*.lproj/OZTemplateBrowserOutline.strings", "26.title")}

    def settled():
        state = status()
        if not state.get("dialogs"):
            # Without notices to expect, no dialog means ready; after a start a window must appear first.
            return state if state.get("documents") or not notices or seen else None
        first = state["dialogs"][0]
        if first["title"] in browser and first.get("cancel"):
            seen.append(first["title"])
            call("dialogPress", button="cancel")
            return None
        if notices and first["kind"] == "window" and first.get("default") and not first.get("cancel"):
            call("dialogPress", button="default")
            return None
        raise AppError("dialog_open", f"Close Motion's dialog first: {_dialog_text(state)}")

    seen = []
    return _wait(settled, timeout, "launch_timeout", "Motion did not become ready")


def launch():
    """Start Motion if needed and leave it ready for a document."""
    started = call("launch")
    _clear_startup(started["launched"])
    return started


def open_document(path, timeout=60):
    path = _absolute(path)
    if not Path(path).is_file():
        raise AppError("not_found", f"No such file: {path}")
    launch()
    state = status()
    if _document(path, state):
        return {"path": path, "opened": False}
    call("open", timeout=timeout + 10, path=path)
    _wait(lambda: _document(path), timeout, "open_failed", f"Motion did not open {path}")
    return {"path": path, "opened": True}


def menu(contains=None, document=None):
    return call("menu", contains=contains, document=document and _absolute(document))


def press_menu(path, document=None):
    result = call("menuPress", path=list(path), document=document and _absolute(document))
    return {**result, "dialogs": status().get("dialogs", [])}


def command(name, document=None):
    return call("menuPress", titles=_command_titles(name), document=document and _absolute(document))


def dialog(button=None, value=None, field=0):
    """Fill a field and/or press a button ("default", "cancel" or its label) of the open dialog."""
    result = {}
    if value is not None:
        result.update(call("dialogSet", value=value, index=field))
    if button is not None:
        result.update(call("dialogPress", button=button))
    return {**result, "dialogs": status().get("dialogs", [])}


def save(path, upgrade=False, timeout=60):
    """Save the open document. `upgrade` accepts Motion's one-way format conversion."""
    path = _absolute(path)
    document = _document(path)
    if not document:
        raise AppError("not_open", f"Not open in Motion: {path}")
    if not document["edited"]:
        return {"path": path, "saved": False}
    command("save", path)
    asked = False

    def settled():
        nonlocal asked
        state = status()
        if state.get("dialogs"):
            sheet = state["dialogs"][0]
            # The conversion warning offers a duplicate (default), cancel, and saving the original.
            original = [b for b in sheet["buttons"] if b not in (sheet.get("default"), sheet.get("cancel"))]
            if upgrade and not asked and len(original) == 1:
                asked = True
                call("dialogPress", button=original[0])
                return False
            if sheet.get("cancel"):
                call("dialogPress", button="cancel")
            raise AppError("save_refused", f"Motion asked, and the save was cancelled: {_dialog_text(state)}. "
                                           "Pass upgrade to accept a format conversion")
        current = _document(path, state)
        return current is not None and not current["edited"]

    _wait(settled, timeout, "save_failed", f"Motion did not save {path}")
    return {"path": path, "saved": True}


def reload(path):
    """Make Motion re-read the file from disk, keeping the playhead where it was."""
    path = _absolute(path)
    document = _document(path)
    if not document:
        raise AppError("not_open", f"Not open in Motion: {path}")
    if document["edited"]:
        raise AppError("unsaved_changes", "The document has unsaved changes in Motion; save or undo them first")
    position = call("playhead", document=path)["value"]
    command("revert", path)
    state = status()
    if state.get("dialogs"):
        raise AppError("reload_failed", f"Motion reports: {_dialog_text(state)}")
    if not _document(path, state):
        raise AppError("reload_failed", "The document closed instead of reloading")
    call("playhead", document=path, value=position)
    return {"path": path, "reloaded": True, "playhead": position}


def close(path):
    path = _absolute(path)
    document = _document(path)
    if not document:
        return {"path": path, "closed": False}
    if document["edited"]:
        raise AppError("unsaved_changes", "The document has unsaved changes in Motion; save or undo them first")
    command("close", path)
    _wait(lambda: not _document(path), 15, "close_failed", f"Motion did not close {path}")
    return {"path": path, "closed": True}


def playhead(path=None, value=None):
    return call("playhead", document=path and _absolute(path), value=None if value is None else str(value))


def layers(path=None):
    return call("layers", document=path and _absolute(path))


def select(path=None, name=None, index=None):
    return call("select", document=path and _absolute(path), name=name, index=index)


def inspector(path=None):
    return call("inspector", document=path and _absolute(path))


def screenshot(output, path=None):
    """Capture the document window as it is on screen (no rendering)."""
    output = Path(output).expanduser()
    window = call("window", document=path and _absolute(path))
    done = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", f"-l{window['number']}", str(output)],
                          capture_output=True, text=True)
    if done.returncode or not output.exists():
        raise AppError("capture_failed", done.stderr.strip() or "Allow Screen Recording for the host app")
    return {"path": str(output.resolve()), "width": window["width"], "height": window["height"]}


def _share_folder():
    done = subprocess.run(["/usr/bin/defaults", "read", "com.apple.motionapp", SHARE_FOLDER_KEY],
                          capture_output=True, text=True)
    return Path(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None


def destinations(path=None):
    """Share destinations by name, in the current language of Motion."""
    return [item["path"][-1].rstrip("…. ") for item in menu("shareTo", path)]


def _size(path):
    if path.is_dir():
        files = [f for f in path.rglob("*") if f.is_file()]
        return len(files), sum(f.stat().st_size for f in files)
    return 1, path.stat().st_size


def _is_writing(path):
    return subprocess.run(["/usr/sbin/lsof", "-t", "+D" if path.is_dir() else "--", str(path)],
                          capture_output=True).returncode == 0


def export(output, path=None, destination=None, frame=None, timeout=900, overwrite=False):
    """Render with a share destination (default: Save Current Frame) and move the result to `output`.

    The save panel accepts only a name, so Motion writes a uniquely named file
    in its last share folder and this function moves it. The extension follows
    the destination's format.
    """
    output = Path(output).expanduser().absolute()
    if not output.parent.is_dir():
        raise AppError("not_found", f"No such folder: {output.parent}")
    if output.suffix and output.exists() and not overwrite:
        raise AppError("exists", f"{output} exists; pass overwrite to replace it")
    if frame is not None:
        playhead(path, frame)
    titles = [destination] if destination else [
        "Save Current Frame",
        *_translations("Frameworks/Flexo.framework/Versions/A/Resources/*.lproj/FFLocalizable.strings",
                       "FFShareImageDestinationName")]
    before = status()
    if before.get("dialogs"):
        raise AppError("dialog_open", f"Close Motion's dialog first: {_dialog_text(before)}")
    call("menuPress", titles=titles, document=path and _absolute(path))
    name = f"motionkit-{uuid.uuid4().hex[:12]}"
    try:
        _wait(lambda: status().get("dialogs"), 20, "export_failed", "Motion did not show the export window")
        call("dialogPress", button="default")
        _wait(lambda: any(d["kind"] == "sheet" for d in status().get("dialogs", [])), 20,
              "export_failed", "Motion did not show the save panel")
        call("dialogSet", value=name)
        call("dialogPress", button="default")
        _wait(lambda: not status().get("dialogs"), 20, "export_failed", "The save panel did not close")
    except AppError:
        for _ in range(3):  # save panel, then the export window
            if not status().get("dialogs"):
                break
            try:
                call("dialogPress", button="cancel")
            except AppError:
                break
            time.sleep(0.5)
        raise
    folder = _share_folder()
    if folder is None:
        raise AppError("export_failed", f"The save folder is unknown; look for {name}")
    previous = None

    def finished():
        nonlocal previous
        found = [p for p in folder.glob(f"{name}*")]
        current = (found[0], _size(found[0])) if len(found) == 1 else None
        stable = current is not None and current == previous and current[1][1] > 0 and not _is_writing(found[0])
        previous = current
        return current[0] if stable else None

    rendered = _wait(finished, timeout, "export_timeout", f"Rendering did not finish; look for {name} in {folder}")
    target = output if output.suffix.lower() == rendered.suffix.lower() else output.with_name(output.name + rendered.suffix)
    if target.exists() and not overwrite:
        raise AppError("exists", f"{target} exists; the new render is at {rendered}")
    if target.is_file():
        target.unlink()
    shutil.move(rendered, target)
    return {"path": str(target), "bytes": _size(target)[1]}
