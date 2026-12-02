// ScreenTool —— 屏幕层的窗口枚举 / 截图 / 点击（给混合方案用）
//
// 为什么不用 pyobjc：系统 python3 没有装 Quartz，而这个工具要长期稳定，
// 编译成一个静态二进制最省事（与 BrowserHost 同一套路）。
//
// 命令：
//   screens windows                     列出窗口（JSON）
//   screens perms                       权限状态（JSON）
//   screens shot  x y w h out.png       截一块区域（逻辑坐标）
//   screens click x y [--double] [--pid N]
//   screens move  x y
//
// 坐标一律用「逻辑点」（左上原点，与 CGWindowList / CGEvent 一致）。
// Retina 屏截图会得到 2 倍像素，Python 侧自己除。

import Cocoa
import CoreGraphics
import ApplicationServices

func emit(_ obj: [String: Any]) {
    guard let d = try? JSONSerialization.data(withJSONObject: obj, options: []),
          let s = String(data: d, encoding: .utf8) else {
        print("{\"ok\":false}")
        return
    }
    print(s)
    fflush(stdout)
}

func fail(_ msg: String) -> Never {
    emit(["ok": false, "error": msg])
    exit(1)
}

func num(_ s: String) -> Double {
    return Double(s) ?? 0
}

/// 真·「能不能往系统里发鼠标事件」。
///
/// AXIsProcessTrusted() 只查 TCC 记录，签名一变（每次重新打包）就出现假阴性：
/// 用户明明勾了，它还是返回 false。而 CGPreflightPostEventAccess() 问的是
/// 「事件能不能落地」——这才是点击能不能生效的硬标准。这两个 API 在
/// CoreGraphics 里没有公开头文件，只能 dlsym。
typealias BoolFn = @convention(c) () -> Bool

func _cgFn(_ name: String) -> BoolFn? {
    guard let h = dlopen("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics", RTLD_NOW),
          let p = dlsym(h, name) else { return nil }
    return unsafeBitCast(p, to: BoolFn.self)
}

func postEventAccess() -> Bool? {
    return _cgFn("CGPreflightPostEventAccess").map { $0() }
}

func requestPostEventAccess() -> Bool {
    return _cgFn("CGRequestPostEventAccess").map { $0() } ?? false
}

/// 真实能力测试：去读「另一个进程」的 AX 元素。
///
/// 读自己的元素永远成功（系统不拦），毫无意义；读别人的窗口列表如果返回
/// -25211 (apiDisabled) 就是没权限，能读到就是真·有权限 —— 这比
/// AXIsProcessTrusted() 的查询可靠，因为它走的是同一套受 TCC 管控的通道。
func axCapable(_ pid: pid_t?) -> (Bool, Int32) {
    guard let pid = pid, pid != getpid() else { return (false, -1) }
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 0.5)
    var v: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(app, kAXWindowsAttribute as CFString, &v)
    if err == .apiDisabled { return (false, err.rawValue) }
    return (true, err.rawValue)
}

/// 选一个「不是自己」的进程做探针：前台 App，前台是自己就退而求其次找微信/Finder
func probeTargetPid() -> pid_t? {
    let me = getpid()
    if let f = NSWorkspace.shared.frontmostApplication, f.processIdentifier != me {
        return f.processIdentifier
    }
    let cands = NSWorkspace.shared.runningApplications.filter {
        $0.processIdentifier != me && $0.activationPolicy == .regular
    }
    let pref = cands.first { ($0.localizedName ?? "").contains("微信") } ?? cands.first
    return pref?.processIdentifier
}

func permState() -> [String: Any] {
    let post = postEventAccess()
    let axApi = AXIsProcessTrusted()
    let (capable, errCode) = axCapable(probeTargetPid())
    var d: [String: Any] = [
        "screen": CGPreflightScreenCaptureAccess(),
        "ax_api": axApi,
        "ax_capable": capable,
        "ax_err": Int(errCode),
    ]
    if let p = post { d["post_access"] = p }
    // 三条通路任一条为真就算有：post（事件能不能落地）、AX 查询、真实能力测试。
    // 前两个都可能因为签名变化假阴性，能力测试才是「点得动」的证据。
    d["accessibility"] = (post ?? false) || axApi || capable
    return d
}

let argv = CommandLine.arguments
guard argv.count >= 2 else { fail("usage: screens <cmd> ...") }
let cmd = argv[1]

switch cmd {

case "perms":
    var d = permState()
    var scale: CGFloat = 1
    if let s = NSScreen.main { scale = s.backingScaleFactor }
    d["ok"] = true
    d["scale"] = Double(scale)
    d["main"] = NSScreen.main.map { ["w": Double($0.frame.width), "h": Double($0.frame.height)] } ?? [:]
    emit(d)

case "axprobe":
    // 诊断用：axprobe [pid]，不带 pid 就挑一个前台进程
    let pid: pid_t? = argv.count >= 3 ? Int32(argv[2]) : probeTargetPid()
    let (capable, errCode) = axCapable(pid)
    emit(["ok": true, "capable": capable, "err": Int(errCode),
          "pid": Int(pid ?? 0), "ax_api": AXIsProcessTrusted()])

case "windows":
    let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    guard let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] else {
        fail("CGWindowList 失败")
    }
    var out: [[String: Any]] = []
    for w in list {
        let owner = (w[kCGWindowOwnerName as String] as? String) ?? ""
        let pid = (w[kCGWindowOwnerPID as String] as? Int) ?? 0
        let name = (w[kCGWindowName as String] as? String) ?? ""
        let layer = (w[kCGWindowLayer as String] as? Int) ?? 0
        let wid = (w[kCGWindowNumber as String] as? Int) ?? 0
        guard let b = w[kCGWindowBounds as String] as? [String: Any] else { continue }
        let x = (b["X"] as? Double) ?? 0
        let y = (b["Y"] as? Double) ?? 0
        let ww = (b["Width"] as? Double) ?? 0
        let hh = (b["Height"] as? Double) ?? 0
        if ww < 40 || hh < 40 { continue }
        out.append(["owner": owner, "pid": pid, "name": name, "layer": layer,
                    "id": wid, "x": x, "y": y, "w": ww, "h": hh])
    }
    emit(["ok": true, "windows": out])

case "shot":
    guard argv.count >= 7 else { fail("usage: shot x y w h out.png") }
    let path = argv[6]
    let r = "\(Int(num(argv[2]))),\(Int(num(argv[3]))),\(Int(num(argv[4]))),\(Int(num(argv[5])))"
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    p.arguments = ["-x", "-R", r, path]
    try? p.run()
    p.waitUntilExit()
    if !FileManager.default.fileExists(atPath: path) { fail("截图失败（缺「屏幕录制」权限）") }
    let sz = (try? FileManager.default.attributesOfItem(atPath: path)[.size] as? Int) ?? 0
    emit(["ok": true, "path": path, "bytes": sz ?? 0, "rect": r])

case "shotwin":
    guard argv.count >= 4 else { fail("usage: shotwin winid out.png") }
    let path = argv[3]
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/usr/sbin/screencapture")
    p.arguments = ["-x", "-o", "-l", argv[2], path]
    try? p.run()
    p.waitUntilExit()
    if !FileManager.default.fileExists(atPath: path) { fail("窗口截图失败（缺「屏幕录制」权限或窗口不可截）") }
    emit(["ok": true, "path": path])

case "click":
    guard argv.count >= 4 else { fail("usage: click x y [--double] [--pid N]") }
    let p = CGPoint(x: num(argv[2]), y: num(argv[3]))
    let dbl = argv.contains("--double")
    var pid: pid_t? = nil
    if let i = argv.firstIndex(of: "--pid"), i + 1 < argv.count, let v = Int32(argv[i + 1]) {
        pid = v
    }
    CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: p, mouseButton: .left)?
        .post(tap: .cghidEventTap)
    usleep(12000)
    let down = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: p, mouseButton: .left)
    let up = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: p, mouseButton: .left)
    down?.setIntegerValueField(.mouseEventClickState, value: dbl ? 2 : 1)
    up?.setIntegerValueField(.mouseEventClickState, value: dbl ? 2 : 1)
    if let pid = pid {
        down?.postToPid(pid)
        usleep(40000)
        up?.postToPid(pid)
    } else {
        down?.post(tap: .cghidEventTap)
        usleep(40000)
        up?.post(tap: .cghidEventTap)
    }
    emit(["ok": true, "x": p.x, "y": p.y, "trusted": AXIsProcessTrusted()])

case "move":
    guard argv.count >= 4 else { fail("usage: move x y") }
    let p = CGPoint(x: num(argv[2]), y: num(argv[3]))
    CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: p, mouseButton: .left)?
        .post(tap: .cghidEventTap)
    emit(["ok": true])

case "request":
    // 触发系统的权限弹窗，把本程序加进「屏幕录制 / 辅助功能」列表。
    // 只查询不会进列表，必须调 request 系列 API 才会出现条目。
    // 用法: request [screen|ax|all]
    let which = argv.count >= 3 ? argv[2] : "all"
    var cur = permState()
    if (which == "all" || which == "screen") && !(cur["screen"] as? Bool ?? false) {
        _ = CGRequestScreenCaptureAccess()
    }
    if (which == "all" || which == "ax") && !(cur["accessibility"] as? Bool ?? false) {
        // 先走 CGRequestPostEventAccess（和辅助功能开关是同一个 TCC 项），
        // 再补 AXIsProcessTrustedWithOptions 弹窗，确保列表里出现条目。
        _ = requestPostEventAccess()
        let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        _ = AXIsProcessTrustedWithOptions([key: true] as CFDictionary)
    }
    cur = permState()
    cur["ok"] = true
    emit(cur)

case "pick":
    let h = NSScreen.main?.frame.height ?? 0
    // 关键：先等按键彻底松开再开始等。
    // 上一次点击如果还按着（手指/鼠标没抬起来，或进程起得比抬手快），旧位置会被
    // 当成一次全新的点击 → 两次标定拿到同一个坐标（ax=ay=0），整套映射就废了。
    let releaseBy = Date().addingTimeInterval(3)
    while Date() < releaseBy {
        if !CGEventSource.buttonState(.combinedSessionState, button: .left) { break }
        usleep(10000)
    }
    var wasDown = false
    let deadline = Date().addingTimeInterval(120)
    while Date() < deadline {
        let down = CGEventSource.buttonState(.combinedSessionState, button: .left)
        if down && !wasDown {
            let loc = NSEvent.mouseLocation
            emit(["ok": true, "x": Double(loc.x), "y": Double(h - loc.y)])
            exit(0)
        }
        wasDown = down
        usleep(12000)
    }
    fail("等待点击超时")

case "axhit":
    // axhit x y  → 这个屏幕点上是什么元素（role / title / value）
    guard argv.count >= 4 else { fail("usage: axhit x y") }
    let px = num(argv[2]), py = num(argv[3])
    let sys = AXUIElementCreateSystemWide()
    AXUIElementSetMessagingTimeout(sys, 1.0)
    var el: AXUIElement?
    let e = AXUIElementCopyElementAtPosition(sys, Float(px), Float(py), &el)
    guard e == .success, let hit = el else { fail("hit-test 失败 err=\(e.rawValue)") }
    func attr(_ name: String) -> String {
        var v: CFTypeRef?
        if AXUIElementCopyAttributeValue(hit, name as CFString, &v) == .success, let s = v {
            return "\(s)"
        }
        return ""
    }
    emit(["ok": true, "role": attr(kAXRoleAttribute), "subrole": attr(kAXSubroleAttribute),
          "title": attr(kAXTitleAttribute), "desc": attr(kAXDescriptionAttribute),
          "value": attr(kAXValueAttribute), "help": attr(kAXHelpAttribute)])

case "axtree":
    // axtree pid [depth] [maxnodes] → 导出 AX 树（找网页里的座位号用）
    guard argv.count >= 3, let pid = Int32(argv[2]) else { fail("usage: axtree pid [depth] [maxNodes]") }
    let maxDepth = argv.count >= 4 ? (Int(argv[3]) ?? 6) : 6
    let maxNodes = argv.count >= 5 ? (Int(argv[4]) ?? 1500) : 1500
    let app = AXUIElementCreateApplication(pid)
    AXUIElementSetMessagingTimeout(app, 1.5)
    var out: [[String: Any]] = []
    func walk(_ el: AXUIElement, _ depth: Int) {
        if out.count >= maxNodes || depth > maxDepth { return }
        func str(_ name: String) -> String {
            var v: CFTypeRef?
            if AXUIElementCopyAttributeValue(el, name as CFString, &v) == .success, let s = v {
                return "\(s)"
            }
            return ""
        }
        var frame: [String: Any] = [:]
        var posV: CFTypeRef?, sizeV: CFTypeRef?
        if AXUIElementCopyAttributeValue(el, kAXPositionAttribute as CFString, &posV) == .success,
           AXUIElementCopyAttributeValue(el, kAXSizeAttribute as CFString, &sizeV) == .success {
            var p = CGPoint.zero, s = CGSize.zero
            if let pv = posV { AXValueGetValue(pv as! AXValue, .cgPoint, &p) }
            if let sv = sizeV { AXValueGetValue(sv as! AXValue, .cgSize, &s) }
            frame = ["x": Double(p.x), "y": Double(p.y), "w": Double(s.width), "h": Double(s.height)]
        }
        let role = str(kAXRoleAttribute)
        let title = str(kAXTitleAttribute)
        let value = str(kAXValueAttribute)
        let desc = str(kAXDescriptionAttribute)
        if !(title.isEmpty && value.isEmpty && desc.isEmpty && frame.isEmpty) {
            var n: [String: Any] = ["d": depth, "role": role]
            if !title.isEmpty { n["title"] = title }
            if !value.isEmpty { n["value"] = value }
            if !desc.isEmpty { n["desc"] = desc }
            if !frame.isEmpty { n["f"] = frame }
            out.append(n)
        }
        var kids: CFTypeRef?
        if AXUIElementCopyAttributeValue(el, kAXChildrenAttribute as CFString, &kids) == .success,
           let arr = kids as? [AXUIElement] {
            for k in arr.prefix(400) { walk(k, depth + 1) }
        }
    }
    walk(app, 0)
    emit(["ok": true, "count": out.count, "nodes": out])

case "topmost":
    // topmost x y → 该点最上面的普通窗口（诊断遮挡）
    guard argv.count >= 4 else { fail("usage: topmost x y") }
    let tx = num(argv[2]), ty = num(argv[3])
    let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
    if let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] {
        for w in list {
            let layer = (w[kCGWindowLayer as String] as? Int) ?? 0
            if layer != 0 { continue }
            guard let b = w[kCGWindowBounds as String] as? [String: Any] else { continue }
            let x = (b["X"] as? Double) ?? 0, y = (b["Y"] as? Double) ?? 0
            let ww = (b["Width"] as? Double) ?? 0, hh = (b["Height"] as? Double) ?? 0
            if ww < 40 || hh < 40 { continue }
            if tx >= x && tx <= x + ww && ty >= y && ty <= y + hh {
                emit(["ok": true, "owner": (w[kCGWindowOwnerName as String] as? String) ?? "",
                      "name": (w[kCGWindowName as String] as? String) ?? "",
                      "id": (w[kCGWindowNumber as String] as? Int) ?? 0,
                      "pid": (w[kCGWindowOwnerPID as String] as? Int) ?? 0])
                exit(0)
            }
        }
    }
    emit(["ok": true, "owner": "", "name": "", "id": 0, "pid": 0])

case "hideown":
    // 临时把本程序（图书馆抢座）藏起来，好让微信窗口露到最前面
    if let app = NSWorkspace.shared.runningApplications.first(where: {
        $0.bundleIdentifier == "com.vic.tigrabnext" }) {
        app.hide()
        usleep(120000)
        emit(["ok": true, "pid": Int(app.processIdentifier)])
    } else {
        fail("没找到本程序")
    }

case "showown":
    if let app = NSWorkspace.shared.runningApplications.first(where: {
        $0.bundleIdentifier == "com.vic.tigrabnext" }) {
        app.unhide()
        app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
        emit(["ok": true])
    } else {
        fail("没找到本程序")
    }

case "raisewin":
    // raisewin pid windowId —— 精确把某一个窗口提到最前（activate 只能抬应用的主窗口）
    guard argv.count >= 4, let rpid = Int32(argv[2]), let rwid = Int(argv[3]) else {
        fail("usage: raisewin pid winid")
    }
    var bx = 0.0, by = 0.0, bw = 0.0, bh = 0.0
    if let list = CGWindowListCopyWindowInfo([.optionAll, .excludeDesktopElements],
                                             kCGNullWindowID) as? [[String: Any]] {
        for w in list where (w[kCGWindowNumber as String] as? Int) == rwid {
            if let b = w[kCGWindowBounds as String] as? [String: Any] {
                bx = (b["X"] as? Double) ?? 0
                by = (b["Y"] as? Double) ?? 0
                bw = (b["Width"] as? Double) ?? 0
                bh = (b["Height"] as? Double) ?? 0
            }
            break
        }
    }
    if bw <= 0 { fail("找不到窗口 \(rwid)") }
    let rapp = AXUIElementCreateApplication(rpid)
    AXUIElementSetMessagingTimeout(rapp, 1.0)
    var winsRef: CFTypeRef?
    guard AXUIElementCopyAttributeValue(rapp, kAXWindowsAttribute as CFString, &winsRef) == .success,
          let axWins = winsRef as? [AXUIElement] else {
        fail("读不到 \(rpid) 的窗口列表")
    }
    for w in axWins {
        var pv: CFTypeRef?, sv: CFTypeRef?
        guard AXUIElementCopyAttributeValue(w, kAXPositionAttribute as CFString, &pv) == .success,
              AXUIElementCopyAttributeValue(w, kAXSizeAttribute as CFString, &sv) == .success,
              let pvv = pv, let svv = sv else { continue }
        var p = CGPoint.zero, s = CGSize.zero
        AXValueGetValue(pvv as! AXValue, .cgPoint, &p)
        AXValueGetValue(svv as! AXValue, .cgSize, &s)
        // AX 用的就是逻辑点（和 CGWindowBounds 同一套坐标），不要再除缩放比
        let px = Double(p.x), py = Double(p.y)
        let pw = Double(s.width), ph = Double(s.height)
        if abs(px - bx) < 3 && abs(py - by) < 3 && abs(pw - bw) < 3 && abs(ph - bh) < 3 {
            AXUIElementPerformAction(w, kAXRaiseAction as CFString)
            AXUIElementSetAttributeValue(w, kAXMainAttribute as CFString, kCFBooleanTrue)
            emit(["ok": true, "matched": true])
            exit(0)
        }
    }
    fail("没找到与 id \(rwid) 对应的 AX 窗口")

case "activate":
    guard argv.count >= 3, let pid = Int32(argv[2]) else { fail("usage: activate pid") }
    if let app = NSRunningApplication(processIdentifier: pid) {
        // 新版 macOS 上 activate(options: []) 基本是空操作，必须给全选项才会真的提到前面
        app.activate(options: [.activateAllWindows, .activateIgnoringOtherApps])
        usleep(80000)
        emit(["ok": true, "active": app.isActive])
    } else {
        fail("找不到进程 \(pid)")
    }

default:
    fail("unknown cmd: \(cmd)")
}
