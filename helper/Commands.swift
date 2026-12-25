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
func dialogs(_ windows: [AXUIElement]) -> [(element: AXUIElement, info: [String: Any])] {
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
    for window in windows {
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

func isEdited(_ window: AXUIElement) -> Bool {
    linked(window, "AXCloseButton").map { flag($0, "AXEdited") } ?? false
}

func documentState() throws -> Any {
    guard let path = option("path") else { throw Failure(code: "usage", message: "path is required") }
    guard let motion = Motion.accessible(), let window = motion.openedDocument(path) else {
        return ["open": false, "edited": false]
    }
    return ["open": true, "edited": isEdited(window)]
}

func status() throws -> Any {
    let trusted = AXIsProcessTrusted()
    guard let app = Motion.running() else { return ["running": false, "trusted": trusted] }
    var result: [String: Any] = ["running": true, "pid": Int(app.processIdentifier), "trusted": trusted,
                                 "bundlePath": app.bundleURL?.path ?? ""]
    guard trusted else { return result }
    let motion = Motion(app: app), windows = motion.windows
    result["frontmost"] = flag(motion.element, "AXFrontmost")
    result["documents"] = windows.filter { string($0, "AXSubrole") == "AXStandardWindow" }.map { window -> [String: Any] in
        var item: [String: Any] = ["title": string(window, "AXTitle"), "main": flag(window, "AXMain"),
                                   "edited": isEdited(window)]
        if let path = Motion.path(of: window) { item["path"] = path }
        return item
    }
    result["dialogs"] = dialogs(windows).map(\.info)
    return result
}

/// Whether the tool that encoded an earlier export is still there. It quits up to half a second after the file is done.
func transcoding() throws -> Any {
    guard let app = Motion.running() else { return ["transcoding": false] }
    var query = [CTL_KERN, KERN_PROC, KERN_PROC_UID, Int32(getuid())], size = 0
    var processes = [kinfo_proc]()
    repeat {
        guard sysctl(&query, 4, nil, &size, nil, 0) == 0 else {
            throw Failure(code: "failed", message: "The running processes could not be read")
        }
        size += 16 * MemoryLayout<kinfo_proc>.stride
        processes = [kinfo_proc](repeating: kinfo_proc(), count: size / MemoryLayout<kinfo_proc>.stride)
    } while sysctl(&query, 4, &processes, &size, nil, 0) != 0 && errno == ENOMEM
    // The list includes processes that ended but were not collected yet; the name is cut to 16 characters.
    let found = processes.prefix(size / MemoryLayout<kinfo_proc>.stride).contains { process in
        process.kp_eproc.e_ppid == app.processIdentifier && withUnsafeBytes(of: process.kp_proc.p_comm) { name in
            String(decoding: name.prefix { $0 != 0 }, as: UTF8.self).hasPrefix("ProTranscoder")
        }
    }
    return ["transcoding": found]
}

func launch() throws -> Any {
    if let app = Motion.running() { return ["pid": Int(app.processIdentifier), "launched": false] }
    let url = URL(fileURLWithPath: option("app") ?? "/Applications/Motion.app")
    var outcome: Result<NSRunningApplication, Error>?
    NSWorkspace.shared.openApplication(at: url, configuration: .init()) { app, error in
        outcome = app.map { .success($0) } ?? .failure(error ?? Failure(code: "launch_failed", message: "Motion did not start"))
    }
    let end = Date().addingTimeInterval(60)
    while outcome == nil && Date() < end { RunLoop.current.run(until: Date().addingTimeInterval(0.01)) }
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

private let titlePadding = CharacterSet(charactersIn: ".… ")

func trimmed(_ title: String) -> String { title.trimmingCharacters(in: titlePadding) }

enum MenuQuery: Hashable {
    case path([String])
    case titles(Set<String>, String?)

    init() {
        if let path = options["path"] as? [String] {
            self = .path(path.map(trimmed))
        } else {
            self = .titles(Set((options["titles"] as? [String] ?? []).map(trimmed)), option("action"))
        }
    }

    func matches(_ item: MenuItem) -> Bool {
        switch self {
        case .path(let path): return item.path.map(trimmed) == path
        case .titles(let titles, let action):
            return titles.contains(trimmed(item.path.last!)) && matchesAction(item, action)
        }
    }

    func isCurrent(_ item: MenuItem) -> Bool {
        guard string(item.element, "AXTitle") == item.path.last! else { return false }
        if case .titles(_, let action) = self { return matchesAction(item, action) }
        return true
    }

    private func matchesAction(_ item: MenuItem, _ action: String?) -> Bool {
        action == nil || string(item.element, "AXIdentifier") == action
    }
}

func menuItem(_ motion: Motion, _ query: MenuQuery) throws -> MenuItem {
    if let item = motion.cache.menus[query], query.isCurrent(item) { return item }
    motion.cache.menus[query] = nil
    let hits = try menuItems(motion).filter(query.matches)
    guard let item = hits.first else { throw Failure(code: "menu_not_found", message: "No such menu item") }
    guard hits.count == 1 else {
        throw Failure(code: "menu_ambiguous", message: hits.map { $0.path.joined(separator: " > ") }.joined(separator: "; "))
    }
    motion.cache.menus[query] = item
    return item
}

func pressMenuItem(_ motion: Motion, _ beforePress: (() throws -> Void)? = nil) throws -> MenuItem {
    let query = MenuQuery()
    var path: [String] = []
    // Motion validates its menus lazily after activation; pressing a disabled item silently does nothing.
    guard let item = try wait(2, { () throws -> MenuItem? in
        let item = try menuItem(motion, query)
        path = item.path
        guard flag(item.element, "AXEnabled") else { return nil }
        if let beforePress {
            try beforePress()
            guard query.isCurrent(item), flag(item.element, "AXEnabled") else { return nil }
        }
        return item
    }) else {
        throw Failure(code: "menu_disabled", message: path.joined(separator: " > ") + " is disabled now")
    }
    try press(item.element)
    _ = string(motion.element, "AXTitle") // answered only once the main thread is free again
    return item
}

func listMenu() throws -> Any {
    let motion = try Motion()
    if options["activate"] as? Bool ?? false { try motion.activate(motion.document(option("document"))) }
    let wanted = option("contains")?.lowercased()
    return try menuItems(motion).filter { item in 
        wanted.map { (item.path + [string(item.element, "AXIdentifier")]).joined(separator: "/").lowercased().contains($0) } ?? true
    }
        .map { ["path": $0.path, "enabled": flag($0.element, "AXEnabled"), "action": string($0.element, "AXIdentifier")] }
}

func checkDialogs(_ motion: Motion) throws {
    if let first = dialogs(motion.windows).first {
        let title = first.info["title"] ?? "", texts = first.info["texts"] ?? ""
        throw Failure(code: "dialog_open", message: "A dialog is open: \(title) \(texts)")
    }
}

/// Presses a menu item given its full path, or any of `titles` (the same command in several languages).
func pressMenu() throws -> Any {
    let motion = try Motion()
    try checkDialogs(motion)
    if options["activate"] as? Bool ?? true { try motion.activate(motion.document(option("document"))) }
    return ["path": try pressMenuItem(motion).path]
}

// MARK: - Dialogs

func dialog(_ motion: Motion) throws -> AXUIElement {
    guard let first = dialogs(motion.windows).first else {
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

/// Chooses what Motion does with this export when it is done. The share destination keeps its own setting.
func setShareAction() throws -> Any {
    let motion = try Motion(), window = try dialog(motion), titles = options["titles"] as? [String] ?? []
    // The tabs are Info, Settings and Render in every language.
    let tabs = descendants(window, depth: 3) { string($0, "AXRole") == "AXRadioButton" }
    guard tabs.count > 1 else { throw Failure(code: "no_field", message: "The export window has no settings") }
    try press(tabs[1])
    guard let popup = wait(3, { descendants(window, depth: 4) { string($0, "AXRole") == "AXPopUpButton" }.last }) else {
        throw Failure(code: "no_field", message: "The export window has no action to choose")
    }
    if titles.contains(string(popup, "AXValue")) { return ["changed": false] }
    try press(popup)
    guard let item = wait(3, { descendant(popup, depth: 3) {
        string($0, "AXRole") == "AXMenuItem" && titles.contains(string($0, "AXTitle"))
    } }) else {
        if let menu = descendant(popup, depth: 2, where: { string($0, "AXRole") == "AXMenu" }) {
            AXUIElementPerformAction(menu, "AXCancel" as CFString)
        }
        throw Failure(code: "no_field", message: "The export window cannot save without opening the file")
    }
    try press(item)
    guard wait(3, { titles.contains(string(popup, "AXValue")) ? true : nil }) != nil else {
        throw Failure(code: "ax_error", message: "The export action did not change")
    }
    return ["changed": true]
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

private let timeShape = try! NSRegularExpression(pattern: "^-?[0-9]+([:;][0-9]+)*$")

func isTime(_ value: String) -> Bool {
    timeShape.firstMatch(in: value, range: NSRange(value.startIndex..., in: value)) != nil
}

/// The timing display is the only text field outside lists that holds a frame number or timecode.
func timingDisplay(_ window: AXUIElement) throws -> (field: AXUIElement, value: String) {
    func find(_ element: AXUIElement, _ depth: Int) -> (AXUIElement, String)? {
        let role = string(element, "AXRole")
        if role == "AXTextField" {
            let value = string(element, "AXValue")
            if isTime(value) { return (element, value) }
        }
        if depth == 0 || role == "AXOutline" || role == "AXScrollArea" || role == "AXBrowser" { return nil }
        for child in children(element) { if let hit = find(child, depth - 1) { return hit } }
        return nil
    }
    guard let display = find(window, 8) else {
        throw Failure(code: "no_playhead", message: "The timing display was not found")
    }
    return display
}

func setPlayhead(_ motion: Motion, _ field: AXUIElement, _ value: String) throws {
    try set(field, "AXValue", value as NSString)
    AXUIElementPerformAction(field, "AXConfirm" as CFString)
    _ = string(motion.element, "AXTitle")
}

func playhead() throws -> Any {
    let motion = try Motion(), window = try motion.document(option("document"))
    let display = try timingDisplay(window)
    if let value = option("value") {
        guard isTime(value) else { throw Failure(code: "usage", message: "Pass a frame number or a timecode") }
        try setPlayhead(motion, display.field, value)
        return ["value": string(display.field, "AXValue")]
    }
    return ["value": display.value]
}

func reloadDocument() throws -> Any {
    guard let path = option("path") else { throw Failure(code: "usage", message: "path is required") }
    guard let motion = Motion.accessible(), let window = motion.openedDocument(path) else {
        throw Motion.notOpen(path)
    }
    func checkEdited() throws {
        if isEdited(window) {
            throw Failure(code: "unsaved_changes",
                          message: "The document has unsaved changes in Motion; save or undo them first")
        }
    }
    try checkEdited()
    try checkDialogs(motion)
    let position = try timingDisplay(window).value
    if !motion.isFrontmost(window) { try motion.activate(window) }
    _ = try pressMenuItem(motion) {
        guard let current = motion.openedDocument(path), CFEqual(current, window) else {
            throw Motion.notOpen(path)
        }
        guard motion.isFrontmost(window) else {
            throw Failure(code: "not_frontmost", message: "Motion could not be brought to the front")
        }
        try checkEdited()
    }
    let windows = motion.windows
    let alerts = dialogs(windows)
    if !alerts.isEmpty {
        let text = alerts.map { alert in
            let title = alert.info["title"] as? String ?? ""
            let texts = alert.info["texts"] as? [String] ?? []
            let buttons = alert.info["buttons"] as? [String] ?? []
            return ([title] + texts + ["[\(buttons.joined(separator: ", "))]"])
                .filter { !$0.isEmpty }.joined(separator: " ")
        }.joined(separator: "; ")
        throw Failure(code: "reload_failed", message: "Motion reports: \(text)")
    }
    guard let reloaded = motion.openedDocument(path, windows: windows) else {
        throw Failure(code: "reload_failed", message: "The document closed instead of reloading")
    }
    let display = try timingDisplay(reloaded)
    if position != display.value { try setPlayhead(motion, display.field, position) }
    return ["path": path, "reloaded": true, "playhead": position]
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
    return ["number": number, "title": title, "width": size.width, "height": size.height,
            "canCapture": CGPreflightScreenCaptureAccess()]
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
