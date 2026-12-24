// Thin wrappers over the public accessibility API.
import AppKit
import ApplicationServices

let motionBundleID = "com.apple.motionapp"

struct Failure: Error { let code: String; let message: String }

func attribute(_ element: AXUIElement, _ name: String) -> AnyObject? {
    var value: AnyObject?
    return AXUIElementCopyAttributeValue(element, name as CFString, &value) == .success ? value : nil
}

func string(_ element: AXUIElement, _ name: String) -> String { attribute(element, name) as? String ?? "" }
func flag(_ element: AXUIElement, _ name: String) -> Bool { (attribute(element, name) as? NSNumber)?.boolValue ?? false }
func children(_ element: AXUIElement) -> [AXUIElement] { attribute(element, "AXChildren") as? [AXUIElement] ?? [] }

func linked(_ element: AXUIElement, _ name: String) -> AXUIElement? {
    guard let value = attribute(element, name), CFGetTypeID(value) == AXUIElementGetTypeID() else { return nil }
    return (value as! AXUIElement)
}

/// Visible label: SwiftUI puts it in the description, AppKit in the title.
func label(_ element: AXUIElement) -> String {
    let title = string(element, "AXTitle")
    return title.isEmpty ? string(element, "AXDescription") : title
}

func descendants(_ element: AXUIElement, depth: Int, where match: (AXUIElement) -> Bool) -> [AXUIElement] {
    var found: [AXUIElement] = []
    func walk(_ node: AXUIElement, _ left: Int) {
        if match(node) { found.append(node) }
        if left > 0 { for child in children(node) { walk(child, left - 1) } }
    }
    walk(element, depth)
    return found
}

func descendant(_ element: AXUIElement, depth: Int, where match: (AXUIElement) -> Bool) -> AXUIElement? {
    if match(element) { return element }
    guard depth > 0 else { return nil }
    for child in children(element) { if let hit = descendant(child, depth: depth - 1, where: match) { return hit } }
    return nil
}

func press(_ element: AXUIElement) throws {
    let result = AXUIElementPerformAction(element, "AXPress" as CFString)
    // A button that opens a modal session replies only after it closes.
    guard result == .success || result == .cannotComplete else {
        throw Failure(code: "ax_error", message: "AXPress failed with \(result.rawValue)")
    }
}

func set(_ element: AXUIElement, _ name: String, _ value: AnyObject) throws {
    let result = AXUIElementSetAttributeValue(element, name as CFString, value)
    guard result == .success else {
        throw Failure(code: "ax_error", message: "Setting \(name) failed with \(result.rawValue)")
    }
}

/// Polls until `body` returns a value or the timeout passes.
func wait<T>(_ seconds: Double, _ body: () -> T?) -> T? {
    let end = Date().addingTimeInterval(seconds)
    repeat {
        if let value = body() { return value }
        usleep(50_000)
    } while Date() < end
    return nil
}

struct Motion {
    let app: NSRunningApplication
    let element: AXUIElement

    static func running() -> NSRunningApplication? {
        // A crashed copy can stay registered; only a live process counts.
        NSRunningApplication.runningApplications(withBundleIdentifier: motionBundleID)
            .first { !$0.isTerminated && isAlive($0.processIdentifier) }
    }

    private static func isAlive(_ pid: pid_t) -> Bool {
        var info = proc_bsdshortinfo()
        let size = Int32(MemoryLayout<proc_bsdshortinfo>.size)
        return proc_pidinfo(pid, PROC_PIDT_SHORTBSDINFO, 0, &info, size) == size && info.pbsi_status != UInt32(SZOMB)
    }

    init() throws {
        guard let app = Motion.running() else { throw Failure(code: "not_running", message: "Motion is not running") }
        guard AXIsProcessTrusted() else {
            throw Failure(code: "no_accessibility_permission",
                          message: "Allow the host app in System Settings > Privacy & Security > Accessibility")
        }
        self.app = app
        element = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(element, 30)
    }

    var windows: [AXUIElement] { attribute(element, "AXWindows") as? [AXUIElement] ?? [] }

    static func path(of window: AXUIElement) -> String? {
        guard let url = URL(string: string(window, "AXDocument")), url.isFileURL else { return nil }
        return url.path
    }

    static func canonical(_ path: String) -> String {
        URL(fileURLWithPath: path).resolvingSymlinksInPath().path.precomposedStringWithCanonicalMapping
    }

    /// Finds a document window by path, or the only/main one when no path is given.
    func document(_ path: String?) throws -> AXUIElement {
        let documents = windows.filter { Motion.path(of: $0) != nil || string($0, "AXSubrole") == "AXStandardWindow" }
        if let path {
            let wanted = Motion.canonical(path)
            if let hit = documents.first(where: { Motion.path(of: $0).map(Motion.canonical) == wanted }) { return hit }
            throw Failure(code: "not_open", message: "Not open in Motion: \(path)")
        }
        if documents.count == 1 { return documents[0] }
        if let main = documents.first(where: { flag($0, "AXMain") }) { return main }
        throw Failure(code: documents.isEmpty ? "no_document" : "ambiguous_document",
                      message: documents.isEmpty ? "No document is open" : "Several documents are open; pass a path")
    }

    /// Menu items and shares are disabled unless Motion is frontmost with the document in front.
    func activate(_ window: AXUIElement) throws {
        AXUIElementSetAttributeValue(element, "AXFrontmost" as CFString, kCFBooleanTrue)
        AXUIElementSetAttributeValue(window, "AXMain" as CFString, kCFBooleanTrue)
        AXUIElementPerformAction(window, "AXRaise" as CFString)
        guard wait(3, { flag(element, "AXFrontmost") && flag(window, "AXMain") ? true : nil }) != nil else {
            throw Failure(code: "not_frontmost", message: "Motion could not be brought to the front")
        }
    }
}
