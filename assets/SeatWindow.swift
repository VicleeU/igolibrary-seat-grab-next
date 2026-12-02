import Cocoa
import WebKit

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    let bundle = Bundle.main
    let port = ProcessInfo.processInfo.environment["TIGRAB_PORT"] ?? "__PORT__"
    let win = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1160, height: 800),
                       styleMask: [.titled, .closable, .miniaturizable, .resizable],
                       backing: .buffered, defer: false)
    let web = WKWebView(frame: .zero)
    var attempts = 0
    var timer: Timer?

    func applicationDidFinishLaunching(_ note: Notification) {
        NSApp.setActivationPolicy(.regular)
        if let res = bundle.resourceURL,
           let icon = NSImage(contentsOfFile: res.appendingPathComponent("icon.icns").path) {
            NSApp.applicationIconImage = icon
        }
        win.title = "图书馆抢座plus V__VER__"
        win.minSize = NSSize(width: 760, height: 560)
        win.center()
        win.setFrameAutosaveName("TigrabMainWindow")
        web.navigationDelegate = self
        web.uiDelegate = self
        win.contentView = web
        win.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        startKeeper()
        tryLoad()
        beat()
        startWatchdog()
    }

    // MARK: - 退出时清理临时文件（截图等）
    // 注：applicationShouldTerminateAfterLastWindowClosed 在文件末尾已声明为 true，
    // 关窗口即退出，会走到下面的 applicationWillTerminate。
    func applicationWillTerminate(_ note: Notification) {
        try? FileManager.default.removeItem(atPath: "/tmp/.tigrab_next_alive")
        cleanupTemp()
    }

    func cleanupTemp() {
        // 先让服务端清（它知道自己写过哪些文件）
        if let u = URL(string: "http://127.0.0.1:\(port)/api/cleanup") {
            var req = URLRequest(url: u)
            req.httpMethod = "POST"
            req.timeoutInterval = 1.0
            let sem = DispatchSemaphore(value: 0)
            URLSession.shared.dataTask(with: req) { _, _, _ in sem.signal() }.resume()
            _ = sem.wait(timeout: .now() + 1.2)
        }
        // 兜底：服务端没起来/没响应时直接删
        let fm = FileManager.default
        let dir = URL(fileURLWithPath: "/tmp")
        let heads = ["wx_", "tigrab_cal", "tigrab_shot_", "seatvision_shot"]
        if let items = try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil) {
            for f in items where f.pathExtension == "png"
                && heads.contains(where: { f.lastPathComponent.hasPrefix($0) }) {
                try? fm.removeItem(at: f)
            }
        }
    }

    func startKeeper() {
        guard let exeDir = bundle.executableURL?.deletingLastPathComponent() else { return }
        let keeper = exeDir.appendingPathComponent("tigrab").path
        guard FileManager.default.fileExists(atPath: keeper) else { return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: keeper)
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try? p.run()
    }

    func diskStamp() -> Int {
        guard let res = bundle.resourceURL else { return 0 }
        let p = res.appendingPathComponent("app/webui.py").path
        if let a = try? FileManager.default.attributesOfItem(atPath: p),
           let d = a[.modificationDate] as? Date {
            return Int(d.timeIntervalSince1970)
        }
        return 0
    }

    func serverBuild(_ done: @escaping (Int) -> Void) {
        guard let u = URL(string: "http://127.0.0.1:\(port)/api/build") else { done(0); return }
        var req = URLRequest(url: u)
        req.timeoutInterval = 1.5
        req.cachePolicy = .reloadIgnoringLocalCacheData
        URLSession.shared.dataTask(with: req) { data, _, _ in
            var v = 0
            if let d = data, let o = (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] {
                v = (o["build"] as? Int) ?? 0
            }
            DispatchQueue.main.async { done(v) }
        }.resume()
    }

    func runKeeper() {
        guard let exeDir = bundle.executableURL?.deletingLastPathComponent() else { return }
        let keeper = exeDir.appendingPathComponent("tigrab").path
        guard FileManager.default.fileExists(atPath: keeper) else { return }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: keeper)
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try? p.run()
    }

    /// 心跳：让后台服务知道「外壳还在」。强退后文件不再更新，服务端会自行清理临时图。
    func beat() {
        let path = "/tmp/.tigrab_next_alive"
        if !FileManager.default.fileExists(atPath: path) {
            FileManager.default.createFile(atPath: path, contents: Data())
        }
        try? FileManager.default.setAttributes([.modificationDate: Date()], ofItemAtPath: path)
    }

    func startWatchdog() {
        Timer.scheduledTimer(withTimeInterval: 10.0, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            self.beat()
            let want = self.diskStamp()
            if want == 0 { return }
            self.serverBuild { got in
                if got != 0 && got != want {
                    self.runKeeper()
                    DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) { self.web.reload() }
                }
            }
        }
    }

    func tryLoad() {
        let want = diskStamp()
        serverBuild { got in
            if got == 0 || (want != 0 && got != want) {
                self.attempts += 1
                if self.attempts > 240 { NSApp.terminate(nil); return }
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { [weak self] in self?.tryLoad() }
                return
            }
            self.attempts = 0
            guard let u = URL(string: "http://127.0.0.1:\(self.port)/") else { return }
            self.web.load(URLRequest(url: u))
        }
    }

    func webView(_ v: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) { retry() }
    func webView(_ v: WKWebView, didFail n: WKNavigation!, withError e: Error) { retry() }
    func retry() {
        attempts += 1
        if attempts > 240 { NSApp.terminate(nil); return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [weak self] in self?.tryLoad() }
    }

    func webView(_ v: WKWebView, didFinish n: WKNavigation!) { attempts = 0 }

    func webView(_ v: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard action.navigationType == .linkActivated, let u = action.request.url,
              let host = u.host, host != "127.0.0.1" else {
            decisionHandler(.allow)
            return
        }
        NSWorkspace.shared.open(u)
        decisionHandler(.cancel)
    }

    // MARK: - WKUIDelegate (JS confirm/alert 原生对话框)
    func webView(_ v: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let a = NSAlert()
        a.messageText = "图书馆抢座plus"
        a.informativeText = message
        a.addButton(withTitle: "确定")
        a.addButton(withTitle: "取消")
        a.beginSheetModal(for: win) { resp in
            completionHandler(resp == .alertFirstButtonReturn)
        }
    }

    func webView(_ v: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let a = NSAlert()
        a.messageText = "图书馆抢座plus"
        a.informativeText = message
        a.addButton(withTitle: "好")
        a.beginSheetModal(for: win) { _ in completionHandler() }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ s: NSApplication) -> Bool { true }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
