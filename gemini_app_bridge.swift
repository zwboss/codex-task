import AppKit
import ApplicationServices
import Darwin

struct BridgeFailure: Error {
    let code: String
    let message: String

    init(_ code: String, _ message: String) {
        self.code = code
        self.message = message
    }
}

let bundleID = "com.google.GeminiMacOS"
let failedTurn = "chat.failedTurnErrorView"
let dumpHint = "hint: inspect the hidden window with `codex-task gemini-app dump`"
let maxLine = 16 * 1024 * 1024
let axTimeout: Float = 2

// The bridge handles requests serially on its main thread.
final class AXBudget {
    var deadline = TimeInterval.infinity
    var failures = 0

    func check() throws {
        guard uptime() < deadline else { throw BridgeFailure("TIMEOUT", "Gemini App request deadline expired.") }
    }

    func call(_ element: AXUIElement, _ action: () -> AXError) -> AXError {
        let remaining = deadline - uptime()
        guard remaining > 0 else {
            failures += 1
            return .cannotComplete
        }
        let shortened = remaining < Double(axTimeout)
        if shortened { AXUIElementSetMessagingTimeout(element, Float(remaining)) }
        defer { if shortened { AXUIElementSetMessagingTimeout(element, 0) } }
        let result = action()
        if [.cannotComplete, .failure, .invalidUIElement, .apiDisabled].contains(result) { failures += 1 }
        return result
    }

    func withDeadline<T>(_ end: TimeInterval, _ action: () throws -> T) rethrows -> T {
        let previous = deadline
        deadline = end
        defer { deadline = previous }
        return try action()
    }
}

let axBudget = AXBudget()

extension AXUIElement {
    func attribute<T>(_ name: String) -> T? {
        var result: CFTypeRef?
        let status = axBudget.call(self) { AXUIElementCopyAttributeValue(self, name as CFString, &result) }
        guard status == .success else { return nil }
        return result as? T
    }

    var identifier: String? { attribute(kAXIdentifierAttribute) }
    var role: String? { attribute(kAXRoleAttribute) }
    var title: String? { attribute(kAXTitleAttribute) }
    var label: String? { attribute(kAXDescriptionAttribute) }
    var value: String { attribute(kAXValueAttribute) ?? "" }
    var children: [AXUIElement] { attribute(kAXChildrenAttribute) ?? [] }

    func descendants(depth: Int = 18) -> [AXUIElement] {
        guard depth > 0 else { return [self] }
        return [self] + children.flatMap { $0.descendants(depth: depth - 1) }
    }

    func press(_ message: String) throws {
        try axBudget.check()
        guard axBudget.call(self, { AXUIElementPerformAction(self, kAXPressAction as CFString) }) == .success else {
            throw BridgeFailure("AX_ACTION_FAILED", message)
        }
    }

    func setValue(_ text: String) -> Bool {
        axBudget.call(self) { AXUIElementSetAttributeValue(self, kAXValueAttribute as CFString, text as CFString) } == .success
    }

    func matches(_ labels: [String], role expected: String) -> Bool {
        role == expected && [title, label].compactMap { $0 }.contains { labels.contains($0) }
    }

    var markdown: String {
        // Gemini exposes rendered attachments as U+FFFC in AXValue. AXDescription has the original Markdown.
        let text = value
        let attachment = text.contains("\u{FFFC}")
        let code = isCode
        let raw = text.isEmpty || attachment ? label ?? "" : ""
        let language: String? = code || attachment ? attribute("AXCodeLanguage") : nil
        return markdownFragment(raw.isEmpty ? text : raw, code: code, attachment: attachment, language: language)
    }

    var isCode: Bool { role == "AXCode" || (attribute(kAXSubroleAttribute) as String?) == "AXCode" }
}

func markdownFragment(_ source: String, code: Bool, attachment: Bool = false, language: String? = nil) -> String {
    let trimmed = source.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return "" }
    var body = source.trimmingCharacters(in: .newlines)
    // An AX description may already include its original Markdown fences.
    if body.range(of: #"(?m)^ {0,3}(`{3,}|~{3,})[^\n]*\n[\s\S]*?^ {0,3}\1[ \t]*$"#,
                  options: .regularExpression) != nil { return body }
    let first = body.split(separator: "\n", maxSplits: 1).first.map(String.init) ?? ""
    let header = first.trimmingCharacters(in: .whitespaces)
    let hint = language?.trimmingCharacters(in: .whitespacesAndNewlines)
    var info = hint.flatMap { $0.range(of: "^[A-Za-z0-9_+.#-]+$", options: .regularExpression) == nil ? nil : $0 }
    if (code || attachment) && info == nil && ["action", "json"].contains(header.lowercased()) {
        info = header
    }
    guard code || info != nil else { return trimmed }
    if header == info, let newline = body.firstIndex(of: "\n") {
        body = String(body[body.index(after: newline)...])
    }
    let runs = body.split(whereSeparator: { $0 != "`" })
    let fence = String(repeating: "`", count: max(3, (runs.map(\.count).max() ?? 0) + 1))
    return fence + (info ?? "") + "\n" + body + "\n" + fence
}

func uptime() -> TimeInterval {
    ProcessInfo.processInfo.systemUptime
}

func waitFor<T>(_ seconds: TimeInterval, failure: BridgeFailure, _ check: () throws -> T?) throws -> T {
    let deadline = min(uptime() + seconds, axBudget.deadline)
    repeat {
        try axBudget.check()
        let result = try check()
        try axBudget.check()
        if let result { return result }
        RunLoop.current.run(until: Date(timeIntervalSinceNow: max(0, min(0.25, deadline - uptime()))))
    } while uptime() < deadline
    throw failure
}

func runningApp() -> NSRunningApplication? {
    NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).first
}

func hiddenConfiguration() -> NSWorkspace.OpenConfiguration {
    let options = NSWorkspace.OpenConfiguration()
    options.activates = false
    options.hides = true
    options.addsToRecentItems = false
    return options
}

func openHiddenApp() throws -> NSRunningApplication {
    if let app = runningApp() { return app }
    guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) else {
        throw BridgeFailure("APP_NOT_FOUND", "Install Gemini App and sign in on the desktop.")
    }
    NSWorkspace.shared.openApplication(at: url, configuration: hiddenConfiguration(), completionHandler: nil)
    return try waitFor(15, failure: BridgeFailure("APP_UNAVAILABLE", "Gemini App did not start.")) {
        runningApp()
    }
}

func requireAccessibility() throws {
    guard AXIsProcessTrusted() else {
        throw BridgeFailure("ACCESSIBILITY_REQUIRED",
                            "Grant Accessibility access to /bin/sh in System Settings.")
    }
}

func requireHidden(_ app: NSRunningApplication) throws {
    guard !app.isTerminated else { throw BridgeFailure("APP_UNAVAILABLE", "Gemini App exited.") }
    guard app.isHidden && !app.isActive else {
        throw BridgeFailure("APP_VISIBLE", "Hide Gemini App with Cmd-H before using the bridge.")
    }
}

func currentWindow(_ root: AXUIElement) -> AXUIElement? {
    if let window: AXUIElement = root.attribute(kAXMainWindowAttribute) { return window }
    let windows: [AXUIElement] = root.attribute(kAXWindowsAttribute) ?? []
    return windows.count == 1 ? windows.first : nil
}

func unique(_ nodes: [AXUIElement]) -> AXUIElement? {
    nodes.count == 1 ? nodes[0] : nil
}

func composer(_ elements: [AXUIElement], ordinary: Bool = true) -> AXUIElement? {
    unique(elements.filter { node in
        guard node.role == kAXTextAreaRole else { return false }
        let temporary = ["通过临时对话提问", "Ask in a temporary chat", "Ask in a Temporary Chat"]
        if ordinary && temporary.contains(node.label ?? "") { return false }
        var settable = DarwinBoolean(false)
        return axBudget.call(node) {
            AXUIElementIsAttributeSettable(node, kAXValueAttribute as CFString, &settable)
        } == .success
            && settable.boolValue
    })
}

func isSignIn(_ elements: [AXUIElement]) -> Bool {
    elements.contains { node in
        ["Sign in", "Sign In", "Log in", "登录", "登入"].contains(node.title ?? node.label ?? "")
            && [kAXButtonRole, "AXLink"].contains(node.role ?? "")
    }
}

func conversationID(_ nodes: [AXUIElement]) -> String? {
    for node in nodes {
        for key in [kAXURLAttribute, kAXDocumentAttribute] {
            let raw: String? = node.attribute(key)
            let url: URL? = node.attribute(key)
            guard let url = url ?? raw.flatMap(URL.init(string:)) else { continue }
            let parts = url.pathComponents.filter { $0 != "/" }
            let id: String?
            switch (url.scheme, url.host, parts.count) {
            case ("googlegemini", "conversation", 1): id = parts.first
            case ("https", "gemini.google.com", 2) where ["app", "conversation"].contains(parts[0]): id = parts.last
            default: id = nil
            }
            if let id, id.range(of: "^[A-Za-z0-9_-]{1,128}$", options: .regularExpression) != nil {
                return id
            }
        }
    }
    return nil
}

struct UI {
    let window: AXUIElement
    let elements: [AXUIElement]
    let id: String?

    init(window: AXUIElement, root: AXUIElement) {
        self.window = window
        elements = window.descendants()
        // Restrict to the window and its own content roots. Links in replies can point to unrelated chats.
        id = conversationID([window, root] + window.children.filter { $0.role == "AXWebArea" })
    }

    var rows: [AXUIElement] { elements.filter { $0.role == kAXRowRole } }
    var replyRows: [AXUIElement] { rows.filter { $0.descendants().contains { $0.identifier == "copy-button" } } }
    var failures: [AXUIElement] { elements.filter { $0.identifier == failedTurn } }
    var stop: AXUIElement? { unique(elements.filter { $0.identifier == "stop_button" }) }
    var generating: Bool { elements.contains { $0.identifier == "stop_button" } }
    var draft: AXUIElement? { composer(elements, ordinary: false) }

    var busy: Bool {
        generating || !(draft?.value ?? "").isEmpty
    }

    var blank: Bool {
        composer(elements) != nil && !busy && replyRows.isEmpty && failures.isEmpty && rows.isEmpty
    }

    static func text(_ row: AXUIElement) -> String {
        func fragments(_ node: AXUIElement, _ depth: Int) -> [String] {
            guard depth >= 0, uptime() < axBudget.deadline else { return [] }
            if node.role == kAXStaticTextRole || node.isCode {
                let text = node.markdown
                if !text.isEmpty { return [text] }
            }
            return node.children.flatMap { fragments($0, depth - 1) }
        }
        return fragments(row, 18).joined(separator: "\n")
    }

    var fingerprint: [String] {
        [window.title ?? "", String(rows.count)] + rows.suffix(3).map(Self.text)
    }
}

struct Baseline {
    let rows: [AXUIElement]
    let replies: [AXUIElement]
    let failures: [AXUIElement]
    let lastReply: String

    init(_ ui: UI) {
        rows = ui.rows
        replies = ui.replyRows
        failures = ui.failures
        lastReply = replies.last.map(UI.text) ?? ""
    }

    func reply(_ ui: UI) -> String? {
        guard !ui.generating, let row = ui.replyRows.last else { return nil }
        let text = UI.text(row)
        guard !text.isEmpty else { return nil }
        if ui.replyRows.count > replies.count || (!replies.contains(row) && text != lastReply) {
            return text
        }
        return nil
    }

    func partial(_ ui: UI) -> String? {
        // While generating, only use a row beyond both the previous chat and the newly submitted user row.
        guard ui.generating, ui.rows.count >= rows.count + 2, let row = ui.rows.last,
              !rows.contains(row), !ui.replyRows.contains(row) else { return nil }
        let text = UI.text(row)
        return text.isEmpty ? nil : text
    }

    func failed(_ ui: UI) -> Bool {
        ui.failures.count > failures.count || ui.failures.contains { !failures.contains($0) }
    }
}

enum GenerationPhase {
    case submitted, generating, ended

    mutating func observe(stopVisible: Bool, endVisible: Bool) {
        if endVisible { self = .ended }
        else if stopVisible && self != .ended { self = .generating }
    }

    func stopReady(stopVisible: Bool) -> Bool { stopVisible || self == .ended }
}

struct Generation {
    let baseline: Baseline
    let awaitingPlan: Bool
    let priorPlanControls: [AXUIElement]
    var phase: GenerationPhase = .submitted
    var stopDeadline: TimeInterval?
}

final class Connection {
    let fd: Int32

    init(_ fd: Int32) {
        self.fd = fd
    }

    func alive() throws {
        try axBudget.check()
        var byte: UInt8 = 0
        let n = recv(fd, &byte, 1, MSG_PEEK | MSG_DONTWAIT)
        if n == 0 || n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR {
            throw BridgeFailure("CANCELED", "The client disconnected.")
        }
    }

    func readRequest() throws -> [String: Any]? {
        var buffer = Data()
        var chunk = [UInt8](repeating: 0, count: 65536)
        let deadline = uptime() + 10
        while uptime() < deadline {
            let count = recv(fd, &chunk, chunk.count, 0)
            if count == 0 { return nil }
            if count < 0 {
                if errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK { continue }
                throw BridgeFailure("BRIDGE_PROTOCOL", "Could not read the request.")
            }
            if let newline = chunk[..<count].firstIndex(of: 10) {
                buffer.append(contentsOf: chunk[..<newline])
                if buffer.count > maxLine { break }
                guard let object = try? JSONSerialization.jsonObject(with: buffer), let request = object as? [String: Any]
                else { throw BridgeFailure("BRIDGE_PROTOCOL", "Expected a JSON object.") }
                return request
            }
            buffer.append(contentsOf: chunk[..<count])
            if buffer.count > maxLine { break }
        }
        throw BridgeFailure("BRIDGE_PROTOCOL", "Request exceeded the time or 16 MiB size limit.")
    }

    func emit(_ response: [String: Any]) throws {
        var data = try JSONSerialization.data(withJSONObject: response)
        guard data.count <= maxLine else { throw BridgeFailure("BRIDGE_PROTOCOL", "Response exceeds 16 MiB.") }
        data.append(10)
        try data.withUnsafeBytes { bytes in
            guard let base = bytes.baseAddress else { return }
            var sent = 0
            let deadline = uptime() + Double(axTimeout)
            while sent < bytes.count {
                guard uptime() < deadline else { throw BridgeFailure("TIMEOUT", "Response write deadline expired.") }
                let n = Darwin.send(fd, base.advanced(by: sent), bytes.count - sent, 0)
                if n < 0 && errno == EINTR { continue }
                guard n > 0 else { throw BridgeFailure("CANCELED", "Could not send to the client.") }
                sent += n
            }
        }
    }
}

final class Bridge {
    // Existing AX identifiers are used for submission and response detection. The remaining controls
    // are located by exact, role-checked labels until their identifiers can be verified in an AX dump.
    let modelPickerLabels = ["Model", "Choose model", "Select model", "模型", "选择模型"]
    let modelLabels = ["Fast", "Thinking", "Pro", "快速", "思考", "专业版"]
    let toolsLabels = ["Tools", "工具"]
    let researchLabels = ["Deep Research", "深度研究"]
    let confirmLabels = ["Start research", "Start Research", "开始研究"]

    var session: String?
    var pid: pid_t?
    var window: AXUIElement?
    var native: String?
    var fingerprint: [String]?
    var researchPrepared = false
    var lastStop: String?
    var generation: Generation?

    func ui(_ app: NSRunningApplication, _ root: AXUIElement) throws -> UI {
        try axBudget.check()
        try requireHidden(app)
        guard let window = currentWindow(root) else {
            throw BridgeFailure("APP_UNAVAILABLE", "Gemini App needs one accessible window.")
        }
        let state = UI(window: window, root: root)
        try axBudget.check()
        return state
    }

    func remember(_ key: String, _ app: NSRunningApplication, _ ui: UI) {
        session = key
        pid = app.processIdentifier
        window = ui.window
        native = ui.id
        fingerprint = ui.fingerprint
    }

    func owns(_ key: String, _ app: NSRunningApplication, _ ui: UI) -> Bool {
        guard session == key, pid == app.processIdentifier, ui.window == window else { return false }
        if let native, let id = ui.id { return native == id }
        return ui.fingerprint == fingerprint
    }

    func modelControl(_ ui: UI) -> AXUIElement? {
        unique(ui.elements.filter { node in
            node.matches(modelPickerLabels + modelLabels, role: kAXPopUpButtonRole)
                || node.matches(modelPickerLabels + modelLabels, role: kAXButtonRole)
        })
    }

    func displayedModel(_ ui: UI) -> String? {
        guard let control = modelControl(ui) else { return nil }
        return ([control.value, control.title ?? "", control.label ?? ""])
            .first { !$0.isEmpty && !modelPickerLabels.contains($0) }
    }

    func details(_ ui: UI) -> [String: Any] {
        var reply: [String: Any] = [:]
        if let id = ui.id { reply["conversation_id"] = id }
        if let model = displayedModel(ui) { reply["model"] = model }
        return reply
    }

    func check() -> [String: Any] {
        let trusted = AXIsProcessTrusted()
        let existing = runningApp()
        let installed = existing != nil || NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) != nil
        let parent = getppid()
        // PROC_PIDPATHINFO_MAXSIZE is a C expression macro unavailable in Swift.
        var parentPath = [UInt8](repeating: 0, count: 4 * Int(MAXPATHLEN))
        let path: String? = proc_pidpath(parent, &parentPath, UInt32(parentPath.count)) > 0
            ? String(decoding: parentPath.prefix(while: { $0 != 0 }), as: UTF8.self) : nil
        var response: [String: Any] = ["bridge": true, "accessibility": trusted,
                                       "parent_pid": parent, "parent_path": path as Any? ?? NSNull(),
                                       "installed": installed,
                                       "running": existing != nil, "hidden": existing.map { $0.isHidden && !$0.isActive } ?? false,
                                       "logged_in": NSNull(), "ready": false]
        do {
            try requireAccessibility()
            guard installed else { throw BridgeFailure("APP_NOT_FOUND", "Install and sign in to Gemini App.") }
            guard let app = existing else { throw BridgeFailure("APP_UNAVAILABLE", "Open Gemini App, sign in, then hide it.") }
            let root = AXUIElementCreateApplication(app.processIdentifier)
            let state = try ui(app, root)
            let signIn = isSignIn(state.elements)
            if signIn || state.draft != nil { response["logged_in"] = !signIn }
            guard !signIn else { throw BridgeFailure("AUTH_REQUIRED", "Sign in to Gemini App, then hide it.") }
            guard state.draft != nil else {
                throw BridgeFailure("APP_UNAVAILABLE", "Could not verify a signed-in composer; " + dumpHint)
            }
            guard !state.busy else { throw BridgeFailure("APP_BUSY", "Gemini has an active response or an unsent draft.") }
            response["ready"] = true
            if let model = displayedModel(state) { response["model"] = model }
        } catch let error as BridgeFailure {
            response["code"] = error.code
            response["message"] = error.message
        } catch {
            response["code"] = "APP_UNAVAILABLE"
            response["message"] = error.localizedDescription
        }
        return response
    }

    func open(_ key: String, _ request: [String: Any], _ app: NSRunningApplication, _ root: AXUIElement,
              _ client: Connection) throws -> [String: Any] {
        let resume = (request["resume"] as? Bool) == true
        var state = try waitFor(12, failure: BridgeFailure("APP_UNAVAILABLE", "Gemini App needs an accessible hidden window.")) {
            () throws -> UI? in
            try client.alive()
            try requireHidden(app)
            return currentWindow(root).map { UI(window: $0, root: root) }
        }
        guard !isSignIn(state.elements) else { throw BridgeFailure("AUTH_REQUIRED", "Sign in to Gemini App.") }
        if pid == app.processIdentifier && state.window == window && (native == nil || state.id == nil || state.id == native) {
            observeGeneration(state, stopVisible: state.generating)
            if let generation, generation.phase != .ended {
                throw BridgeFailure("APP_BUSY", "A submitted Gemini response has not ended.")
            }
        }
        guard !state.busy else { throw BridgeFailure("APP_BUSY", "Gemini has an active response or an unsent draft.") }
        var restored = resume && owns(key, app, state)
        if resume && !restored, let id = request["conversation_id"] as? String,
           id.range(of: "^[A-Za-z0-9_-]{1,128}$", options: .regularExpression) != nil {
            if state.id != id, let appURL = app.bundleURL, let link = URL(string: "googlegemini://conversation/\(id)") {
                NSWorkspace.shared.open([link], withApplicationAt: appURL, configuration: hiddenConfiguration(),
                                        completionHandler: nil)
                do {
                    state = try waitFor(5, failure: BridgeFailure("SESSION_LOST", "Could not verify the conversation URL.")) {
                        () throws -> UI? in
                        try client.alive()
                        let next = try self.ui(app, root)
                        return next.id == id && composer(next.elements) != nil ? next : nil
                    }
                } catch let error as BridgeFailure where error.code == "SESSION_LOST" {
                    state = try ui(app, root)
                }
            }
            restored = state.id == id && composer(state.elements) != nil
        }
        if !restored && !state.blank {
            let menu: AXUIElement? = root.attribute(kAXMenuBarAttribute)
            let labels = ["New Chat", "New chat", "Start a New Chat", "New Conversation",
                          "新对话", "发起新对话", "新建对话"]
            let menuItem = unique((menu?.descendants(depth: 5) ?? []).filter { $0.matches(labels, role: kAXMenuItemRole) })
            let button = unique(state.elements.filter { $0.matches(labels, role: kAXButtonRole) })
            guard let control = menuItem ?? button else {
                throw BridgeFailure("UNSUPPORTED", "Could not identify the ordinary New Chat control; " + dumpHint)
            }
            try client.alive()
            try requireHidden(app)
            try control.press("Could not open an ordinary Gemini conversation.")
            state = try waitFor(8, failure: BridgeFailure("APP_UNAVAILABLE", "Gemini did not open an empty ordinary chat; " + dumpHint)) {
                () throws -> UI? in
                try client.alive()
                let next = try self.ui(app, root)
                return next.blank ? next : nil
            }
        }
        guard composer(state.elements) != nil, !state.busy else {
            throw BridgeFailure("APP_UNAVAILABLE", "No idle ordinary Gemini composer; " + dumpHint)
        }
        researchPrepared = false
        generation = nil
        lastStop = nil
        remember(key, app, state)
        return details(state).merging(["restored": restored]) { _, value in value }
    }

    func selectModel(_ name: String, _ app: NSRunningApplication, _ root: AXUIElement,
                     _ client: Connection) throws -> String {
        let state = try ui(app, root)
        if displayedModel(state) == name { return name }
        guard let control = modelControl(state) else {
            throw BridgeFailure("UNSUPPORTED", "Could not identify the Gemini model picker; " + dumpHint)
        }
        try client.alive()
        try control.press("Could not open the Gemini model picker.")
        let item = try waitFor(4, failure: BridgeFailure("UNSUPPORTED", "Model \(name) is unavailable; " + dumpHint)) {
            () throws -> AXUIElement? in
            try client.alive()
            let nodes = try self.ui(app, root).elements + root.descendants(depth: 4)
            let matches = nodes.filter { $0.matches([name], role: kAXMenuItemRole) || $0.matches([name], role: kAXRadioButtonRole) }
            return unique(Array(Set(matches)))
        }
        try client.alive()
        try requireHidden(app)
        try item.press("Gemini did not accept the model selection.")
        return try waitFor(4, failure: BridgeFailure("UNSUPPORTED", "Could not verify selected model \(name); " + dumpHint)) {
            () throws -> String? in
            try client.alive()
            let active = self.displayedModel(try self.ui(app, root))
            return active == name ? active : nil
        }
    }

    func researchSelected(_ ui: UI) -> Bool {
        ui.elements.contains { node in
            node.matches(["Remove Deep Research", "移除深度研究"], role: kAXButtonRole)
                || node.matches(researchLabels, role: kAXCheckBoxRole) && (node.attribute(kAXValueAttribute) as NSNumber?) == 1
        }
    }

    func prepareResearch(_ app: NSRunningApplication, _ root: AXUIElement, _ client: Connection) throws {
        let state = try ui(app, root)
        if researchSelected(state) {
            researchPrepared = true
            return
        }
        guard let menu = unique(state.elements.filter({ $0.matches(toolsLabels, role: kAXButtonRole)
                || $0.matches(toolsLabels, role: kAXPopUpButtonRole) })) else {
            throw BridgeFailure("UNSUPPORTED", "Could not identify the Gemini Tools picker; " + dumpHint)
        }
        try client.alive()
        try menu.press("Could not open the Gemini Tools picker.")
        let research = try waitFor(4, failure: BridgeFailure("UNSUPPORTED", "Deep Research is unavailable; " + dumpHint)) {
            () throws -> AXUIElement? in
            try client.alive()
            let nodes = try self.ui(app, root).elements + root.descendants(depth: 4)
            let matches = nodes.filter { $0.matches(self.researchLabels, role: kAXMenuItemRole)
                || $0.matches(self.researchLabels, role: kAXRadioButtonRole) }
            return unique(Array(Set(matches)))
        }
        try client.alive()
        try requireHidden(app)
        try research.press("Gemini did not accept the Deep Research selection.")
        researchPrepared = try waitFor(4, failure: BridgeFailure("UNSUPPORTED", "Could not verify the Deep Research selection; " + dumpHint)) {
            () throws -> Bool? in
            try client.alive()
            return try self.researchSelected(self.ui(app, root)) ? true : nil
        }
    }

    func observeGeneration(_ state: UI, stopVisible: Bool) {
        guard let active = generation, active.phase != .ended else { return }
        let failures = axBudget.failures
        let ended = !stopVisible && (active.baseline.failed(state) || active.baseline.reply(state) != nil
            || active.awaitingPlan && state.elements.contains {
                $0.matches(confirmLabels, role: kAXButtonRole) && !active.priorPlanControls.contains($0)
            })
        if axBudget.failures == failures {
            generation?.phase.observe(stopVisible: stopVisible, endVisible: ended)
        }
    }

    func stop(_ app: NSRunningApplication, _ root: AXUIElement, owns: (UI) -> Bool) throws -> String {
        func buttons(verifyOwnership: Bool) throws -> [AXUIElement] {
            let failures = axBudget.failures
            let state = try ui(app, root)
            if verifyOwnership && !owns(state) || state.window != window
                || native != nil && state.id != nil && state.id != native {
                throw BridgeFailure("SESSION_LOST", "Could not verify which conversation Gemini is showing.")
            }
            let buttons = state.elements.filter { $0.identifier == "stop_button" }
            let observed = !buttons.isEmpty || state.draft != nil
            guard observed, axBudget.failures == failures else {
                throw BridgeFailure("AX_UNAVAILABLE", "Could not verify whether Gemini is generating.")
            }
            observeGeneration(state, stopVisible: !buttons.isEmpty)
            return buttons
        }

        let initial: [AXUIElement]
        if let generation, generation.phase != .ended {
            let deadline = min(axBudget.deadline, generation.stopDeadline ?? uptime() + 3)
            self.generation?.stopDeadline = deadline
            let error = BridgeFailure("STOP_UNCONFIRMED", "No stop control or end signal appeared after submission.")
            guard uptime() < deadline else { throw error }
            initial = try axBudget.withDeadline(deadline) {
                do {
                    return try waitFor(3, failure: error) {
                        let next = try buttons(verifyOwnership: true)
                        return self.generation?.phase.stopReady(stopVisible: !next.isEmpty) == true ? next : nil
                    }
                } catch let failure as BridgeFailure where failure.code == "TIMEOUT" {
                    throw error
                }
            }
        } else {
            initial = try buttons(verifyOwnership: true)
        }
        guard !initial.isEmpty else { return "idle" }
        guard let button = unique(initial) else {
            throw BridgeFailure("UNSUPPORTED", "Could not uniquely identify the stop control; " + dumpHint)
        }
        try requireHidden(app)
        try button.press("Could not stop Gemini generation.")
        _ = try waitFor(8, failure: BridgeFailure("STOP_FAILED", "Gemini generation did not stop.")) {
            try buttons(verifyOwnership: false).isEmpty ? true : nil
        }
        generation?.phase = .ended
        return "stopped"
    }

    func stopRequest(_ key: String, _ client: Connection) -> [String: Any] {
        do {
            try client.alive()
            if session == key, lastStop == "stopped" { return ["stop_status": "stopped"] }
            guard let app = runningApp() else { return ["stop_status": "idle"] }
            try requireAccessibility()
            let root = AXUIElementCreateApplication(app.processIdentifier)
            let result = try stop(app, root) {
                if let generation = self.generation, generation.phase != .ended {
                    return self.session == key && self.pid == app.processIdentifier
                }
                return self.owns(key, app, $0)
            }
            if let current = try? ui(app, root) { remember(key, app, current) }
            return ["stop_status": result]
        } catch let error as BridgeFailure {
            return ["stop_status": "unconfirmed", "message": "\(error.code): \(error.message)"]
        } catch {
            return ["stop_status": "unconfirmed", "message": error.localizedDescription]
        }
    }

    func send(_ key: String, _ text: String, _ seconds: TimeInterval, _ research: Bool, _ app: NSRunningApplication,
              _ root: AXUIElement, _ client: Connection) throws -> [String: Any] {
        let state = try ui(app, root)
        guard owns(key, app, state) else { throw BridgeFailure("SESSION_LOST", "The App is no longer showing this conversation.") }
        guard !state.busy, let input = composer(state.elements) else {
            throw BridgeFailure("APP_BUSY", "Gemini has no idle ordinary composer.")
        }
        lastStop = nil
        if research && (!researchPrepared || !researchSelected(state)) {
            throw BridgeFailure("UNSUPPORTED", "Deep Research has not been selected; " + dumpHint)
        }
        if !research && researchSelected(state) {
            throw BridgeFailure("UNSUPPORTED", "Deep Research is still selected; hint: clear the tool in Gemini App and hide the window.")
        }
        researchPrepared = false
        var baseline = Baseline(state)
        var pressed = false
        do {
            try client.alive()
            guard input.setValue(text) else {
                throw BridgeFailure("AX_ACTION_FAILED", "Could not fill the Gemini composer.")
            }
            let send = try waitFor(5, failure: BridgeFailure("AX_ACTION_FAILED", "Gemini did not enable the submit button.")) {
                () throws -> AXUIElement? in
                try client.alive()
                let state = try self.ui(app, root)
                guard state.window == self.window, input.value == text else { return nil }
                return unique(state.elements.filter { $0.identifier == "send_button" })
            }
            try client.alive()
            try requireHidden(app)
            let priorPlans = research ? state.elements.filter { $0.matches(confirmLabels, role: kAXButtonRole) } : []
            generation = Generation(baseline: baseline, awaitingPlan: research, priorPlanControls: priorPlans)
            pressed = true
            try send.press("Gemini did not accept submission.")
            try client.emit(["event": "submitted"])
            var confirmed = !research
            var lastPartial = ""
            var lastProgress = uptime() - 2
            let result = try waitFor(seconds, failure: BridgeFailure("TIMEOUT", "Gemini did not return a complete response.")) {
                () throws -> [String: Any]? in
                try client.alive()
                let next = try self.ui(app, root)
                guard next.window == self.window, self.native == nil || next.id == nil || next.id == self.native else {
                    throw BridgeFailure("APP_CHANGED", "Gemini changed windows or conversations during generation.")
                }
                if next.generating { self.generation?.phase.observe(stopVisible: true, endVisible: false) }
                if baseline.failed(next) {
                    self.generation?.phase = .ended
                    throw BridgeFailure("FAILED_TURN", "Gemini App reported a failed turn.")
                }
                if !confirmed {
                    let confirm = unique(next.elements.filter { $0.matches(self.confirmLabels, role: kAXButtonRole) })
                    if let confirm, !next.generating {
                        let row = next.rows.last { $0.descendants().contains(confirm) }
                        let plan = row.map(UI.text) ?? baseline.reply(next) ?? ""
                        guard !plan.isEmpty else {
                            throw BridgeFailure("UNSUPPORTED", "Could not read the Deep Research plan; " + dumpHint)
                        }
                        try client.emit(["event": "plan", "text": plan])
                        try client.alive()
                        try requireHidden(app)
                        baseline = Baseline(next)
                        self.generation = Generation(baseline: baseline, awaitingPlan: false, priorPlanControls: [])
                        try confirm.press("Gemini did not accept the Deep Research plan.")
                        confirmed = true
                        lastPartial = ""
                        return nil
                    }
                    if baseline.reply(next) != nil {
                        self.generation?.phase = .ended
                        throw BridgeFailure("UNSUPPORTED", "Could not identify the Deep Research confirmation control; " + dumpHint)
                    }
                } else if let answer = baseline.reply(next) {
                    self.generation?.phase = .ended
                    self.remember(key, app, next)
                    return self.details(next).merging(["text": answer]) { _, value in value }
                }
                if uptime() - lastProgress >= 2, let partial = baseline.partial(next), partial != lastPartial {
                    if partial.hasPrefix(lastPartial) {
                        try client.emit(["event": "partial", "delta": String(partial.dropFirst(lastPartial.count))])
                    } else {
                        try client.emit(["event": "partial", "text": partial])
                    }
                    lastProgress = uptime()
                    lastPartial = partial
                }
                return nil
            }
            return result
        } catch {
            axBudget.withDeadline(uptime() + 5) {
                if pressed {
                    lastStop = try? stop(app, root) { _ in true }
                } else if let next = try? ui(app, root), next.window == window,
                          native == nil || next.id == nil || next.id == native {
                    if input.value == text {
                        // Clear only the unsent draft we inserted, while the window remains hidden.
                        _ = input.setValue("")
                    }
                }
                if generation?.phase == .ended, let current = try? ui(app, root), current.window == window,
                   native == nil || current.id == nil || current.id == native {
                    remember(key, app, current)
                }
            }
            throw error
        }
    }

    func dump(_ node: AXUIElement, depth: Int = 18) -> [String: Any] {
        guard uptime() < axBudget.deadline else { return [:] }
        return ["role": node.role ?? "", "identifier": node.identifier ?? "", "title": node.title ?? "",
         "description": node.label ?? "", "children": depth > 0 ? node.children.map { dump($0, depth: depth - 1) } : []]
    }

    func handle(_ request: [String: Any], _ client: Connection) throws -> [String: Any] {
        let op = request["op"] as? String ?? ""
        let key = (request["session"] as? String).flatMap { UUID(uuidString: $0) == nil ? nil : $0 }
        if op == "stop", let key { return stopRequest(key, client) }
        try client.alive()
        if op == "check" { return check() }
        try requireAccessibility()
        let app: NSRunningApplication
        if op == "open" {
            app = try openHiddenApp()
        } else if let running = runningApp() {
            app = running
        } else {
            throw BridgeFailure("APP_UNAVAILABLE", "Open Gemini App, sign in, then hide it.")
        }
        do {
            try requireHidden(app)
        } catch {
            session = nil
            throw error
        }
        let root = AXUIElementCreateApplication(app.processIdentifier)
        if op == "dump" { return ["tree": dump(try ui(app, root).window)] }
        guard let key else {
            throw BridgeFailure("BRIDGE_PROTOCOL", "Expected a logical session UUID.")
        }
        if op == "open" { return try open(key, request, app, root, client) }
        let state = try ui(app, root)
        guard owns(key, app, state) else { throw BridgeFailure("SESSION_LOST", "The App is no longer showing this conversation.") }
        if op == "select_model", let model = request["model"] as? String {
            let selected = try selectModel(model, app, root, client)
            remember(key, app, try ui(app, root))
            return ["model": selected]
        }
        if op == "deep_research", (request["prepare"] as? Bool) == true {
            try prepareResearch(app, root, client)
            remember(key, app, try ui(app, root))
            return [:]
        }
        if ["send", "deep_research"].contains(op), let text = request["text"] as? String, !text.isEmpty,
           let seconds = request["seconds"] as? Double, (1...86400).contains(seconds) {
            return try send(key, text, seconds, op == "deep_research", app, root, client)
        }
        throw BridgeFailure("BRIDGE_PROTOCOL", "Unknown operation or invalid parameters.")
    }
}

func serve(_ path: String) throws {
    umask(0o077)
    let pathBytes = Array(path.utf8)
    var address = sockaddr_un()
    guard !pathBytes.isEmpty, pathBytes.count < MemoryLayout.size(ofValue: address.sun_path) else {
        throw BridgeFailure("BIND_FAILED", "Unix socket path is too long or empty.")
    }
    let lock = open(path + ".server.lock", O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_RDWR, S_IRUSR | S_IWUSR)
    guard lock >= 0 else { throw BridgeFailure("BIND_FAILED", "Could not open the bridge lock.") }
    defer { close(lock) }
    guard flock(lock, LOCK_EX | LOCK_NB) == 0 else { throw BridgeFailure("BIND_FAILED", "A bridge already holds the lock.") }
    var fileInfo = stat()
    if lstat(path, &fileInfo) == 0 {
        guard fileInfo.st_mode & S_IFMT == S_IFSOCK, fileInfo.st_uid == getuid(), unlink(path) == 0 else {
            throw BridgeFailure("BIND_FAILED", "Refusing to replace a socket path that the bridge does not own.")
        }
    }
    let listener = socket(AF_UNIX, SOCK_STREAM, 0)
    guard listener >= 0 else { throw BridgeFailure("BIND_FAILED", "Could not create the Unix socket.") }
    defer { close(listener) }
    let length = socklen_t(MemoryLayout<sockaddr_un>.size)
    address.sun_len = UInt8(length)
    address.sun_family = sa_family_t(AF_UNIX)
    withUnsafeMutableBytes(of: &address.sun_path) { bytes in
        bytes.copyBytes(from: pathBytes)
    }
    let bound = withUnsafePointer(to: &address) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(listener, $0, length) }
    }
    guard bound == 0 else { throw BridgeFailure("BIND_FAILED", String(cString: strerror(errno))) }
    defer { unlink(path) }
    guard chmod(path, 0o600) == 0, listen(listener, 32) == 0 else {
        throw BridgeFailure("BIND_FAILED", "Could not make the bridge socket private or begin listening.")
    }

    let bridge = Bridge()
    AXUIElementSetMessagingTimeout(AXUIElementCreateSystemWide(), axTimeout)
    while true {
        let fd = accept(listener, nil, nil)
        if fd < 0 && errno == EINTR { continue }
        guard fd >= 0 else { throw BridgeFailure("ACCEPT_FAILED", String(cString: strerror(errno))) }
        defer { close(fd) }
        var uid: uid_t = 0
        var gid: gid_t = 0
        guard getpeereid(fd, &uid, &gid) == 0, uid == getuid() else { continue }
        var yes: Int32 = 1
        var ioTimeout = timeval(tv_sec: 2, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, socklen_t(MemoryLayout.size(ofValue: yes)))
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &ioTimeout, socklen_t(MemoryLayout.size(ofValue: ioTimeout)))
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &ioTimeout, socklen_t(MemoryLayout.size(ofValue: ioTimeout)))
        autoreleasepool {
            let connection = Connection(fd)
            do {
                if let request = try connection.readRequest() {
                    guard let deadline = request["deadline_unix"] as? Double, deadline.isFinite else {
                        throw BridgeFailure("BRIDGE_PROTOCOL", "Expected a request deadline.")
                    }
                    let seconds = min(86410, deadline - Date().timeIntervalSince1970)
                    let response = try axBudget.withDeadline(uptime() + seconds) {
                        axBudget.failures = 0
                        let result = try bridge.handle(request, connection)
                        if request["op"] as? String != "stop" { try axBudget.check() }
                        return result
                    }
                    try connection.emit(response.merging(["ok": true]) { _, value in value })
                }
            } catch let error as BridgeFailure {
                try? connection.emit(["ok": false, "code": error.code, "message": error.message])
            } catch {
                try? connection.emit(["ok": false, "code": "BRIDGE_ERROR", "message": error.localizedDescription])
            }
        }
    }
}

#if !GEMINI_APP_BRIDGE_TEST
do {
    guard CommandLine.arguments.count == 2 else {
        throw BridgeFailure("USAGE", "gemini-app-bridge SOCKET_PATH")
    }
    try serve(CommandLine.arguments[1])
} catch let error as BridgeFailure {
    FileHandle.standardError.write(Data("\(error.code): \(error.message)\n".utf8))
    exit(1)
} catch {
    FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
    exit(1)
}
#endif
