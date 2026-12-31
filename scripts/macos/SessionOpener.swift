import AppKit
import ApplicationServices
import SQLite3

// Handle one local conversation, never a command, a prompt or a caller-supplied URL.
private let prefix = "dcp-session://antigravity/"
private let bundleID = "com.google.antigravity"

func conversationID(_ url: String) -> String? {
    guard url.hasPrefix(prefix),
          let uuid = UUID(uuidString: String(url.dropFirst(prefix.count))),
          url == prefix + uuid.uuidString.lowercased() else { return nil }
    return uuid.uuidString.lowercased()
}

func matchesConversation(_ link: URL, in document: URL, id: String) -> Bool {
    guard document.scheme == "http", document.host == "127.0.0.1",
          let port = document.port, port > 0 else { return false }
    return link.absoluteString == "http://127.0.0.1:\(port)/c/\(id)"
}

// Only needed for manual lookup when the app cannot expose a sidebar link.
func localTitle(_ id: String) -> String? {
    let file = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent(".gemini/antigravity/conversation_summaries.db")
    var db: OpaquePointer?
    defer { sqlite3_close(db) }
    guard sqlite3_open_v2(file.path, &db, SQLITE_OPEN_READONLY, nil) == SQLITE_OK else { return nil }
    var statement: OpaquePointer?
    defer { sqlite3_finalize(statement) }
    let query = "SELECT title FROM conversation_summaries WHERE conversation_id = ? LIMIT 1"
    guard sqlite3_prepare_v2(db, query, -1, &statement, nil) == SQLITE_OK else { return nil }
    return id.withCString { rawID in
        guard sqlite3_bind_text(statement, 1, rawID, -1, nil) == SQLITE_OK,
              sqlite3_step(statement) == SQLITE_ROW, let text = sqlite3_column_text(statement, 0)
        else { return nil }
        let title = String(cString: text).trimmingCharacters(in: .whitespacesAndNewlines)
        return title.isEmpty ? nil : title
    }
}

private func attribute<T>(_ element: AXUIElement, _ key: String) -> T? {
    var value: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, key as CFString, &value) == .success else { return nil }
    return value as? T
}

// Search the app's own navigation only. Do not click links in the transcript,
// type into a composer, match on a non-unique title or change archive state.
private func selectConversation(_ pid: pid_t, id: String) -> Bool {
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 0.4)
    AXUIElementSetAttributeValue(app, "AXManualAccessibility" as CFString, kCFBooleanTrue)
    guard let window: AXUIElement = attribute(app, kAXFocusedWindowAttribute) else { return false }
    let deadline = ProcessInfo.processInfo.systemUptime + 1.2
    var queue: [(AXUIElement, URL?, Bool)] = [(window, nil, false)]
    var index = 0
    while index < queue.count && ProcessInfo.processInfo.systemUptime < deadline {
        let (element, page, inSidebar) = queue[index]
        index += 1
        let role: String? = attribute(element, kAXRoleAttribute)
        var document = page
        if role == "AXWebArea" {
            if page != nil { continue }
            guard let url: URL = attribute(element, kAXURLAttribute),
                  url.host == "127.0.0.1", url.scheme == "http", url.port != nil else { continue }
            if url.path == "/c/\(id)" { return true }
            document = url
        }
        let label: String? = inSidebar ? nil :
            (attribute(element, kAXDescriptionAttribute) ?? attribute(element, kAXTitleAttribute))
        if label == "Conversation turns" || label == "Conversation Log" { continue }
        let sidebar = inSidebar || (role == "AXGroup" && ["Sidebar", "侧边栏"].contains(label ?? ""))
        if role == "AXLink" {
            if sidebar, let document, let link: URL = attribute(element, kAXURLAttribute),
               matchesConversation(link, in: document, id: id) {
                return AXUIElementPerformAction(element, kAXPressAction as CFString) == .success
            }
            continue
        }
        if let children: [AXUIElement] = attribute(element, kAXChildrenAttribute) {
            queue += children.prefix(700 - queue.count).map { ($0, document, sidebar) }
        }
    }
    return false
}

private func locateManually(_ id: String, permission: Bool) {
    let title = localTitle(id)
    let alert = NSAlert()
    alert.messageText = title ?? "在本机查找 Antigravity 会话"
    let hint = permission
        ? "要直接打开侧栏中的会话，请在“隐私与安全性 → 辅助功能”中允许 DCP Session Opener，然后重新点击看板链接。"
        : (title == nil ? "未找到本机会话。请检查会话所在的设备和用户。" :
            "未找到可直接打开的侧栏链接。请在 Antigravity 中搜索会话标题。")
    alert.informativeText = "\(hint)\n\n会话 ID  \(id)"
    alert.addButton(withTitle: title == nil ? "复制会话 ID" : "复制标题")
    alert.addButton(withTitle: "取消")
    if permission { alert.addButton(withTitle: "设置辅助功能…") }
    NSApp.activate(ignoringOtherApps: true)
    switch alert.runModal() {
    case .alertFirstButtonReturn:
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(title ?? id, forType: .string)
        NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).first?.activate()
    case .alertThirdButtonReturn:
        let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        _ = AXIsProcessTrustedWithOptions([key: true] as CFDictionary)
    default: break
    }
}

private final class Opener: NSObject, NSApplicationDelegate {
    private var handling = false
    func applicationDidFinishLaunching(_ notification: Notification) {
        if !handling { NSApp.terminate(nil) }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard !handling, urls.count == 1, let id = conversationID(urls[0].absoluteString) else { return }
        handling = true
        guard let app = NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundleID) else {
            locateManually(id, permission: false)
            application.terminate(nil)
            return
        }
        NSWorkspace.shared.openApplication(at: app, configuration: .init()) { running, _ in
            DispatchQueue.main.async {
                defer { application.terminate(nil) }
                let trusted = AXIsProcessTrusted()
                if trusted, let running, running.bundleIdentifier == bundleID {
                    for _ in 0..<4 {
                        if selectConversation(running.processIdentifier, id: id) { return }
                        Thread.sleep(forTimeInterval: 0.25)
                    }
                }
                locateManually(id, permission: !trusted)
            }
        }
    }
}

#if !TESTING
@main
struct Main {
    static func main() {
        let opener = Opener()
        let app = NSApplication.shared
        app.delegate = opener
        withExtendedLifetime(opener) { app.run() }
    }
}
#endif
