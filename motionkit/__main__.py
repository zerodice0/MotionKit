"""Command line: python -m motionkit <command> ..."""

import argparse
import json
from pathlib import Path
import subprocess
import sys

from . import app, donors, history, workflow
from .document import Document, MotionError


def _json(text):
    return json.loads(sys.stdin.read() if text == "-" else Path(text[1:]).read_text() if text.startswith("@") else text)


def _times(text):
    try:
        return [float(part) for part in text.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError("expected comma-separated seconds, such as 0,0.5,2") from None


def _parser():
    parser = argparse.ArgumentParser(prog="motionkit")
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, help_text, *arguments):
        command = commands.add_parser(name, help=help_text)
        for flags, options in arguments:
            command.add_argument(*flags, **options)

    path = (["path"], {})
    save_first = (["--save-first"], {"action": "store_true", "help": "save unsaved changes in Motion before editing"})
    add("serve", "run the MCP server on stdio")
    add("index", "index the installed templates now instead of during the first search")
    add("status", "show running state, documents and dialogs")
    add("inspect", "show settings and layers of a file", path)
    add("params", "show parameters of a node", path, (["node"], {}), (["param"], {"nargs": "?"}),
        (["--depth"], {"type": int, "default": 2}))
    add("edit", "apply JSON ops (text, @file or -)", path, (["ops"], {}), save_first,
        (["--dry-run"], {"action": "store_true"}))
    add("undo", "undo the last edit", path, save_first)
    add("redo", "redo the last undone edit", path, save_first)
    add("history", "list saved snapshots", path)
    add("create", "copy a template to a new file", (["source"], {}), (["destination"], {}),
        (["--open"], {"action": "store_true"}))
    add("open", "open a file in Motion", path)
    add("save", "save an open document", path, (["--upgrade"], {"action": "store_true"}))
    add("reload", "re-read an open document from disk", path)
    add("close", "close an open document", path)
    add("render", "render a frame or, with --destination, a movie", path, (["output"], {}), (["--frame"], {}),
        (["--destination"], {}), (["--overwrite"], {"action": "store_true"}))
    add("preview", "render once and show several moments in one PNG", path, (["output"], {}),
        (["--times"], {"type": _times, "help": "seconds, such as 0,0.5,2"}), (["--width"], {"type": int}),
        (["--destination"], {}))
    return parser


def run(args):
    match args.command:
        case "index": return donors.prepare()
        case "status": return app.status()
        case "inspect":
            document = Document.load(args.path)
            return {"info": document.info(), "tree": document.tree()}
        case "params":
            document = Document.load(args.path)
            return document.params(args.node, args.param, args.depth)
        case "edit": return workflow.edit(args.path, _json(args.ops), args.dry_run, args.save_first, wait=True)
        case "undo": return workflow.undo(args.path, args.save_first, wait=True)
        case "redo": return workflow.redo(args.path, args.save_first, wait=True)
        case "history": return history.history(args.path)
        case "create": return workflow.create(args.source, args.destination, show=args.open)
        case "open": return app.open_document(args.path)
        case "save": return app.save(args.path, args.upgrade)
        case "reload": return app.reload(args.path)
        case "close": return app.close(args.path)
        case "preview": return workflow.preview(args.path, args.output, args.times, args.width, args.destination)
        case "render": return app.export(args.output, args.path, args.destination, args.frame, overwrite=args.overwrite)


def main():
    args = _parser().parse_args()
    if args.command == "serve":
        from .server import server
        # A separate process, because indexing takes seconds and would slow down edits in this one.
        subprocess.Popen([sys.executable, "-m", "motionkit", "index"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        server.run()
        return 0
    try:
        print(json.dumps(run(args), ensure_ascii=False, indent=2))
        return 0
    except (app.AppError, MotionError, OSError, json.JSONDecodeError) as error:
        print(f"error: {getattr(error, 'code', type(error).__name__)}: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
