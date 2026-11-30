// ios_capture.swift — хелпер Takeone для macOS.
// Показывает экран iPhone/iPad, подключённого по USB, и пишет его в .mov
// с настоящей паузой (AVCaptureMovieFileOutput.pauseRecording/resumeRecording).
//
//   ios_capture --list              -> строки "uniqueID<TAB>имя"
//   ios_capture --device <uniqueID> -> окно трансляции; команды в stdin:
//        start <путь.mov> | pause | resume | stop | quit
//   Ответы в stdout: ready | started | paused | resumed | stopped | error <текст>
//   show — показать окно (развернуть, если свёрнуто), ответа нет.
//   state <вид> <0|1> <надпись> — как показать кнопки записи (вид: idle|recording|paused|saving), ответа нет.
//   Сам по себе пишет: close_request — нажали красную кнопку окна; ui record|pause|stop — нажали кнопку
//   записи в окне (решает Takeone); noframes / frames — картинки с iPhone нет / снова есть.

import AppKit
import AVFoundation
import CoreMediaIO
import CoreMedia

func reply(_ s: String) {
    print(s)
    fflush(stdout)
}

// Разрешаем «экранные» устройства (iPhone/iPad по USB) — как это делает QuickTime.
func enableScreenCaptureDevices() {
    var prop = CMIOObjectPropertyAddress(
        mSelector: CMIOObjectPropertySelector(kCMIOHardwarePropertyAllowScreenCaptureDevices),
        mScope: CMIOObjectPropertyScope(kCMIOObjectPropertyScopeGlobal),
        mElement: CMIOObjectPropertyElement(0))
    var allow: UInt32 = 1
    CMIOObjectSetPropertyData(CMIOObjectID(kCMIOObjectSystemObject), &prop, 0, nil,
                              UInt32(MemoryLayout<UInt32>.size), &allow)
}

func screenDevices() -> [AVCaptureDevice] {
    let types: [AVCaptureDevice.DeviceType]
    if #available(macOS 14.0, *) {
        types = [.external]
    } else {
        types = [.externalUnknown]
    }
    return AVCaptureDevice.DiscoverySession(deviceTypes: types, mediaType: .muxed,
                                            position: .unspecified).devices
}

func waitForDevices(seconds: Double) -> [AVCaptureDevice] {
    let end = Date().addingTimeInterval(seconds)
    var devs = screenDevices()
    while devs.isEmpty && Date() < end {
        RunLoop.current.run(until: Date().addingTimeInterval(0.2))
        devs = screenDevices()
    }
    // даём шанс появиться остальным устройствам
    RunLoop.current.run(until: Date().addingTimeInterval(0.5))
    return screenDevices()
}

func ensureCameraAccess() -> Bool {
    switch AVCaptureDevice.authorizationStatus(for: .video) {
    case .authorized:
        return true
    case .notDetermined:
        let sem = DispatchSemaphore(value: 0)
        var granted = false
        AVCaptureDevice.requestAccess(for: .video) { ok in
            granted = ok
            sem.signal()
        }
        sem.wait()
        return granted
    default:
        return false
    }
}

final class Recorder: NSObject, AVCaptureFileOutputRecordingDelegate, NSWindowDelegate,
                      AVCaptureVideoDataOutputSampleBufferDelegate {
    let session = AVCaptureSession()
    let output = AVCaptureMovieFileOutput()
    let frames = AVCaptureVideoDataOutput()          // только чтобы знать, идёт ли картинка
    let frameQueue = DispatchQueue(label: "takeone.frames")
    let lock = NSLock()
    var gotFrame = false
    var watchFrames = false
    var noFramesShown = false
    let opened = Date()
    var window: NSWindow!
    var recButton: NSButton!
    var pauseButton: NSButton!
    var stopButton: NSButton!
    var overlay: NSTextField!

    init(device: AVCaptureDevice) throws {
        super.init()
        let input = try AVCaptureDeviceInput(device: device)
        session.beginConfiguration()
        if session.canAddInput(input) { session.addInput(input) }
        if session.canAddOutput(output) { session.addOutput(output) }
        frames.alwaysDiscardsLateVideoFrames = true
        frames.setSampleBufferDelegate(self, queue: frameQueue)
        if session.canAddOutput(frames) {
            session.addOutput(frames)
            watchFrames = true
        }
        session.commitConfiguration()

        let preview = AVCaptureVideoPreviewLayer(session: session)
        preview.videoGravity = .resizeAspect
        preview.backgroundColor = NSColor.black.cgColor

        // Одно окно: сверху кнопки записи (как у окон Android в Takeone), под ними экран iPhone
        let barH: CGFloat = 46
        window = NSWindow(contentRect: NSRect(x: 200, y: 120, width: 420, height: 860 + barH),
                          styleMask: [.titled, .closable, .resizable, .miniaturizable],
                          backing: .buffered, defer: false)
        window.title = "Takeone — \(device.localizedName)"
        window.isReleasedWhenClosed = false
        window.delegate = self
        window.appearance = NSAppearance(named: .darkAqua)
        let root = NSView(frame: window.contentView!.bounds)
        root.wantsLayer = true
        root.layer?.backgroundColor = NSColor(calibratedWhite: 0.09, alpha: 1).cgColor
        let W = root.bounds.width, H = root.bounds.height

        let bar = NSView(frame: NSRect(x: 0, y: H - barH, width: W, height: barH))
        bar.autoresizingMask = [.width, .minYMargin]
        recButton = makeButton("● Запись", #selector(recTapped), x: 10, w: 140, in: bar)
        pauseButton = makeButton("Пауза", #selector(pauseTapped), x: 156, w: 112, in: bar)
        stopButton = makeButton("Стоп", #selector(stopTapped), x: 274, w: 84, in: bar)
        pauseButton.isEnabled = false
        stopButton.isEnabled = false
        root.addSubview(bar)

        let pv = NSView(frame: NSRect(x: 0, y: 0, width: W, height: H - barH))
        pv.autoresizingMask = [.width, .height]
        pv.layer = preview
        pv.wantsLayer = true
        root.addSubview(pv)

        overlay = NSTextField(wrappingLabelWithString: "")
        overlay.alignment = .center
        overlay.textColor = .white
        overlay.font = NSFont.systemFont(ofSize: 15, weight: .medium)
        overlay.frame = NSRect(x: 24, y: (H - barH) / 2 - 100, width: W - 48, height: 200)
        overlay.autoresizingMask = [.width, .minYMargin, .maxYMargin]
        overlay.isHidden = true
        root.addSubview(overlay)

        window.contentView = root
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        session.startRunning()
        Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            self?.watchdog()
        }
    }

    func makeButton(_ title: String, _ action: Selector, x: CGFloat, w: CGFloat, in bar: NSView) -> NSButton {
        let b = NSButton(title: title, target: self, action: action)
        b.bezelStyle = .rounded
        b.frame = NSRect(x: x, y: 8, width: w, height: 30)
        bar.addSubview(b)
        return b
    }

    // Кнопки в окне: решает Takeone (общая запись нескольких телефонов или только этот)
    @objc func recTapped() { reply("ui record") }
    @objc func pauseTapped() { reply("ui pause") }
    @objc func stopTapped() { reply("ui stop") }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        lock.lock()
        gotFrame = true
        lock.unlock()
    }

    // Картинка так и не пришла за 4 с — подсказать, что сделать (обычно iPhone заблокирован)
    func watchdog() {
        guard watchFrames else { return }
        lock.lock()
        let got = gotFrame
        lock.unlock()
        let silent = !got && Date().timeIntervalSince(opened) > 4
        if silent && !noFramesShown {
            noFramesShown = true
            overlay.stringValue = "Нет изображения с iPhone\n\nРазблокируйте iPhone и не давайте экрану погаснуть.\n"
                + "На вопрос «Доверять этому компьютеру?» ответьте «Доверять».\n\n"
                + "Не помогло — выньте кабель, вставьте снова и откройте трансляцию заново."
            overlay.isHidden = false
            reply("noframes")
        } else if got && noFramesShown {
            noFramesShown = false
            overlay.isHidden = true
            reply("frames")
        }
    }

    // Красная кнопка: окно не закрываем сами — Takeone остановит запись (если идёт) и завершит хелпер.
    func windowShouldClose(_ sender: NSWindow) -> Bool {
        reply("close_request")
        return false
    }

    func handle(_ line: String) {
        let parts = line.split(separator: " ", maxSplits: 1).map(String.init)
        switch parts.first ?? "" {
        case "start":
            guard parts.count == 2 else { reply("error не указан путь"); return }
            let url = URL(fileURLWithPath: parts[1])
            try? FileManager.default.removeItem(at: url)
            output.startRecording(to: url, recordingDelegate: self)
        case "pause":
            if output.isRecording { output.pauseRecording() }
            reply("paused")
        case "resume":
            if output.isRecording { output.resumeRecording() }
            reply("resumed")
        case "stop":
            if output.isRecording { output.stopRecording() } else { reply("stopped") }
        case "state":  // как показать кнопки записи (без ответа)
            let p = line.split(separator: " ", maxSplits: 3).map(String.init)
            guard p.count >= 3 else { return }
            let kind = p[1]
            let active = kind == "recording" || kind == "paused"
            recButton.title = p.count > 3 ? p[3] : "● Запись"
            recButton.isEnabled = p[2] == "1"
            pauseButton.title = kind == "paused" ? "Продолжить" : "Пауза"
            pauseButton.isEnabled = active
            stopButton.isEnabled = active
        case "show":  // вернуть свёрнутое окно (без ответа)
            if window.isMiniaturized { window.deminiaturize(nil) }
            window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        case "quit":
            if output.isRecording { output.stopRecording() }
            session.stopRunning()
            exit(0)
        default:
            reply("error неизвестная команда: \(line)")
        }
    }

    func fileOutput(_ output: AVCaptureFileOutput, didStartRecordingTo fileURL: URL,
                    from connections: [AVCaptureConnection]) {
        reply("started")
    }

    func fileOutput(_ output: AVCaptureFileOutput, didFinishRecordingTo outputFileURL: URL,
                    from connections: [AVCaptureConnection], error: Error?) {
        if let e = error as NSError?,
           (e.userInfo[AVErrorRecordingSuccessfullyFinishedKey] as? Bool) != true,
           !FileManager.default.fileExists(atPath: outputFileURL.path) {
            reply("error запись не сохранилась: \(e.localizedDescription)")
            return
        }
        reply("stopped")
    }
}

// ------------------------------------------------------------------ main
let args = CommandLine.arguments
enableScreenCaptureDevices()

if args.contains("--list") {
    for d in waitForDevices(seconds: 4) {
        print("\(d.uniqueID)\t\(d.localizedName)")
    }
    exit(0)
}

guard let i = args.firstIndex(of: "--device"), i + 1 < args.count else {
    reply("error использование: ios_capture --list | --device <id>")
    exit(1)
}
let wanted = args[i + 1]
guard let device = waitForDevices(seconds: 6).first(where: { $0.uniqueID == wanted }) else {
    reply("error устройство не найдено — разблокируйте iPhone и переподключите кабель")
    exit(1)
}
guard ensureCameraAccess() else {
    // Код для Takeone: он сам объяснит и предложит сбросить разрешение
    let st: String
    switch AVCaptureDevice.authorizationStatus(for: .video) {
    case .denied: st = "denied"            // запрещено (часто — осталось от прошлой сборки)
    case .restricted: st = "restricted"    // запрещено политикой Mac (управление от IT)
    case .notDetermined: st = "refused"    // в вопросе нажали «Не разрешать»
    default: st = "unknown"
    }
    reply("error camera_denied \(st)")
    exit(1)
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
// Иконка Takeone со значком кабеля вместо безымянного «exec» в Dock (путь передаёт Takeone)
if let iconPath = ProcessInfo.processInfo.environment["TAKEONE_ICON"],
   let icon = NSImage(contentsOfFile: iconPath) {
    app.applicationIconImage = icon
}

let recorder: Recorder
do {
    recorder = try Recorder(device: device)
} catch {
    reply("error не удалось открыть устройство: \(error.localizedDescription)")
    exit(1)
}
reply("ready")

// Клик по иконке в Dock — вернуть свёрнутое окно
final class AppDelegate: NSObject, NSApplicationDelegate {
    let rec: Recorder
    init(_ rec: Recorder) { self.rec = rec }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        rec.handle("show")
        return true
    }
}
let appDelegate = AppDelegate(recorder)
app.delegate = appDelegate

DispatchQueue.global().async {
    while let line = readLine() {
        let cmd = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if cmd.isEmpty { continue }
        DispatchQueue.main.async { recorder.handle(cmd) }
    }
    DispatchQueue.main.async { recorder.handle("quit") }
}

app.run()
