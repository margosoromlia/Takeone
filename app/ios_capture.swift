// ios_capture.swift — хелпер Takeone для macOS.
// Показывает экран iPhone/iPad, подключённого по USB, и пишет его в .mov с настоящей паузой.
// Файл пишется из тех же кадров, что видны в окне (AVAssetWriter): есть картинка в окне — есть и в записи.
// Пока экран телефона не меняется, телефон не присылает кадров — тогда в видео держится последний кадр.
//
//   ios_capture --list              -> строки "uniqueID<TAB>имя"
//   ios_capture --dock              -> только иконка в Dock для окна Android (см. runDockIcon)
//   ios_capture --device <uniqueID> -> окно трансляции; команды в stdin:
//        start <путь.mov> | pause | resume | stop | quit
//   Ответы в stdout: ready | started | paused | resumed | stopped | error <текст>
//   show — показать окно (развернуть, если свёрнуто), ответа нет.
//   state <вид> <0|1> <текст> — кнопки записи (вид: idle|recording|paused|saving; 0/1 — можно ли нажать
//        «запись»; текст — время рядом с кнопками), ответа нет.
//   mode <сколько открыто> <0|1 вместе> <0|1 можно переключить> — переключатель «Все ×N», ответа нет.
//   place <x> <y> <ширина> <высота> — поставить окно («Разложить окна»), ответа нет.
//   Сам по себе пишет: close_request — нажали красную кнопку окна; ui record|pause|stop|together — нажали
//   кнопку в окне (решает Takeone); noframes / frames — картинки с iPhone нет / снова есть;
//   size <ширина> <высота> — размер экрана устройства (при первом кадре и при повороте);
//   lost / back — устройство пропало (вынули кабель) / вернулось.
//   Окружение: TAKEONE_ICON — иконка для Dock, TAKEONE_WIN_FRAC — доля высоты экрана под окно,
//   TAKEONE_WIN_INDEX — какое по счёту окно iPhone/iPad (чтобы не открывались друг на друге).

import AppKit
import AVFoundation
import CoreMediaIO
import CoreMedia

func reply(_ s: String) {
    print(s)
    fflush(stdout)
}

// Подробности — в лог (stderr): Takeone сохраняет его в ~/.takeone/logs
func logLine(_ s: String) {
    let f = DateFormatter()
    f.dateFormat = "HH:mm:ss.SSS"
    if let d = "\(f.string(from: Date())) \(s)\n".data(using: .utf8) {
        FileHandle.standardError.write(d)
    }
}

func hostNow() -> CMTime { CMClockGetTime(CMClockGetHostTimeClock()) }
func tsub(_ a: CMTime, _ b: CMTime) -> CMTime { CMTimeSubtract(a, b) }
func tadd(_ a: CMTime, _ b: CMTime) -> CMTime { CMTimeAdd(a, b) }

func symbol(_ name: String, _ text: String) -> NSImage? {
    if #available(macOS 11.0, *) {
        return NSImage(systemSymbolName: name, accessibilityDescription: text)
    }
    return nil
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

// Кнопки и переключатель «Все ×N» в окне iPhone срабатывают с первого щелчка, даже когда окно неактивно
// (щёлкнули сюда из окна Android или из Takeone). Без этого первый щелчок только делает окно активным —
// кажется, что переключатель не работает.
final class FirstClickButton: NSButton {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

@available(macOS 10.15, *)
final class FirstClickSwitch: NSSwitch {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

final class Recorder: NSObject, NSWindowDelegate,
                      AVCaptureVideoDataOutputSampleBufferDelegate, AVCaptureAudioDataOutputSampleBufferDelegate {
    let session = AVCaptureSession()
    let frames = AVCaptureVideoDataOutput()
    let sound = AVCaptureAudioDataOutput()
    let q = DispatchQueue(label: "takeone.capture")  // кадры, звук и запись файла — в одном потоке по очереди
    let opened = Date()
    var watchFrames = false
    var noFramesShown = false

    // --- запись: только в потоке q
    var gotFrame = false
    var lastPixel: CVPixelBuffer?        // последний кадр с телефона
    var lastDims = (0, 0)
    var audioFormat: AudioStreamBasicDescription?
    var writer: AVAssetWriter?
    var vIn: AVAssetWriterInput?
    var adaptor: AVAssetWriterInputPixelBufferAdaptor?
    var aIn: AVAssetWriterInput?
    var aRate: Double = 0
    var aChannels: UInt32 = 0
    var recURL: URL?
    var pendingStart = false             // «старт» уже был, но ещё не пришло ни одного кадра
    var t0 = CMTime.zero                 // когда нажали «запись»
    var pausedTotal = CMTime.zero
    var pauseAt: CMTime?
    var audioShift: CMTime?              // часы звука -> часы Mac
    var lastVideoT = CMTime.invalid
    var lastAudioEnd = CMTime.zero
    var writeFailed = false

    // --- окно: только в главном потоке
    var window: NSWindow!
    var recButton: NSButton!
    var pauseButton: NSButton!
    var stopButton: NSButton!
    var timeLabel: NSTextField!
    var modeSwitch: NSControl!
    var modeLabel: NSTextField!
    var overlay: NSTextField!
    let barH: CGFloat = 46
    let minW: CGFloat = 380              // уже — не влезут кнопки
    var videoSize = CGSize.zero
    var placed = false
    let winFrac: CGFloat
    let winIndex: Int

    // --- устройство заблокировали / оно пропало и вернулось (главный поток)
    var device: AVCaptureDevice
    var input: AVCaptureDeviceInput
    var lost = false                     // устройство пропало — ждём, когда появится снова
    var quitting = false
    var restartPending = false
    var wokeAt: Date?                    // устройство снова доступно — ждём от него кадров
    var kicked = false                   // захват уже перезапускали после пробуждения
    var overlayAt: Date?                 // когда показали «нет картинки» посреди трансляции
    var tick = 0
    var tokens: [NSObjectProtocol] = []
    var suspendObs: NSKeyValueObservation?
    var lastFrameAt = Date.distantPast   // последний кадр (поток q)

    init(device: AVCaptureDevice) throws {
        let env = ProcessInfo.processInfo.environment
        winFrac = CGFloat(Double(env["TAKEONE_WIN_FRAC"] ?? "") ?? 0.84)
        winIndex = Int(env["TAKEONE_WIN_INDEX"] ?? "") ?? 0
        self.device = device
        self.input = try AVCaptureDeviceInput(device: device)
        super.init()
        session.beginConfiguration()
        if session.canAddInput(input) { session.addInput(input) }
        frames.alwaysDiscardsLateVideoFrames = true
        // формат кадров, с которым кодировщик H.264 работает напрямую (если устройство его умеет)
        let yuv = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        if frames.availableVideoPixelFormatTypes.contains(yuv) {
            frames.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String: yuv]
        }
        frames.setSampleBufferDelegate(self, queue: q)
        if session.canAddOutput(frames) {
            session.addOutput(frames)
            watchFrames = true
        }
        sound.setSampleBufferDelegate(self, queue: q)
        if session.canAddOutput(sound) { session.addOutput(sound) }
        session.commitConfiguration()
        logLine("open \(device.localizedName): video=\(watchFrames) audio=\(session.outputs.contains(sound))")

        let preview = AVCaptureVideoPreviewLayer(session: session)
        preview.videoGravity = .resizeAspect
        preview.backgroundColor = NSColor.black.cgColor

        // Одно окно: сверху кнопки записи (как у окон Android в Takeone), под ними экран iPhone/iPad.
        // Размер подгоняется под экран устройства, как только придёт первый кадр (fitWindow).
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
        recButton = iconButton("record.circle.fill", "●", #selector(recTapped), x: 10, in: bar)
        if #available(macOS 10.14, *) { recButton.contentTintColor = .systemRed }
        recButton.toolTip = "Начать запись"
        pauseButton = iconButton("pause.fill", "❚❚", #selector(pauseTapped), x: 56, in: bar)
        pauseButton.toolTip = "Пауза"
        stopButton = iconButton("stop.fill", "■", #selector(stopTapped), x: 102, in: bar)
        stopButton.toolTip = "Остановить и сохранить"
        pauseButton.isEnabled = false
        stopButton.isEnabled = false

        timeLabel = NSTextField(labelWithString: "")
        timeLabel.font = NSFont.monospacedDigitSystemFont(ofSize: 14, weight: .semibold)
        timeLabel.textColor = .secondaryLabelColor
        timeLabel.frame = NSRect(x: 152, y: 13, width: 130, height: 20)
        bar.addSubview(timeLabel)

        // «Все ×N»: включено — запись всех открытых устройств в одно видео, выключено — только этого
        modeLabel = NSTextField(labelWithString: "Все ×2")
        modeLabel.font = NSFont.systemFont(ofSize: 13, weight: .medium)
        modeLabel.alignment = .right
        modeLabel.frame = NSRect(x: W - 10 - 40 - 8 - 80, y: 14, width: 80, height: 18)
        modeLabel.autoresizingMask = [.minXMargin]
        if #available(macOS 10.15, *) {
            let s = FirstClickSwitch()
            s.frame = NSRect(x: W - 10 - 40, y: 11, width: 40, height: 24)
            modeSwitch = s
        } else {
            let c = FirstClickButton(checkboxWithTitle: "", target: nil, action: nil)
            c.frame = NSRect(x: W - 10 - 24, y: 13, width: 24, height: 20)
            modeSwitch = c
        }
        modeSwitch.target = self
        modeSwitch.action = #selector(modeTapped)
        modeSwitch.autoresizingMask = [.minXMargin]
        modeSwitch.isHidden = true
        modeLabel.isHidden = true
        bar.addSubview(modeLabel)
        bar.addSubview(modeSwitch)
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
        overlay.drawsBackground = true  // читается и поверх застывшей картинки
        overlay.backgroundColor = NSColor(calibratedWhite: 0, alpha: 0.72)
        overlay.isHidden = true
        root.addSubview(overlay)

        window.contentView = root
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        session.startRunning()
        watchDevice()
        Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            self?.watchdog()
        }
    }

    func iconButton(_ name: String, _ glyph: String, _ action: Selector, x: CGFloat, in bar: NSView) -> NSButton {
        let b: NSButton
        if let img = symbol(name, glyph) {
            b = FirstClickButton(image: img, target: self, action: action)
        } else {
            b = FirstClickButton(title: glyph, target: self, action: action)
        }
        b.bezelStyle = .rounded
        b.frame = NSRect(x: x, y: 8, width: 42, height: 30)
        bar.addSubview(b)
        return b
    }

    func setIcon(_ b: NSButton, _ name: String, _ glyph: String) {
        if let img = symbol(name, glyph) {
            b.image = img
        } else {
            b.title = glyph
        }
    }

    func setSwitch(_ on: Bool) {
        if #available(macOS 10.15, *), let s = modeSwitch as? NSSwitch {
            s.state = on ? .on : .off
        } else if let c = modeSwitch as? NSButton {
            c.state = on ? .on : .off
        }
    }

    // Кнопки в окне: решает Takeone (общая запись нескольких телефонов или только этот)
    @objc func recTapped() { reply("ui record") }
    @objc func pauseTapped() { reply("ui pause") }
    @objc func stopTapped() { reply("ui stop") }
    @objc func modeTapped() { reply("ui together") }

    // --- размер окна под экран устройства (главный поток)
    func fitWindow(_ size: CGSize) {
        guard size.width > 0, size.height > 0 else { return }
        let first = !placed
        videoSize = size
        guard let scr = window.screen ?? NSScreen.main else { return }
        let vis = scr.visibleFrame
        let titleH = window.frameRect(forContentRect: NSRect(x: 0, y: 0, width: 100, height: 100)).height - 100
        let frac = min(max(winFrac, 0.4), 1.0)
        let maxH = vis.height * frac - titleH - barH - 4
        let maxW = vis.width * 0.62
        let k = min(maxH / size.height, maxW / size.width)
        var w = (size.width * k).rounded(), h = (size.height * k).rounded()
        if w < minW {
            w = minW
            h = (w * size.height / size.width).rounded()
        }
        var frame = window.frameRect(forContentRect: NSRect(x: 0, y: 0, width: w, height: h + barH))
        if first {
            placed = true
            frame.origin.x = vis.minX + 16 + CGFloat(winIndex) * (frame.width + 16)
            frame.origin.y = vis.maxY - frame.height
        } else {  // повернули iPad — верхний левый угол остаётся на месте
            frame.origin.x = window.frame.minX
            frame.origin.y = window.frame.maxY - frame.height
        }
        frame.origin.x = max(vis.minX, min(frame.origin.x, vis.maxX - frame.width))
        frame.origin.y = max(vis.minY, min(frame.origin.y, vis.maxY - frame.height))
        window.setFrame(frame, display: true, animate: !first)
        reply("size \(Int(size.width)) \(Int(size.height))")  // Takeone — для «Разложить окна»
        logLine("window \(Int(w))x\(Int(h)) for \(Int(size.width))x\(Int(size.height))")
    }

    // Тянут за край — пропорции экрана сохраняются, чёрных полей нет
    func windowWillResize(_ sender: NSWindow, to frameSize: NSSize) -> NSSize {
        guard videoSize.width > 0 else { return frameSize }
        var c = sender.contentRect(forFrameRect: NSRect(origin: .zero, size: frameSize))
        c.size.width = max(c.size.width, minW)
        c.size.height = (c.size.width * videoSize.height / videoSize.width).rounded() + barH
        return sender.frameRect(forContentRect: c).size
    }

    // --- кадры и звук (поток q)
    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        if output === frames {
            gotVideo(sampleBuffer)
        } else {
            gotAudio(sampleBuffer)
        }
    }

    func recTime(_ host: CMTime) -> CMTime { tsub(tsub(host, t0), pausedTotal) }

    func gotVideo(_ sb: CMSampleBuffer) {
        guard let px = CMSampleBufferGetImageBuffer(sb) else { return }
        gotFrame = true
        lastFrameAt = Date()
        lastPixel = px
        let dims = (CVPixelBufferGetWidth(px), CVPixelBufferGetHeight(px))
        if dims != lastDims {
            lastDims = dims
            let size = CGSize(width: dims.0, height: dims.1)
            DispatchQueue.main.async { self.fitWindow(size) }
        }
        if pendingStart { openWriter() }
        if writer != nil && pauseAt == nil {
            appendVideo(px, at: recTime(hostNow()))
        }
    }

    func gotAudio(_ sb: CMSampleBuffer) {
        guard let fd = CMSampleBufferGetFormatDescription(sb),
              let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(fd)?.pointee else { return }
        if audioFormat == nil {
            audioFormat = asbd
            logLine("audio \(asbd.mSampleRate) Hz, \(asbd.mChannelsPerFrame) ch")
        }
        guard let w = writer, w.status == .writing, let ain = aIn, pauseAt == nil else { return }
        guard asbd.mSampleRate == aRate, asbd.mChannelsPerFrame == aChannels else { return }
        let pts = CMSampleBufferGetPresentationTimeStamp(sb)
        guard pts.isValid else { return }
        if audioShift == nil { audioShift = tsub(hostNow(), pts) }
        guard let shift = audioShift else { return }
        let t = recTime(tadd(pts, shift))
        guard CMTimeCompare(t, lastAudioEnd) >= 0, ain.isReadyForMoreMediaData,
              let moved = retimed(sb, by: tsub(pts, t)) else { return }
        if ain.append(moved) {
            let d = CMSampleBufferGetDuration(sb)
            lastAudioEnd = d.isValid ? tadd(t, d) : t
        } else {
            failed("audio")
        }
    }

    func retimed(_ sb: CMSampleBuffer, by shift: CMTime) -> CMSampleBuffer? {
        var count: CMItemCount = 0
        CMSampleBufferGetSampleTimingInfoArray(sb, entryCount: 0, arrayToFill: nil, entriesNeededOut: &count)
        guard count > 0 else { return nil }
        var infos = [CMSampleTimingInfo](repeating: CMSampleTimingInfo(), count: count)
        CMSampleBufferGetSampleTimingInfoArray(sb, entryCount: count, arrayToFill: &infos, entriesNeededOut: &count)
        for i in 0..<infos.count {
            infos[i].presentationTimeStamp = tsub(infos[i].presentationTimeStamp, shift)
            infos[i].decodeTimeStamp = .invalid
        }
        var out: CMSampleBuffer?
        let st = CMSampleBufferCreateCopyWithNewTiming(allocator: kCFAllocatorDefault, sampleBuffer: sb,
                                                       sampleTimingEntryCount: count, sampleTimingArray: &infos,
                                                       sampleBufferOut: &out)
        return st == noErr ? out : nil
    }

    func appendVideo(_ px: CVPixelBuffer, at t: CMTime) {
        guard let w = writer, w.status == .writing, let vin = vIn, let ad = adaptor else { return }
        if CMTimeCompare(t, .zero) < 0 { return }
        if lastVideoT.isValid && CMTimeCompare(t, lastVideoT) <= 0 { return }
        guard vin.isReadyForMoreMediaData else { return }
        if ad.append(px, withPresentationTime: t) {
            lastVideoT = t
        } else {
            failed("video")
        }
    }

    func failed(_ what: String) {
        if !writeFailed {
            writeFailed = true
            logLine("append \(what) failed: \(String(describing: writer?.error))")
        }
    }

    func makeError(_ s: String) -> NSError {
        NSError(domain: "Takeone", code: 1, userInfo: [NSLocalizedDescriptionKey: s])
    }

    // Файл открывается по первому кадру: только тогда известен размер экрана
    func openWriter() {
        guard pendingStart, let url = recURL, let px = lastPixel else { return }
        pendingStart = false
        let w = CVPixelBufferGetWidth(px) & ~1, h = CVPixelBufferGetHeight(px) & ~1
        do {
            let wr = try AVAssetWriter(outputURL: url, fileType: .mov)
            let rate = min(max(w * h * 5, 4_000_000), 16_000_000)
            let props: [String: Any] = [AVVideoAverageBitRateKey: rate,
                                        AVVideoMaxKeyFrameIntervalKey: 120,
                                        AVVideoAllowFrameReorderingKey: false]
            let vs: [String: Any] = [AVVideoCodecKey: AVVideoCodecType.h264,
                                     AVVideoWidthKey: w, AVVideoHeightKey: h,
                                     AVVideoScalingModeKey: AVVideoScalingModeResizeAspect,
                                     AVVideoCompressionPropertiesKey: props]
            guard wr.canApply(outputSettings: vs, forMediaType: .video) else {
                throw makeError("кодировщик не принял размер \(w)×\(h)")
            }
            let vin = AVAssetWriterInput(mediaType: .video, outputSettings: vs)
            vin.expectsMediaDataInRealTime = true
            let ad = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: vin, sourcePixelBufferAttributes: nil)
            guard wr.canAdd(vin) else { throw makeError("не получилось добавить видео в файл") }
            wr.add(vin)
            aIn = nil
            // звук — если телефон его уже присылал и формат обычный (иначе запись без звука, но не сломается)
            if let af = audioFormat, af.mSampleRate == 44100 || af.mSampleRate == 48000,
               af.mChannelsPerFrame == 1 || af.mChannelsPerFrame == 2 {
                let aset: [String: Any] = [AVFormatIDKey: kAudioFormatMPEG4AAC,
                                           AVNumberOfChannelsKey: Int(af.mChannelsPerFrame),
                                           AVSampleRateKey: af.mSampleRate,
                                           AVEncoderBitRateKey: 128_000]
                if wr.canApply(outputSettings: aset, forMediaType: .audio) {
                    let ain = AVAssetWriterInput(mediaType: .audio, outputSettings: aset)
                    ain.expectsMediaDataInRealTime = true
                    if wr.canAdd(ain) {
                        wr.add(ain)
                        aIn = ain
                        aRate = af.mSampleRate
                        aChannels = af.mChannelsPerFrame
                    }
                }
            }
            guard wr.startWriting() else { throw wr.error ?? makeError("файл записи не открылся") }
            wr.startSession(atSourceTime: .zero)
            writer = wr
            vIn = vin
            adaptor = ad
            lastVideoT = .invalid
            lastAudioEnd = .zero
            writeFailed = false
            logLine("record \(w)x\(h) \(rate / 1000) kbit/s audio=\(aIn != nil) -> \(url.path)")
            appendVideo(px, at: .zero)  // с первой секунды — то, что сейчас на экране
        } catch {
            recURL = nil
            logLine("writer error: \(error)")
            reply("error запись не началась: \(error.localizedDescription)")
        }
    }

    func beginRecording(_ path: String) {
        if writer != nil || pendingStart {
            reply("error запись уже идёт")
            return
        }
        let url = URL(fileURLWithPath: path)
        try? FileManager.default.removeItem(at: url)
        recURL = url
        t0 = hostNow()
        pausedTotal = .zero
        pauseAt = nil
        audioShift = nil
        pendingStart = true
        openWriter()
        if writer != nil || pendingStart {
            reply("started")
        }
    }

    func finishRecording(_ done: @escaping (String) -> Void) {
        if pendingStart {
            pendingStart = false
            recURL = nil
            done("error с устройства не пришло ни одного кадра — разблокируйте его и попробуйте снова")
            return
        }
        guard let w = writer else {
            done("stopped")
            return
        }
        let end = recTime(pauseAt ?? hostNow())
        if let px = lastPixel { appendVideo(px, at: end) }  // последний кадр держится до самого конца
        let stopT = lastVideoT.isValid ? CMTimeMaximum(end, lastVideoT) : end
        writer = nil
        pauseAt = nil
        vIn?.markAsFinished()
        aIn?.markAsFinished()
        vIn = nil
        aIn = nil
        adaptor = nil
        if w.status == .writing { w.endSession(atSourceTime: stopT) }
        let path = recURL?.path ?? ""
        recURL = nil
        w.finishWriting {
            if w.status == .completed {
                logLine("saved \(path)")
                done("stopped")
            } else {
                logLine("finish failed: \(String(describing: w.error))")
                done("error запись не сохранилась: \(w.error?.localizedDescription ?? "неизвестная ошибка")")
            }
        }
    }

    // --- блокировка, пропажа и возврат устройства (главный поток).
    // Раньше после блокировки iPhone картинка в окне так и оставалась тёмной — помогало только переподключение.
    // Теперь: устройство пропало — ждём и подключаем его снова сами; macOS остановила захват — запускаем снова;
    // устройство «проснулось», а кадров нет — перезапускаем захват. Запись при этом не прерывается
    // (пока картинки нет, в видео держится последний кадр).
    func watchDevice() {
        let nc = NotificationCenter.default
        tokens.append(nc.addObserver(forName: .AVCaptureDeviceWasDisconnected, object: nil, queue: .main) { [weak self] n in
            guard let self = self, let d = n.object as? AVCaptureDevice, d.uniqueID == self.device.uniqueID else { return }
            self.deviceLost()
        })
        tokens.append(nc.addObserver(forName: .AVCaptureDeviceWasConnected, object: nil, queue: .main) { [weak self] n in
            guard let self = self, self.lost, let d = n.object as? AVCaptureDevice,
                  d.uniqueID == self.device.uniqueID else { return }
            self.reattach(d)
        })
        tokens.append(nc.addObserver(forName: .AVCaptureSessionRuntimeError, object: session, queue: .main) { [weak self] n in
            logLine("session error: \(String(describing: n.userInfo?[AVCaptureSessionErrorKey]))")
            self?.restartSession(after: 1.0)
        })
        tokens.append(nc.addObserver(forName: .AVCaptureSessionDidStopRunning, object: session, queue: .main) { [weak self] _ in
            logLine("session stopped")
            self?.restartSession(after: 1.0)
        })
        observeSuspend()
    }

    func observeSuspend() {
        suspendObs = device.observe(\.isSuspended, options: [.new]) { [weak self] d, _ in
            let s = d.isSuspended
            DispatchQueue.main.async { self?.suspendedChanged(s) }
        }
    }

    func showOverlay(_ text: String) {
        overlay.stringValue = text
        overlay.isHidden = false
        overlayAt = Date()
        if !noFramesShown {
            noFramesShown = true
            reply("noframes")
        }
    }

    func suspendedChanged(_ s: Bool) {
        logLine("device suspended=\(s)")
        if s {
            showOverlay("\(device.localizedName): экран заблокирован\n\nРазблокируйте — картинка вернётся сама.")
        } else {
            wokeAt = Date()
            kicked = false
        }
    }

    func deviceLost() {
        if lost { return }
        lost = true
        reply("lost")  // Takeone: устройство не считается в «Все ×N», через 10 с без возврата окно закроется
        logLine("device disconnected")
        showOverlay("\(device.localizedName) отключился или заблокирован\n\nРазблокируйте его — картинка вернётся сама.\n"
            + "Не подключите за 10 секунд — окно закроется.")
    }

    func reattach(_ d: AVCaptureDevice) {
        do {
            let inp = try AVCaptureDeviceInput(device: d)
            session.beginConfiguration()
            session.removeInput(input)
            if session.canAddInput(inp) {
                session.addInput(inp)
                input = inp
                device = d
            } else if session.canAddInput(input) {
                session.addInput(input)
            }
            session.commitConfiguration()
            logLine("reattached \(d.localizedName)")
            lost = false
            reply("back")
            observeSuspend()
            wokeAt = Date()
            kicked = false
            if !session.isRunning {
                DispatchQueue.global().async { self.session.startRunning() }
            }
        } catch {
            logLine("reattach failed: \(error)")
        }
    }

    func restartSession(after delay: Double) {
        if restartPending || quitting || lost { return }
        restartPending = true
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) {
            DispatchQueue.global().async {
                if !self.quitting && !self.session.isRunning {
                    logLine("restart session")
                    self.session.startRunning()
                }
                DispatchQueue.main.async { self.restartPending = false }
            }
        }
    }

    // Устройство снова доступно, а кадров нет — захват «залип»: остановить и запустить заново
    func hardRestart() {
        if restartPending || quitting { return }
        logLine("no frames after wake: restarting capture")
        restartPending = true  // «сессия остановилась» от нашей же остановки — не обрабатывать
        DispatchQueue.global().async {
            self.session.stopRunning()
            if !self.quitting { self.session.startRunning() }
            DispatchQueue.main.async { self.restartPending = false }
        }
    }

    func watchdog() {
        guard watchFrames else { return }
        let (got, last) = q.sync { (gotFrame, lastFrameAt) }
        tick += 1
        if lost && tick % 2 == 0,
           let d = screenDevices().first(where: { $0.uniqueID == device.uniqueID && $0.isConnected }) {
            reattach(d)
        }
        if let w = wokeAt, !kicked, !lost, Date().timeIntervalSince(w) > 2.5, last < w {
            kicked = true
            hardRestart()
        }
        if let at = overlayAt, !lost, last > at {  // картинка снова идёт
            overlayAt = nil
            overlay.isHidden = true
            if noFramesShown {
                noFramesShown = false
                reply("frames")
            }
            return
        }
        // картинка так и не пришла за 4 с после открытия — подсказать, что сделать (обычно iPhone заблокирован)
        let silent = !got && Date().timeIntervalSince(opened) > 4
        if silent && !noFramesShown {
            noFramesShown = true
            overlay.stringValue = "Нет изображения с iPhone\n\nРазблокируйте iPhone и не давайте экрану погаснуть.\n"
                + "На вопрос «Доверять этому компьютеру?» ответьте «Доверять».\n\n"
                + "Не помогло — выньте кабель, вставьте снова и откройте трансляцию заново."
            overlay.isHidden = false
            reply("noframes")
        } else if got && noFramesShown && overlayAt == nil {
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
            let path = parts[1]
            q.async { self.beginRecording(path) }
        case "pause":
            q.async {
                if self.pauseAt == nil && (self.writer != nil || self.pendingStart) { self.pauseAt = hostNow() }
                reply("paused")
            }
        case "resume":
            q.async {
                if let p = self.pauseAt {
                    self.pausedTotal = tadd(self.pausedTotal, tsub(hostNow(), p))
                    self.pauseAt = nil
                    self.audioShift = nil
                }
                reply("resumed")
            }
        case "stop":
            q.async { self.finishRecording { reply($0) } }
        case "state":  // кнопки записи (без ответа)
            let p = line.split(separator: " ", maxSplits: 3).map(String.init)
            guard p.count >= 3 else { return }
            let kind = p[1]
            let active = kind == "recording" || kind == "paused"
            recButton.isEnabled = p[2] == "1"
            recButton.toolTip = kind == "paused" ? "Продолжить запись" : "Начать запись"
            setIcon(pauseButton, kind == "paused" ? "play.fill" : "pause.fill", kind == "paused" ? "▶" : "❚❚")
            pauseButton.toolTip = kind == "paused" ? "Продолжить" : "Пауза"
            pauseButton.isEnabled = active
            stopButton.isEnabled = active
            timeLabel.stringValue = p.count > 3 ? p[3] : ""
            let color: NSColor = kind == "recording" ? NSColor.systemRed
                : (kind == "paused" ? NSColor.systemOrange : NSColor.secondaryLabelColor)
            timeLabel.textColor = color
        case "mode":  // переключатель «Все ×N» (без ответа)
            let p = line.split(separator: " ").map(String.init)
            guard p.count >= 4, let n = Int(p[1]) else { return }
            let show = n > 1
            modeSwitch.isHidden = !show
            modeLabel.isHidden = !show
            modeLabel.stringValue = "Все ×\(n)"
            setSwitch(p[2] == "1")
            let can = p[3] == "1"
            modeSwitch.isEnabled = can
            modeLabel.textColor = can ? NSColor.labelColor : NSColor.tertiaryLabelColor
            let tip = p[2] == "1"
                ? "Включено: «запись» пишет все \(n) устройства в одно видео. Выключите — будет писаться только это"
                : "Выключено: «запись» пишет только это устройство. Включите — все \(n) в одно видео"
            modeSwitch.toolTip = can ? tip : tip + " (переключить можно после остановки записи)"
            modeLabel.toolTip = modeSwitch.toolTip
        case "place":  // «Разложить окна»: рамка окна x y ширина высота, от левого верхнего угла главного экрана
            let p = line.split(separator: " ").compactMap { Double($0) }
            guard p.count == 4, let mainH = NSScreen.screens.first?.frame.height else { return }
            if window.isMiniaturized { window.deminiaturize(nil) }
            let f = NSRect(x: CGFloat(p[0]), y: mainH - CGFloat(p[1]) - CGFloat(p[3]),
                           width: CGFloat(p[2]), height: CGFloat(p[3]))
            placed = true
            window.setFrame(f, display: true, animate: true)
            window.orderFront(nil)
        case "show":  // вернуть свёрнутое окно (без ответа)
            if window.isMiniaturized { window.deminiaturize(nil) }
            window.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
        case "quit":
            let sem = DispatchSemaphore(value: 0)
            q.async { self.finishRecording { _ in sem.signal() } }
            _ = sem.wait(timeout: .now() + 8)
            quitting = true
            session.stopRunning()
            exit(0)
        default:
            reply("error неизвестная команда: \(line)")
        }
    }
}

// ------------------------------------------------------------------ иконка в Dock для окна Android
// Окна Android — часть самой Takeone, а у программы в Dock одна иконка. Чтобы у каждой трансляции Android
// была своя иконка (как у окна iPhone), Takeone запускает этот же хелпер с --dock: окна у него нет,
// только иконка. Клик по ней (или Cmd+Tab на неё) — пишем «show», Takeone показывает своё окно Android.
// «Завершить» в меню иконки — «close_request» (решает Takeone). Takeone закрыл stdin / прислал quit — выходим.
final class DockDelegate: NSObject, NSApplicationDelegate {
    let started = Date()
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        reply("show")
        return false
    }
    func applicationDidBecomeActive(_ notification: Notification) {
        if Date().timeIntervalSince(started) > 1.5 { reply("show") }  // при запуске не дёргать окно
    }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        reply("close_request")
        return .terminateCancel
    }
}

func runDockIcon() -> Never {
    let dockApp = NSApplication.shared
    dockApp.setActivationPolicy(.regular)
    if let iconPath = ProcessInfo.processInfo.environment["TAKEONE_ICON"],
       let icon = NSImage(contentsOfFile: iconPath) {
        dockApp.applicationIconImage = icon
    }
    let delegate = DockDelegate()
    dockApp.delegate = delegate
    DispatchQueue.global().async {
        while let line = readLine() {
            if line.trimmingCharacters(in: .whitespacesAndNewlines) == "quit" { exit(0) }
        }
        exit(0)  // Takeone закрылся — иконку убрать
    }
    dockApp.run()
    exit(0)
}

// ------------------------------------------------------------------ main
let args = CommandLine.arguments
if args.contains("--dock") {
    runDockIcon()
}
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

// Свёрнутое надолго окно не должно «засыпать» (App Nap): иначе после разворачивания картинка стоит.
// Сон самого Mac при простое не запрещаем.
let napGuard = ProcessInfo.processInfo.beginActivity(options: .userInitiatedAllowingIdleSystemSleep,
                                                     reason: "Takeone: экран iPhone")
withExtendedLifetime(napGuard) {
    app.run()
}
