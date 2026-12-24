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
func wait<T>(_ seconds: Double, _ body: () throws -> T?) rethrows -> T? {
    let end = ProcessInfo.processInfo.systemUptime + seconds
    repeat {
        if let value = try body() { return value }
        usleep(10_000)
    } while ProcessInfo.processInfo.systemUptime < end
    return nil
}

final class MotionCache {
    let app: NSRunningApplication
    let element: AXUIElement
    var documents: [String: AXUIElement] = [:]
    var menus: [MenuQuery: MenuItem] = [:]

    init(_ app: NSRunningApplication) {
        self.app = app
        element = AXUIElementCreateApplication(app.processIdentifier)
        AXUIElementSetMessagingTimeout(element, 30)
    }
}

struct Motion {
    let cache: MotionCache
    var app: NSRunningApplication { cache.app }
    var element: AXUIElement { cache.element }

    private static var cached: MotionCache?

    static func running() -> NSRunningApplication? {
        // A crashed copy can stay registered; only a live process counts.
        func isRunning(_ app: NSRunningApplication) -> Bool { !app.isTerminated && isAlive(app.processIdentifier) }
        // Asking the system for the app costs several times more than reading a document's state.
        if let app = cached?.app, isRunning(app) { return app }
        cached = nil
        return NSRunningApplication.runningApplications(withBundleIdentifier: motionBundleID).first(where: isRunning)
    }

    static func accessible() -> Motion? {
        guard let app = running(), AXIsProcessTrusted() else { return nil }
        return Motion(app: app)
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
        self.init(app: app)
    }

    init(app: NSRunningApplication) {
        if let cached = Motion.cached, cached.app.isEqual(app) {
            cache = cached
        } else {
            cache = MotionCache(app)
            Motion.cached = cache
        }
    }

    var windows: [AXUIElement] { attribute(element, "AXWindows") as? [AXUIElement] ?? [] }

    static func path(of window: AXUIElement) -> String? {
        guard let url = URL(string: string(window, "AXDocument")), url.isFileURL else { return nil }
        return url.path
    }

    static func canonical(_ path: String) -> String {
        URL(fileURLWithPath: path).resolvingSymlinksInPath().path.precomposedStringWithCanonicalMapping
    }

    static func notOpen(_ path: String) -> Failure {
        Failure(code: "not_open", message: "Not open in Motion: \(path)")
    }

    func openedDocument(_ path: String, windows current: [AXUIElement]? = nil) -> AXUIElement? {
        let wanted = Motion.canonical(path)
        if current == nil, let window = cache.documents[wanted], let path = Motion.path(of: window),
           path == wanted || Motion.canonical(path) == wanted {
            return window
        }
        cache.documents.removeAll(keepingCapacity: true)
        for window in current ?? windows {
            guard let path = Motion.path(of: window) else { continue }
            let key = Motion.canonical(path)
            if cache.documents[key] == nil { cache.documents[key] = window }
        }
        return cache.documents[wanted]
    }

    /// Finds a document window by path, or the only/main one when no path is given.
    func document(_ path: String?) throws -> AXUIElement {
        if let path {
            guard let window = openedDocument(path) else { throw Motion.notOpen(path) }
            return window
        }
        let documents = windows.filter { Motion.path(of: $0) != nil || string($0, "AXSubrole") == "AXStandardWindow" }
        if documents.count == 1 { return documents[0] }
        if let main = documents.first(where: { flag($0, "AXMain") }) { return main }
        throw Failure(code: documents.isEmpty ? "no_document" : "ambiguous_document",
                      message: documents.isEmpty ? "No document is open" : "Several documents are open; pass a path")
    }

    /// Menu items and shares are disabled unless Motion is frontmost with the document in front.
    func isFrontmost(_ window: AXUIElement) -> Bool {
        flag(element, "AXFrontmost") && flag(window, "AXMain")
    }

    func activate(_ window: AXUIElement) throws {
        AXUIElementSetAttributeValue(element, "AXFrontmost" as CFString, kCFBooleanTrue)
        AXUIElementSetAttributeValue(window, "AXMain" as CFString, kCFBooleanTrue)
        AXUIElementPerformAction(window, "AXRaise" as CFString)
        guard wait(3, { isFrontmost(window) ? true : nil }) != nil else {
            throw Failure(code: "not_frontmost", message: "Motion could not be brought to the front")
        }
    }
}
