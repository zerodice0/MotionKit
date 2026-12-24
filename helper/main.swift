// motion-ax: one JSON command per run. Usage: motion-ax <command> [json]
import AppKit
import ApplicationServices

let arguments = CommandLine.arguments
let options: [String: Any] = {
    guard arguments.count > 2, let data = arguments[2].data(using: .utf8) else { return [:] }
    return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
}()
func option(_ name: String) -> String? { options[name] as? String }

func reply(_ value: Any) -> Never {
    let data = try! JSONSerialization.data(withJSONObject: value, options: [.sortedKeys, .withoutEscapingSlashes])
    FileHandle.standardOutput.write(data + Data([10]))
    exit(0)
}

let commands: [String: () throws -> Any] = [
    "status": status, "launch": launch, "open": openDocument, "menu": listMenu, "menuPress": pressMenu,
    "dialogPress": pressDialog, "dialogSet": setDialogField, "layers": listLayers, "select": selectLayer,
    "playhead": playhead, "window": windowInfo, "inspector": inspector,
]

do {
    guard arguments.count > 1, let command = commands[arguments[1]] else {
        throw Failure(code: "usage", message: "Commands: " + commands.keys.sorted().joined(separator: ", "))
    }
    reply(["ok": true, "result": try command()])
} catch let failure as Failure {
    reply(["ok": false, "error": failure.code, "message": failure.message])
} catch {
    reply(["ok": false, "error": "failed", "message": error.localizedDescription])
}
