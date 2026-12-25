"""Controls the installed, unmodified Motion through its public interfaces.

Documents are opened with an Apple event; menus, dialogs, selection and the
playhead use the accessibility API (helper/, built on first use).
"""

import atexit
from functools import lru_cache
import json
import os
from pathlib import Path
import plistlib
import selectors
import shutil
import subprocess
from threading import Lock, Thread
import time
from unicodedata import normalize
import uuid

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "build" / "motion-ax"
MOTION = Path("/Applications/Motion.app")
SHARE_FOLDER_KEY = "FFShareLastCurrentDirectory"

FLEXO_STRINGS = "Frameworks/Flexo.framework/Versions/A/Resources/*.lproj/FFLocalizable.strings"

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


def _helper_identity():
    try:
        stat = HELPER.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size


class _Helper:
    def __init__(self):
        self._lock = Lock()
        self._process = None
        self._identity = None
        self._stderr_tail = bytearray()
        self._closing = False

    def _drain_stderr(self, stream):
        while chunk := stream.read(8192):
            self._stderr_tail.extend(chunk)
            del self._stderr_tail[:-4000]

    def _start(self):
        _build_helper()
        self._identity = _helper_identity()
        self._stderr_tail.clear()
        process = subprocess.Popen([str(HELPER), "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, bufsize=0)
        self._process = process
        self._stderr_reader = Thread(target=self._drain_stderr, args=(process.stderr,), daemon=True)
        self._stderr_reader.start()
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)

    def _stop(self):
        if (process := self._process) is None:
            return
        process.kill()
        process.wait()
        self._stderr_reader.join()
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()
        self._process = None

    def close(self):
        # Wake an in-flight request before waiting for its lock at interpreter exit.
        self._closing = True
        if (process := self._process) is not None:
            process.kill()
        with self._lock:
            self._stop()

    @staticmethod
    def _exchange(process, request, timeout):
        remaining_request = memoryview(request)
        reply = bytearray()
        end = time.monotonic() + timeout
        # Bound both directions by the deadline, including a request larger than the pipe.
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdin, selectors.EVENT_WRITE)
            selector.register(process.stdout, selectors.EVENT_READ)
            while (remaining := end - time.monotonic()) > 0:
                for key, event in selector.select(remaining):
                    try:
                        if event & selectors.EVENT_WRITE:
                            sent = os.write(key.fd, remaining_request)
                            remaining_request = remaining_request[sent:]
                            if not remaining_request:
                                selector.unregister(key.fileobj)
                            continue
                        chunk = os.read(key.fd, 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        raise EOFError("motion-ax closed its reply pipe")
                    if chunk.endswith(b"\n") and not reply:
                        return json.loads(chunk)
                    reply.extend(chunk)
                    if chunk.endswith(b"\n"):
                        return json.loads(reply)
        raise TimeoutError

    def call(self, command, options, timeout):
        request = (json.dumps({"command": command, "options": options}, separators=(",", ":")) + "\n").encode()
        with self._lock:
            process = self._process
            if not self._closing and (process is None or process.poll() is not None
                                      or self._identity != _helper_identity()):
                self._stop()
                self._start()
                process = self._process
            if self._closing:
                raise AppError("helper_crashed", "motion-ax is shutting down")
            try:
                return self._exchange(process, request, timeout)
            except TimeoutError:
                self._stop()
                raise AppError("helper_timeout", f"motion-ax {command} timed out after {timeout} s") from None
            except (OSError, EOFError, ValueError) as error:
                self._stop()
                tail = self._stderr_tail.decode(errors="replace")[-1000:]
                raise AppError("helper_crashed", tail or f"{error} (exit {process.returncode})") from error
            except BaseException:
                self._stop()
                raise


_helper = _Helper()
atexit.register(_helper.close)


def call(command, timeout=90, **options):
    options = {k: v for k, v in options.items() if v is not None}
    answer = _helper.call(command, options, timeout)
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


def document_state(path):
    return call("document", path=_absolute(path))


def _document(path, state=None):
    path = normalize("NFC", _absolute(path))
    for document in (state or status()).get("documents", []):
        if document.get("path") and normalize("NFC", _absolute(document["path"])) == path:
            return document
    return None


def _dialog_text(state):
    return "; ".join(" ".join(filter(None, [d["title"], *d["texts"], f"[{', '.join(d['buttons'])}]"]))
                     for d in state.get("dialogs", []))


def _wait(check, seconds, code, message, interval=0.025):
    end = time.monotonic() + seconds
    while True:
        value = check()
        if value:
            return value
        remaining = end - time.monotonic()
        if remaining <= 0:
            state = status()
            raise AppError(code, message + (f" (dialog: {_dialog_text(state)})" if state.get("dialogs") else ""))
        time.sleep(min(interval, remaining))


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
    if document_state(path)["open"]:
        return {"path": path, "opened": False}
    call("open", timeout=timeout + 10, path=path)
    _wait(lambda: document_state(path)["open"], timeout, "open_failed", f"Motion did not open {path}")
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
    document = document_state(path)
    if not document["open"]:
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
    return call("reload", path=_absolute(path), titles=_command_titles("revert"))


def close(path):
    path = _absolute(path)
    document = document_state(path)
    if not document["open"]:
        return {"path": path, "closed": False}
    if document["edited"]:
        raise AppError("unsaved_changes", "The document has unsaved changes in Motion; save or undo them first")
    command("close", path)
    _wait(lambda: not document_state(path)["open"], 15, "close_failed", f"Motion did not close {path}")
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
    if not window["canCapture"]:
        raise AppError("screen_recording_denied", "Allow Screen Recording for the app that runs MotionKit in System "
                       "Settings, then restart that app. motion_preview needs no permission")
    done = subprocess.run(["/usr/sbin/screencapture", "-x", "-o", f"-l{window['number']}", str(output)],
                          capture_output=True, text=True)
    if done.returncode or not output.exists():
        raise AppError("capture_failed", done.stderr.strip() or "The window could not be captured")
    return {"path": str(output.resolve()), "width": window["width"], "height": window["height"]}


def _share_folder():
    done = subprocess.run(["/usr/bin/defaults", "read", "com.apple.motionapp", SHARE_FOLDER_KEY],
                          capture_output=True, text=True)
    return Path(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None


def destinations(path=None):
    """Share destinations by name, in the current language of Motion."""
    return [item["path"][-1].rstrip("…. ") for item in menu("shareTo", path)]


def movie_destination(path=None):
    """The share destination that Motion ships for exporting a movie file."""
    names = destinations(path)
    known = {"Export Movie", *_translations(FLEXO_STRINGS, "FFShareExportMediaDestinationPreferencesName")}
    for name in names:
        if name in known:
            return name
    # The default destination carries a localized suffix such as " (default)".
    for name in names:
        if any(name.startswith(base) and name[len(base):].lstrip().startswith(("(", "（")) for base in known):
            return name
    raise AppError("no_movie_destination", f"Name the destination that exports a movie: {', '.join(names)}")


def _size(path):
    if path.is_dir():
        files = [f for f in path.rglob("*") if f.is_file()]
        return len(files), sum(f.stat().st_size for f in files)
    return 1, path.stat().st_size


def _is_writing(path):
    """Whether a process has the file open for writing; a player that opened the result only reads it."""
    listed = subprocess.run(["/usr/sbin/lsof", "-Fa", "+D" if path.is_dir() else "--", str(path)],
                            capture_output=True, text=True).stdout.splitlines()
    return "aw" in listed or "au" in listed


def _share_status():
    state = status()
    if not state["running"]:
        raise AppError("motion_quit", "Motion quit while exporting")
    return state


def _quit_during(error):
    """Whether Motion is gone; Accessibility may report the crash as a missing window or button."""
    return error.code == "motion_quit" or not status()["running"]


def export(output, path=None, destination=None, frame=None, timeout=900, overwrite=False, save_only=False):
    """Render like `_export`; if Motion crashes, reopen its documents and render once more.

    `_export` avoids the known crash of the export window; this covers an export started by hand meanwhile.
    """
    before = status()
    try:
        return _export(output, path, destination, frame, timeout, overwrite, save_only)
    except AppError as error:
        if not before["running"] or not _quit_during(error):
            raise
        documents = before.get("documents", [])
        lost = [d["title"] for d in documents if d["edited"]]
        if lost:
            raise AppError("motion_quit", f"Motion quit while exporting; unsaved changes in: {', '.join(lost)}") from error
        if path is None:
            active = documents[0] if len(documents) == 1 else next((d for d in documents if d["main"]), {})
            path = active.get("path")
        if path is None or not Path(target := _absolute(path)).is_file():
            raise AppError("motion_quit", "Motion quit while exporting; the target file could not be located") from error
    try:
        for document in documents:
            if (other := document.get("path")) and _absolute(other) != target and Path(other).is_file():
                open_document(other)
        open_document(target)
        return {**_export(output, target, destination, frame, timeout, overwrite, save_only), "motionRestarted": True}
    except AppError as error:
        if _quit_during(error):
            raise AppError("motion_quit", "Motion quit twice while exporting this document") from error
        raise


def _export(output, path, destination, frame, timeout, overwrite, save_only):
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
        *_translations(FLEXO_STRINGS, "FFShareImageDestinationName")]
    # When an export window opens at the moment the tool that encoded the previous export quits, macOS gives
    # Motion 7.0 no answer about its own bundle identifier, and Motion crashes in +[StompJob ExistenceStatus:].
    _wait(lambda: not call("transcoding")["transcoding"], timeout, "export_busy",
          "Motion is still encoding another export")
    before = status()
    if before.get("dialogs"):
        raise AppError("dialog_open", f"Close Motion's dialog first: {_dialog_text(before)}")
    call("menuPress", titles=titles, document=path and _absolute(path))
    name = f"motionkit-{uuid.uuid4().hex[:12]}"
    try:
        _wait(lambda: _share_status().get("dialogs"), 20, "export_failed", "Motion did not show the export window")
        if save_only:
            call("shareAction", titles=["Save only", *_translations(FLEXO_STRINGS, "FFShareDoNothing")])
        call("dialogPress", button="default")
        _wait(lambda: any(d["kind"] == "sheet" for d in _share_status().get("dialogs", [])), 20,
              "export_failed", "Motion did not show the save panel")
        call("dialogSet", value=name)
        call("dialogPress", button="default")
        _wait(lambda: not _share_status().get("dialogs"), 20, "export_failed", "The save panel did not close")
    except AppError as error:
        if error.code not in {"motion_quit", "not_running"}:
            for _ in range(3):  # save panel, then the export window
                try:
                    if not status().get("dialogs"):
                        break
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
        if stable:
            return current[0]
        _share_status()

    rendered = _wait(finished, timeout, "export_timeout", f"Rendering did not finish; look for {name} in {folder}", 0.15)
    target = output if output.suffix.lower() == rendered.suffix.lower() else output.with_name(output.name + rendered.suffix)
    if target.exists() and not overwrite:
        raise AppError("exists", f"{target} exists; the new render is at {rendered}")
    if target.is_file():
        target.unlink()
    shutil.move(rendered, target)
    return {"path": str(target), "bytes": _size(target)[1]}
