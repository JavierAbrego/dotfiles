// call_capture: records the microphone and the computer audio as two tracks.
//
// Built and launched by call_record.py; not meant to be run by hand, but
//     swiftc -O -swift-version 5 call_capture.swift -o call-capture
//     ./call-capture > /dev/null
// works for testing (the status lines go to stderr).
//
// Uses ScreenCaptureKit (macOS 15+): the system audio is taken before it
// reaches any output device, so switching from headphones to speakers does
// not affect it. The microphone is the current default input. When the
// default input or output device changes, a device is plugged or unplugged,
// the stream stops with an error, or the microphone goes quiet for too long,
// the stream is rebuilt and recording goes on.
//
// stdout carries binary frames: 1 byte track (0 = microphone, 1 = system),
// 4 bytes little-endian payload length, then 16 kHz mono signed 16-bit PCM.
// stderr carries one status line per event. Exit code 2 = no permission.

import AVFoundation
import CoreAudio
import CoreMedia
import Foundation
import ScreenCaptureKit

let targetFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16000,
                                 channels: 1, interleaved: true)!

func status(_ message: String) {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
}

let outputLock = NSLock()

func emit(_ track: UInt8, _ payload: Data) {
    var frame = Data([track])
    var length = UInt32(payload.count).littleEndian
    frame.append(Data(bytes: &length, count: 4))
    frame.append(payload)
    outputLock.lock()
    defer { outputLock.unlock() }
    frame.withUnsafeBytes { raw in
        var offset = 0
        while offset < raw.count {
            let n = write(STDOUT_FILENO, raw.baseAddress! + offset, raw.count - offset)
            if n <= 0 {
                if errno == EINTR { continue }
                exit(0)  // the reader is gone
            }
            offset += n
        }
    }
}

/// Converts whatever ScreenCaptureKit hands over to 16 kHz mono Int16.
final class TrackConverter {
    private var converter: AVAudioConverter?
    private var inputFormat: AVAudioFormat?

    func convert(_ sampleBuffer: CMSampleBuffer) -> Data? {
        guard let description = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(description),
              let format = AVAudioFormat(streamDescription: asbd) else { return nil }
        let frames = AVAudioFrameCount(CMSampleBufferGetNumSamples(sampleBuffer))
        guard frames > 0,
              let input = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames) else { return nil }
        input.frameLength = frames
        let copied = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sampleBuffer, at: 0, frameCount: Int32(frames), into: input.mutableAudioBufferList)
        guard copied == noErr else { return nil }

        if inputFormat != format {  // first buffer, or the device changed its format
            converter = AVAudioConverter(from: format, to: targetFormat)
            inputFormat = format
        }
        guard let converter else { return nil }
        let capacity = AVAudioFrameCount(Double(frames) * 16000 / format.sampleRate) + 32
        guard let output = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: capacity) else {
            return nil
        }
        var given = false
        var error: NSError?
        converter.convert(to: output, error: &error) { _, outStatus in
            if given {
                outStatus.pointee = .noDataNow
                return nil
            }
            given = true
            outStatus.pointee = .haveData
            return input
        }
        if error != nil || output.frameLength == 0 { return nil }
        let bytes = Int(output.frameLength) * 2
        return Data(bytes: output.int16ChannelData![0], count: bytes)
    }
}

/// UID and name of the current default input device, the one ScreenCaptureKit
/// is told to use (left alone it may pick another microphone).
func defaultInput() -> (uid: String, name: String)? {
    var device = AudioObjectID(0)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    var address = AudioObjectPropertyAddress(
        mSelector: kAudioHardwarePropertyDefaultInputDevice,
        mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil,
                                     &size, &device) == noErr, device != 0 else { return nil }
    func string(_ selector: AudioObjectPropertySelector) -> String? {
        var value: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        var address = AudioObjectPropertyAddress(
            mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        guard AudioObjectGetPropertyData(device, &address, 0, nil, &size, &value) == noErr,
              let value else { return nil }
        return value.takeRetainedValue() as String
    }
    guard let uid = string(kAudioDevicePropertyDeviceUID) else { return nil }
    return (uid, string(kAudioObjectPropertyName) ?? uid)
}

final class Recorder: NSObject, SCStreamOutput, SCStreamDelegate {
    private let queue = DispatchQueue(label: "call-capture.audio")
    private let control = DispatchQueue(label: "call-capture.control")
    private var stream: SCStream?
    private var converters = [UInt8: TrackConverter]()
    private var generation = 0
    private var restarting = false
    private var lastMicrophone = Date()

    func start() {
        control.async { self.restart(reason: "start", delay: 0) }
        watchDevices()
        // A microphone that stops delivering audio (unplugged without a
        // device-change event) is noticed here.
        let timer = DispatchSource.makeTimerSource(queue: control)
        timer.schedule(deadline: .now() + 5, repeating: 2)
        timer.setEventHandler {
            if !self.restarting && Date().timeIntervalSince(self.lastMicrophone) > 6 {
                self.restart(reason: "microphone silent for 6 s", delay: 0)
            }
        }
        timer.resume()
        watchdog = timer
    }

    private var watchdog: DispatchSourceTimer?

    /// Must run on `control`.
    func restart(reason: String, delay: Double) {
        if restarting { return }
        restarting = true
        generation += 1
        let current = generation
        status("restart: \(reason)")
        let old = stream
        stream = nil
        control.asyncAfter(deadline: .now() + delay) {
            Task {
                if let old { try? await old.stopCapture() }
                await self.open(generation: current)
            }
        }
    }

    private func open(generation current: Int) async {
        var attempt = 0
        while true {
            do {
                let content = try await SCShareableContent.excludingDesktopWindows(
                    false, onScreenWindowsOnly: true)
                guard let display = content.displays.first else {
                    throw NSError(domain: "call-capture", code: 1,
                                  userInfo: [NSLocalizedDescriptionKey: "no display"])
                }
                let filter = SCContentFilter(display: display, excludingApplications: [],
                                             exceptingWindows: [])
                let config = SCStreamConfiguration()
                config.capturesAudio = true
                config.captureMicrophone = true
                let microphone = defaultInput()
                if let microphone { config.microphoneCaptureDeviceID = microphone.uid }
                config.excludesCurrentProcessAudio = true
                config.sampleRate = 48000
                config.channelCount = 2
                // Video is required by ScreenCaptureKit; keep it tiny and slow.
                config.width = 2
                config.height = 2
                config.minimumFrameInterval = CMTime(value: 1, timescale: 1)
                let stream = SCStream(filter: filter, configuration: config, delegate: self)
                try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
                try stream.addStreamOutput(self, type: .microphone, sampleHandlerQueue: queue)
                try await stream.startCapture()
                control.sync {
                    if current == self.generation {
                        self.stream = stream
                        self.lastMicrophone = Date()
                        self.restarting = false
                    }
                }
                if control.sync(execute: { current != self.generation }) {
                    try? await stream.stopCapture()  // superseded meanwhile
                    return
                }
                status("recording, microphone: \(microphone?.name ?? "system default")")
                return
            } catch {
                let ns = error as NSError
                if ns.domain == SCStreamErrorDomain
                    && ns.code == SCStreamError.userDeclined.rawValue {
                    status("permission: screen and system audio recording denied")
                    exit(2)
                }
                attempt += 1
                status("open failed (attempt \(attempt)): \(error.localizedDescription)")
                try? await Task.sleep(nanoseconds: UInt64(min(attempt, 5)) * 1_000_000_000)
                if control.sync(execute: { current != self.generation }) { return }
            }
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer,
                of type: SCStreamOutputType) {
        let track: UInt8
        switch type {
        case .microphone: track = 0
        case .audio: track = 1
        default: return
        }
        if track == 0 { control.async { self.lastMicrophone = Date() } }
        let converter = converters[track] ?? TrackConverter()
        converters[track] = converter
        if let pcm = converter.convert(sampleBuffer) { emit(track, pcm) }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        control.async {
            if stream === self.stream {
                self.restart(reason: "stream stopped: \(error.localizedDescription)", delay: 1)
            }
        }
    }

    func stop() async {
        let current = control.sync { () -> SCStream? in
            generation += 1
            restarting = true
            return stream
        }
        if let current { try? await current.stopCapture() }
    }

    private func watchDevices() {
        let selectors = [kAudioHardwarePropertyDefaultInputDevice,
                         kAudioHardwarePropertyDefaultOutputDevice,
                         kAudioHardwarePropertyDevices]
        for selector in selectors {
            var address = AudioObjectPropertyAddress(
                mSelector: selector, mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain)
            AudioObjectAddPropertyListenerBlock(
                AudioObjectID(kAudioObjectSystemObject), &address, control
            ) { _, _ in
                // several events arrive together: wait for the devices to settle
                self.restart(reason: "audio devices changed", delay: 1)
            }
        }
    }
}

signal(SIGPIPE, SIG_IGN)
let recorder = Recorder()
var signalSources: [DispatchSourceSignal] = []
for sig in [SIGTERM, SIGINT, SIGHUP] {
    signal(sig, SIG_IGN)
    let source = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    source.setEventHandler {
        Task {
            await recorder.stop()
            status("stopped")
            exit(0)
        }
    }
    source.resume()
    signalSources.append(source)
}
recorder.start()
dispatchMain()
