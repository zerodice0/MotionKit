// Usage: motion-ax <command> [json], or motion-ax serve for newline-delimited JSON.
import AppKit
import ApplicationServices

var options: [String: Any] = [:]
func option(_ name: String) -> String? { options[name] as? String }

func reply(_ value: [String: Any]) {
    var data = try! JSONSerialization.data(withJSONObject: value, options: [.sortedKeys, .withoutEscapingSlashes])
    data.append(10)
    FileHandle.standardOutput.write(data)
}

let commands: [String: () throws -> Any] = [
    "status": status, "launch": launch, "open": openDocument, "menu": listMenu, "menuPress": pressMenu,
    "dialogPress": pressDialog, "dialogSet": setDialogField, "layers": listLayers, "select": selectLayer,
    "playhead": playhead, "window": windowInfo, "inspector": inspector,
    "document": documentState, "reload": reloadDocument, "sheet": sheet, "shareAction": setShareAction,
    "probe": probeMedia, "transcoding": transcoding,
]

func dispatch(_ name: String, _ arguments: [String: Any]) {
    // NSRunningApplication updates its state between turns of the main run loop.
    while CFRunLoopRunInMode(.defaultMode, 0, true) == .handledSource {}
    options = arguments
    defer { options = [:] }
    do {
        guard let command = commands[name] else {
            throw Failure(code: "usage", message: "Commands: " + commands.keys.sorted().joined(separator: ", "))
        }
        reply(["ok": true, "result": try command()])
    } catch let failure as Failure {
        reply(["ok": false, "error": failure.code, "message": failure.message])
    } catch {
        reply(["ok": false, "error": "failed", "message": error.localizedDescription])
    }
}

func jsonObject(_ text: String) -> [String: Any]? {
    (try? JSONSerialization.jsonObject(with: Data(text.utf8))) as? [String: Any]
}

let arguments = CommandLine.arguments.dropFirst()
if arguments.first == "serve" {
    while let line = readLine() {
        autoreleasepool {
            guard let request = jsonObject(line), let command = request["command"] as? String,
                  let arguments = request["options"] as? [String: Any] else {
                reply(["ok": false, "error": "usage", "message": "Expected a JSON request with command and options"])
                return
            }
            dispatch(command, arguments)
        }
    }
} else {
    autoreleasepool {
        dispatch(arguments.first ?? "", arguments.dropFirst().first.flatMap(jsonObject) ?? [:])
    }
}
