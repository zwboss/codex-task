import AppKit
import ApplicationServices
import Darwin

struct AskError: LocalizedError {
    let errorDescription: String?

    init(_ message: String) {
        errorDescription = message
    }
}

let bundleID = "com.google.GeminiMacOS"
let failedTurn = "chat.failedTurnErrorView"
let usage = """
用法：gemini-app-ask "问题"
      printf '%s' "问题" | gemini-app-ask
      gemini-app-ask --check-access
使用本机已登录的 Gemini App，在临时对话里提问，回答输出到 stdout。
"""

extension AXUIElement {
    func attribute<T>(_ name: String) -> T? {
        var result: CFTypeRef?
        guard AXUIElementCopyAttributeValue(self, name as CFString, &result) == .success else {
            return nil
        }
        return result as? T
    }

    var identifier: String? { attribute(kAXIdentifierAttribute) }
    var role: String? { attribute(kAXRoleAttribute) }
    var title: String? { attribute(kAXTitleAttribute) }
    var label: String? { attribute(kAXDescriptionAttribute) }
    var children: [AXUIElement] {
        attribute(kAXChildrenAttribute) ?? []
    }

    func descendants(depth: Int = 18) -> [AXUIElement] {
        guard depth > 0 else { return [self] }
        return [self] + children.flatMap { $0.descendants(depth: depth - 1) }
    }

    func press(_ failure: String) throws {
        guard AXUIElementPerformAction(self, kAXPressAction as CFString) == .success else {
            throw AskError(failure)
        }
    }
}

func waitFor<T>(seconds: TimeInterval, failure: String, _ check: () throws -> T?) throws -> T {
    let deadline = ProcessInfo.processInfo.systemUptime + seconds
    repeat {
        if let result = try check() { return result }
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.25))
    } while ProcessInfo.processInfo.systemUptime < deadline
    throw AskError(failure)
}

func openHiddenApp() throws -> NSRunningApplication {
    if let existing = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).first {
        return existing
    }
    guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) else {
        throw AskError("未找到 Gemini App。")
    }
    let options = NSWorkspace.OpenConfiguration()
    options.activates = false
    options.hides = true
    options.addsToRecentItems = false
    let outcome = NSLock()
    var result: Result<NSRunningApplication, Error>?
    NSWorkspace.shared.openApplication(at: url, configuration: options) { app, error in
        outcome.lock()
        defer { outcome.unlock() }
        if let app {
            result = .success(app)
        } else {
            result = .failure(error ?? AskError("Gemini App 未启动。"))
        }
    }
    let launch = try waitFor(seconds: 15, failure: "Gemini App 启动超时。") {
        outcome.lock()
        defer { outcome.unlock() }
        return result
    }
    return try launch.get()
}

func requireHidden(_ app: NSRunningApplication) throws {
    guard !app.isTerminated else { throw AskError("Gemini App 已退出。") }
    guard app.isHidden && !app.isActive else {
        throw AskError("Gemini 窗口当前可见。请在 Gemini 里按 ⌘H 隐藏窗口后再运行。")
    }
}

func temporaryInput(_ elements: [AXUIElement]) -> AXUIElement? {
    elements.first {
        $0.role == kAXTextAreaRole && [
            "通过临时对话提问", "Ask in a temporary chat", "Ask in a Temporary Chat"
        ].contains($0.label ?? "")
    }
}

func textValue(_ element: AXUIElement) -> String {
    let value: String? = element.attribute(kAXValueAttribute)
    return value ?? ""
}

func requireAccessibility() throws {
    guard AXIsProcessTrusted() else {
        throw AskError("需要在 macOS「隐私与安全性 → 辅助功能」授权运行此命令的应用。")
    }
}

func newTemporaryChat(_ window: AXUIElement, root: AXUIElement) throws {
    let elements = window.descendants()
    if let input = temporaryInput(elements), textValue(input).isEmpty,
       !elements.contains(where: { ["copy-button", "stop_button", failedTurn].contains($0.identifier ?? "") }) {
        return
    }
    guard let menu: AXUIElement = root.attribute(kAXMenuBarAttribute),
          let file = menu.children.first(where: {
              ["文件", "File"].contains($0.title ?? "") || ["文件", "File"].contains($0.label ?? "")
          }),
          let item = file.descendants(depth: 4).first(where: {
              ["发起新的临时对话", "New Temporary Chat", "Start a New Temporary Chat"].contains($0.title ?? "")
          }) else {
        throw AskError("找不到「发起新的临时对话」。请先在 Gemini 里打开一个空白临时对话并隐藏窗口。")
    }
    try item.press("无法打开新的临时对话。")
}

func currentWindow(_ root: AXUIElement) -> AXUIElement? {
    if let window: AXUIElement = root.attribute(kAXMainWindowAttribute) { return window }
    let windows: [AXUIElement] = root.attribute(kAXWindowsAttribute) ?? []
    return windows.count == 1 ? windows.first : nil
}

func ask(_ prompt: String) throws -> String {
    let lockPath = FileManager.default.temporaryDirectory.appendingPathComponent("gemini-app-ask.lock").path
    let lock = open(lockPath, O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_RDWR, S_IRUSR | S_IWUSR)
    guard lock >= 0 else { throw AskError("无法创建 Gemini 请求锁。") }
    defer { close(lock) }
    guard flock(lock, LOCK_EX | LOCK_NB) == 0 else {
        throw AskError("已有一个 gemini-app-ask 请求在运行。")
    }
    try requireAccessibility()
    let app = try openHiddenApp()
    let root = AXUIElementCreateApplication(app.processIdentifier)
    AXUIElementSetMessagingTimeout(root, 2)
    let window = try waitFor(seconds: 12, failure: "Gemini 没有可用的桌面窗口。") {
        currentWindow(root)
    }
    try requireHidden(app)
    guard !window.descendants().contains(where: { element in
        element.identifier == "stop_button" || (element.role == kAXTextAreaRole && !textValue(element).isEmpty)
    }) else { throw AskError("Gemini 正在回答或存在未发送的草稿。") }
    try newTemporaryChat(window, root: root)
    let input = try waitFor(seconds: 6, failure: "Gemini 未进入空白临时对话。") { () throws -> AXUIElement? in
        try requireHidden(app)
        guard let window = currentWindow(root) else { return nil }
        let elements = window.descendants()
        guard !elements.contains(where: { ["copy-button", failedTurn].contains($0.identifier ?? "") }) else {
            return nil
        }
        return temporaryInput(elements)
    }
    guard textValue(input).isEmpty,
          AXUIElementSetAttributeValue(input, kAXValueAttribute as CFString, prompt as CFString) == .success else {
        throw AskError("无法把问题写入临时对话。")
    }
    let send = try waitFor(seconds: 5, failure: "Gemini 未启用提交按钮。") { () throws -> AXUIElement? in
        try requireHidden(app)
        guard textValue(input) == prompt, let window = currentWindow(root) else { return nil }
        return window.descendants().first(where: { $0.identifier == "send_button" })
    }
    try requireHidden(app)
    try send.press("Gemini 未接受提交操作。")
    return try waitFor(seconds: 180, failure: "未读取到完整回答。请求可能已提交，请先检查 Gemini，再决定是否重试。") {
        () throws -> String? in
        try requireHidden(app)
        guard let window = currentWindow(root) else { return nil }
        let elements = window.descendants()
        if elements.contains(where: { $0.identifier == failedTurn }) {
            throw AskError("Gemini App 显示生成失败。")
        }
        guard temporaryInput(elements) != nil,
              !elements.contains(where: { $0.identifier == "stop_button" }),
              let reply = elements.last(where: { node in
                  node.role == kAXRowRole && node.descendants().contains(where: { $0.identifier == "copy-button" })
              }) else { return nil }
        let blocks = reply.descendants().filter { $0.role == kAXStaticTextRole }.map {
            let value = textValue($0)
            // Gemini exposes rendered code as attachment markers in AXValue.
            // AXDescription contains the Markdown before it was rendered.
            let raw = $0.label ?? ""
            let text = (value.isEmpty || value.contains("\u{FFFC}")) && !raw.isEmpty ? raw : value
            return text.trimmingCharacters(in: .whitespacesAndNewlines)
        }.filter { !$0.isEmpty }
        return blocks.isEmpty ? nil : blocks.joined(separator: "\n")
    }
}

do {
    let arguments = Array(CommandLine.arguments.dropFirst())
    if arguments == ["--help"] || arguments == ["-h"] {
        print(usage)
        exit(0)
    }
    if arguments == ["--check-access"] {
        try requireAccessibility()
        print("Gemini App 辅助功能权限已就绪。")
        exit(0)
    }
    let prompt: String
    if !arguments.isEmpty {
        prompt = arguments.joined(separator: " ")
    } else if isatty(STDIN_FILENO) == 0 {
        let data = FileHandle.standardInput.readDataToEndOfFile()
        guard let input = String(data: data, encoding: .utf8) else { throw AskError("请输入 UTF-8 文本。") }
        prompt = input
    } else {
        throw AskError(usage)
    }
    let trimmed = prompt.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { throw AskError("请输入问题。") }
    print(try ask(trimmed))
} catch {
    FileHandle.standardError.write(Data("gemini-app-ask: \(error.localizedDescription)\n".utf8))
    exit(1)
}
