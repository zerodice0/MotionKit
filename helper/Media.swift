import AVFoundation
import ImageIO
import os

private typealias MediaInfo = [String: any Sendable]

private func stillInfo(_ url: URL) -> MediaInfo? {
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil), CGImageSourceGetCount(source) > 0 else {
        return nil
    }
    let index = CGImageSourceGetPrimaryImageIndex(source)
    guard let properties = CGImageSourceCopyPropertiesAtIndex(source, index, nil) as? [CFString: Any],
          CGImageSourceGetStatusAtIndex(source, index) == .statusComplete,
          let width = properties[kCGImagePropertyPixelWidth] as? Int, width > 0,
          let height = properties[kCGImagePropertyPixelHeight] as? Int, height > 0 else {
        return nil
    }
    let orientation = properties[kCGImagePropertyOrientation] as? Int ?? 1
    let swapped = (5...8).contains(orientation)
    let rotation = [3: 180, 4: 180, 5: 270, 6: 90, 7: 90, 8: 270][orientation] ?? 0
    return ["still": true, "width": swapped ? height : width, "height": swapped ? width : height,
            "rawWidth": width, "rawHeight": height, "hasAudio": false,
            "orientation": orientation, "rotation": rotation]
}

private func videoInfo(_ url: URL) async throws -> MediaInfo {
    let asset = AVURLAsset(url: url, options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
    guard let video = try await asset.loadTracks(withMediaType: .video).first else {
        throw Failure(code: "invalid_media", message: "Media has no video track")
    }
    let (raw, transform, range, frameRate) = try await video.load(.naturalSize, .preferredTransform,
                                                                 .timeRange, .nominalFrameRate)
    let size = CGRect(origin: .zero, size: raw).applying(transform).standardized.size
    let duration = range.duration
    guard let width = Int(exactly: size.width.rounded()), width > 0,
          let height = Int(exactly: size.height.rounded()), height > 0,
          let rawWidth = Int(exactly: raw.width.rounded()), rawWidth > 0,
          let rawHeight = Int(exactly: raw.height.rounded()), rawHeight > 0,
          duration.seconds.isFinite, duration.seconds > 0, frameRate.isFinite, frameRate > 0,
          try await asset.load(.isReadable) else {
        throw Failure(code: "invalid_media", message: "Video has invalid dimensions, timing or format")
    }
    let hasAudio = try await !asset.loadTracks(withMediaType: .audio).isEmpty
    let rotation = atan2(transform.b, transform.a) * 180 / .pi
    let matrix = ["a": transform.a, "b": transform.b, "c": transform.c, "d": transform.d,
                  "tx": transform.tx, "ty": transform.ty]
    return ["still": false, "width": width, "height": height, "rawWidth": rawWidth, "rawHeight": rawHeight,
            "duration": duration.seconds, "durationTime": ["value": duration.value, "timescale": Int64(duration.timescale)],
            "frameRate": Double(frameRate), "hasAudio": hasAudio,
            "rotation": rotation < 0 ? rotation + 360 : rotation, "preferredTransform": matrix]
}

func probeMedia() throws -> Any {
    guard let path = option("path"), FileManager.default.isReadableFile(atPath: path) else {
        throw Failure(code: "invalid_media", message: "Expected a readable media file")
    }
    let url = URL(fileURLWithPath: path)
    if let image = stillInfo(url) { return image }
    // The helper's command dispatcher is synchronous; AVFoundation loads on a detached task.
    let done = DispatchSemaphore(value: 0)
    let result = OSAllocatedUnfairLock<Result<MediaInfo, Error>?>(initialState: nil)
    Task.detached {
        let outcome: Result<MediaInfo, Error>
        do {
            outcome = .success(try await videoInfo(url))
        } catch {
            outcome = .failure(error)
        }
        result.withLock { $0 = outcome }
        done.signal()
    }
    done.wait()
    return try result.withLock { try $0!.get() }
}
