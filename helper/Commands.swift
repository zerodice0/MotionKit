import AppKit
import ApplicationServices

// MARK: - State

/// A dialog's default or cancel button. Save panels only expose theirs by identifier.
func standardButton(_ dialog: AXUIElement, _ name: String) -> AXUIElement? {
    if let button = linked(dialog, name == "default" ? "AXDefaultButton" : "AXCancelButton") { return button }
    let identifier = name == "default" ? "OKButton" : "CancelButton"
    return descendant(dialog, depth: 6) { string($0, "AXIdentifier") == identifier }
}

/// Modal windows and sheets, with what they say and which buttons they have.
func dialogs(_ motion: Motion) -> [(element: AXUIElement, info: [String: Any])] {
    var found: [(AXUIElement, [String: Any])] = []
    func describe(_ element: AXUIElement, _ kind: String, _ owner: String) {
        let texts = descendants(element, depth: 6) { string($0, "AXRole") == "AXStaticText" }
            .map { string($0, "AXValue") }.filter { !$0.isEmpty }
        let buttons = descendants(element, depth: 8) { string($0, "AXRole") == "AXButton" }
            .map(label).filter { !$0.isEmpty }
        var info: [String: Any] = ["kind": kind, "title": label(element), "texts": Array(texts.prefix(12)),
                                   "buttons": buttons, "window": owner]
        for name in ["default", "cancel"] {
            if let button = standardButton(element, name) { info[name] = label(button) }
        }
        found.append((element, info))
    }
    for window in motion.windows {
        // A sheet blocks its window, so only the sheet can be answered.
        if let sheet = children(window).first(where: { string($0, "AXRole") == "AXSheet" }) {
            describe(sheet, "sheet", string(window, "AXTitle"))
            continue
        }
        // Export options and alerts have a default button; HUDs do not.
        if flag(window, "AXModal") || linked(window, "AXDefaultButton") != nil {
            describe(window, "window", string(window, "AXTitle"))
        }
    }
    return found
}

func status() throws -> Any {
    guard let app = Motion.running() else { return ["running": false, "trusted": AXIsProcessTrusted()] }
    var result: [String: Any] = ["running": true, "pid": Int(app.processIdentifier), "trusted": AXIsProcessTrusted(),
                                 "bundlePath": app.bundleURL?.path ?? ""]
    guard AXIsProcessTrusted() else { return result }
    let motion = try Motion()
    result["frontmost"] = flag(motion.element, "AXFrontmost")
    result["documents"] = motion.windows.filter { string($0, "AXSubrole") == "AXStandardWindow" }.map { window -> [String: Any] in
        var item: [String: Any] = ["title": string(window, "AXTitle"), "main": flag(window, "AXMain"),
                                   "edited": linked(window, "AXCloseButton").map { flag($0, "AXEdited") } ?? false]
        if let path = Motion.path(of: window) { item["path"] = path }
        return item
    }
    result["dialogs"] = dialogs(motion).map(\.info)
    return result
}

func launch() throws -> Any {
    if let app = Motion.running() { return ["pid": Int(app.processIdentifier), "launched": false] }
    let url = URL(fileURLWithPath: option("app") ?? "/Applications/Motion.app")
    var outcome: Result<NSRunningApplication, Error>?
    NSWorkspace.shared.openApplication(at: url, configuration: .init()) { app, error in
        outcome = app.map { .success($0) } ?? .failure(error ?? Failure(code: "launch_failed", message: "Motion did not start"))
    }
    let end = Date().addingTimeInterval(60)
    while outcome == nil && Date() < end { RunLoop.current.run(until: Date().addingTimeInterval(0.05)) }
    switch outcome {
    case .success(let app)?: return ["pid": Int(app.processIdentifier), "launched": true]
    case .failure(let error)?: throw Failure(code: "launch_failed", message: error.localizedDescription)
    case nil: throw Failure(code: "launch_failed", message: "Motion did not start within 60 s")
    }
}

func openDocument() throws -> Any {
    guard let path = option("path") else { throw Failure(code: "usage", message: "path is required") }
    guard let app = Motion.running() else { throw Failure(code: "not_running", message: "Motion is not running") }
    let event = NSAppleEventDescriptor(eventClass: AEEventClass(kCoreEventClass), eventID: AEEventID(kAEOpenDocuments),
                                       targetDescriptor: .init(processIdentifier: app.processIdentifier),
                                       returnID: AEReturnID(kAutoGenerateReturnID), transactionID: AETransactionID(kAnyTransactionID))
    let list = NSAppleEventDescriptor.list()
    list.insert(NSAppleEventDescriptor(fileURL: URL(fileURLWithPath: path)), at: 1)
    event.setParam(list, forKeyword: keyDirectObject)
    do {
        let answer = try event.sendEvent(options: [.waitForReply, .neverInteract], timeout: options["timeout"] as? Double ?? 30)
        if let code = answer.paramDescriptor(forKeyword: keyErrorNumber)?.int32Value, code != 0 {
            let text = answer.paramDescriptor(forKeyword: keyErrorString)?.stringValue ?? ""
            throw Failure(code: "open_failed", message: "Motion refused the document (\(code)) \(text)")
        }
    } catch let error as NSError where error.domain == NSOSStatusErrorDomain {
        throw Failure(code: "open_failed", message: "Motion did not answer (\(error.code)); a dialog may be open")
    }
    return ["path": path]
}

// MARK: - Menus

struct MenuItem { let element: AXUIElement; let path: [String] }

func menuItems(_ motion: Motion) throws -> [MenuItem] {
    guard let bar = linked(motion.element, "AXMenuBar") else { throw Failure(code: "ax_error", message: "No menu bar") }
    var items: [MenuItem] = []
    func walk(_ element: AXUIElement, _ path: [String]) {
        for child in children(element) {
            let role = string(child, "AXRole")
            if role == "AXMenu" { walk(child, path); continue }
            let title = string(child, "AXTitle")
            guard !title.isEmpty else { continue }
            if role == "AXMenuItem" { items.append(.init(element: child, path: path + [title])) }
            walk(child, path + [title])
        }
    }
    for item in children(bar).dropFirst() { walk(item, [string(item, "AXTitle")]) } // skip the Apple menu
    return items
}

func trimmed(_ title: String) -> String { title.trimmingCharacters(in: CharacterSet(charactersIn: ".… ")) }

func listMenu() throws -> Any {
    let motion = try Motion()
    if options["activate"] as? Bool ?? false { try motion.activate(motion.document(option("document"))) }
    let wanted = option("contains")?.lowercased()
    return try menuItems(motion).filter { item in 
        wanted.map { (item.path + [string(item.element, "AXIdentifier")]).joined(separator: "/").lowercased().contains($0) } ?? true
    }
        .map { ["path": $0.path, "enabled": flag($0.element, "AXEnabled"), "action": string($0.element, "AXIdentifier")] }
}

/// Presses a menu item given its full path, or any of `titles` (the same command in several languages).
func pressMenu() throws -> Any {
    let motion = try Motion()
    if let first = dialogs(motion).first {
        throw Failure(code: "dialog_open", message: "A dialog is open: \(first.info["title"] ?? "") \(first.info["texts"] ?? "")")
    }
    if options["activate"] as? Bool ?? true { try motion.activate(motion.document(option("document"))) }
    let path = (options["path"] as? [String])?.map(trimmed)
    let titles = Set((options["titles"] as? [String] ?? []).map(trimmed))
    let action = option("action")
    let hits = try menuItems(motion).filter { item in
        if let path { return item.path.map(trimmed) == path }
        return titles.contains(trimmed(item.path.last!)) && (action == nil || string(item.element, "AXIdentifier") == action)
    }
    guard let item = hits.first else { throw Failure(code: "menu_not_found", message: "No such menu item") }
    guard hits.count == 1 else {
        throw Failure(code: "menu_ambiguous", message: hits.map { $0.path.joined(separator: " > ") }.joined(separator: "; "))
    }
    // Menu validation follows activation by a moment.
    guard wait(2, { flag(item.element, "AXEnabled") ? true : nil }) != nil else {
        throw Failure(code: "menu_disabled", message: item.path.joined(separator: " > ") + " is disabled now")
    }
    try press(item.element)
    _ = string(motion.element, "AXTitle") // answered only once the main thread is free again
    return ["path": item.path]
}

// MARK: - Dialogs

func dialog(_ motion: Motion) throws -> AXUIElement {
    guard let first = dialogs(motion).first else {
        throw Failure(code: "no_dialog", message: "No dialog is open")
    }
    return first.element
}

/// button: "default", "cancel" or a visible label.
func pressDialog() throws -> Any {
    let motion = try Motion(), target = try dialog(motion), name = option("button") ?? "default"
    let button: AXUIElement?
    switch name {
    case "default", "cancel": button = standardButton(target, name)
    default: button = descendant(target, depth: 8) { string($0, "AXRole") == "AXButton" && trimmed(label($0)) == trimmed(name) }
    }
    guard let button else { throw Failure(code: "no_button", message: "The dialog has no \(name) button") }
    let title = label(button)
    guard flag(button, "AXEnabled") else { throw Failure(code: "button_disabled", message: "\(title) is disabled") }
    try press(button)
    return ["pressed": title]
}

func setDialogField() throws -> Any {
    let target = try dialog(try Motion())
    let fields = descendants(target, depth: 6) { string($0, "AXRole") == "AXTextField" }
    let index = options["index"] as? Int ?? 0
    guard fields.indices.contains(index), let value = option("value") else {
        throw Failure(code: "no_field", message: "The dialog has \(fields.count) text fields")
    }
    try set(fields[index], "AXValue", value as NSString)
    return ["value": string(fields[index], "AXValue")]
}

// MARK: - Document window

func layerOutline(_ window: AXUIElement) throws -> AXUIElement {
    guard let outline = descendant(window, depth: 12, where: { element in
        string(element, "AXRole") == "AXOutline"
            && children(element).contains { string($0, "AXRole") == "AXColumn" && string($0, "AXIdentifier") == "Preview" }
    }) else { throw Failure(code: "no_layer_list", message: "The layer list is not visible in this window") }
    return outline
}

func layerRows(_ window: AXUIElement) throws -> [(row: AXUIElement, info: [String: Any])] {
    let rows = attribute(try layerOutline(window), "AXRows") as? [AXUIElement] ?? []
    return rows.enumerated().map { index, row in
        let box = descendant(row, depth: 3) { string($0, "AXRole") == "AXCheckBox" }
        let name = box.map(label) ?? ""
        return (row, ["index": index, "name": name, // 2 is the mixed state: on, with a disabled child.
                      "enabled": (box.flatMap { attribute($0, "AXValue") } as? NSNumber)?.intValue != 0,
                      "selected": flag(row, "AXSelected"), "level": (attribute(row, "AXDisclosureLevel") as? NSNumber)?.intValue ?? 0])
    }
}

func listLayers() throws -> Any {
    let motion = try Motion()
    return try layerRows(motion.document(option("document"))).map(\.info)
}

func selectLayer() throws -> Any {
    let motion = try Motion(), window = try motion.document(option("document")), rows = try layerRows(window)
    let hits = rows.filter { row in
        if let index = options["index"] as? Int { return row.info["index"] as? Int == index }
        return row.info["name"] as? String == option("name")
    }
    guard hits.count == 1 else {
        throw Failure(code: hits.isEmpty ? "layer_not_found" : "layer_ambiguous", message: "\(hits.count) visible rows match; use index")
    }
    try set(layerOutline(window), "AXSelectedRows", [hits[0].row] as CFArray)
    var info = hits[0].info
    info["selected"] = flag(hits[0].row, "AXSelected")
    return info
}

/// The timing display is the only text field outside lists that holds a frame number or timecode.
func playhead() throws -> Any {
    let motion = try Motion(), window = try motion.document(option("document"))
    let shape = try NSRegularExpression(pattern: "^-?[0-9]+([:;][0-9]+)*$")
    func isTime(_ text: String) -> Bool { shape.firstMatch(in: text, range: NSRange(text.startIndex..., in: text)) != nil }
    func find(_ element: AXUIElement, _ depth: Int) -> AXUIElement? {
        let role = string(element, "AXRole")
        if role == "AXTextField" && isTime(string(element, "AXValue")) { return element }
        if depth == 0 || role == "AXOutline" || role == "AXScrollArea" || role == "AXBrowser" { return nil }
        for child in children(element) { if let hit = find(child, depth - 1) { return hit } }
        return nil
    }
    guard let field = find(window, 8) else { throw Failure(code: "no_playhead", message: "The timing display was not found") }
    if let value = option("value") {
        guard isTime(value) else { throw Failure(code: "usage", message: "Pass a frame number or a timecode") }
        try set(field, "AXValue", value as NSString)
        AXUIElementPerformAction(field, "AXConfirm" as CFString)
        _ = string(motion.element, "AXTitle")
    }
    return ["value": string(field, "AXValue")]
}

/// Window number for screencapture, and where the canvas is inside the window.
func windowInfo() throws -> Any {
    let motion = try Motion(), window = try motion.document(option("document")), title = string(window, "AXTitle")
    let all = CGWindowListCopyWindowInfo([.optionAll], kCGNullWindowID) as? [[String: Any]] ?? []
    let mine = all.filter { ($0[kCGWindowOwnerPID as String] as? Int).map { pid_t($0) } == motion.app.processIdentifier }
    var origin = CGPoint.zero, size = CGSize.zero
    if let value = attribute(window, "AXPosition") { AXValueGetValue(value as! AXValue, .cgPoint, &origin) }
    if let value = attribute(window, "AXSize") { AXValueGetValue(value as! AXValue, .cgSize, &size) }
    let match = mine.first { info in
        guard let bounds = info[kCGWindowBounds as String] as? [String: Double] else { return false }
        return abs(bounds["X"]! - origin.x) < 1 && abs(bounds["Y"]! - origin.y) < 1
            && abs(bounds["Width"]! - size.width) < 1 && abs(bounds["Height"]! - size.height) < 1
    }
    guard let number = match?[kCGWindowNumber as String] as? Int else {
        throw Failure(code: "no_window", message: "Window \(title) is not on screen")
    }
    return ["number": number, "title": title, "width": size.width, "height": size.height]
}

/// Labels and values shown in the inspector or HUD of the selection.
func inspector() throws -> Any {
    let motion = try Motion(), window = try motion.document(option("document"))
    let huds = motion.windows.filter { string($0, "AXSubrole") == "AXDialog" && linked($0, "AXDefaultButton") == nil }
    let roles: Set = ["AXStaticText", "AXTextField", "AXCheckBox", "AXPopUpButton", "AXSlider", "AXColorWell"]
    func rows(_ root: AXUIElement) -> [[String: String]] {
        descendants(root, depth: 14) { roles.contains(string($0, "AXRole")) }.compactMap { element in
            let value = attribute(element, "AXValue").map { String(describing: $0) } ?? ""
            let name = label(element)
            return name.isEmpty && value.isEmpty ? nil : ["role": String(string(element, "AXRole").dropFirst(2)), "name": name, "value": value]
        }
    }
    return ["window": string(window, "AXTitle"),
            "huds": huds.map { ["title": string($0, "AXTitle"), "controls": rows($0)] as [String: Any] }]
}
