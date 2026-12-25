import AVFoundation
import AppKit
import ImageIO
import UniformTypeIdentifiers

/// Draws frames of a movie in a grid. A checkerboard shows through where a frame is transparent.
func sheet() throws -> Any {
    guard let path = option("path"), let output = option("output"), let cells = options["cells"] as? [[String: Any]],
          let columns = options["columns"] as? Int, columns > 0, columns <= cells.count,
          let width = options["width"] as? Int, width > 0 else {
        throw Failure(code: "usage", message: "path, output, positive columns and width, and nonempty cells are required")
    }
    let asset = AVURLAsset(url: URL(fileURLWithPath: path), options: [AVURLAssetPreferPreciseDurationAndTimingKey: true])
    guard asset.tracks(withMediaType: .video).first != nil else {
        throw Failure(code: "not_a_movie", message: "The share destination did not export a movie")
    }
    let generator = AVAssetImageGenerator(asset: asset)
    generator.appliesPreferredTrackTransform = true
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    var context: CGContext!, cell = CGSize.zero
    let rows = (cells.count + columns - 1) / columns, caption = CGFloat(24), gap = CGFloat(8), tile = CGFloat(12)
    for (index, item) in cells.enumerated() {
        guard let seconds = item["time"] as? Double, seconds.isFinite, seconds >= 0,
              let label = item["label"] as? String else {
            throw Failure(code: "usage", message: "Each preview cell needs a nonnegative time and a label")
        }
        let time = CMTime(seconds: seconds, preferredTimescale: 600_000)
        let frame = try generator.copyCGImage(at: time, actualTime: nil)
        if context == nil {
            cell = CGSize(width: width, height: max(1, width * frame.height / frame.width))
            let size = CGSize(width: CGFloat(columns) * (cell.width + gap) + gap,
                              height: CGFloat(rows) * (cell.height + caption + gap) + gap)
            context = CGContext(data: nil, width: Int(size.width), height: Int(size.height), bitsPerComponent: 8,
                                bytesPerRow: 0, space: CGColorSpace(name: CGColorSpace.sRGB)!,
                                bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)
            guard context != nil else { throw Failure(code: "failed", message: "The preview is too large") }
            context.interpolationQuality = .high
            context.setFillColor(CGColor(gray: 0.12, alpha: 1))
            context.fill(CGRect(origin: .zero, size: size))
        }
        let x = gap + CGFloat(index % columns) * (cell.width + gap)
        let top = CGFloat(context.height) - gap - CGFloat(index / columns) * (cell.height + caption + gap)
        let area = CGRect(x: x, y: top - cell.height, width: cell.width, height: cell.height)
        context.saveGState()
        context.clip(to: area)
        context.setFillColor(CGColor(gray: 0.32, alpha: 1))
        context.fill(area)
        context.setFillColor(CGColor(gray: 0.42, alpha: 1))
        for row in 0...Int(area.height / tile) {
            for column in stride(from: row % 2, through: Int(area.width / tile), by: 2) {
                context.fill(CGRect(x: area.minX + CGFloat(column) * tile, y: area.minY + CGFloat(row) * tile,
                                    width: tile, height: tile))
            }
        }
        context.draw(frame, in: area)
        context.restoreGState()
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = NSGraphicsContext(cgContext: context, flipped: false)
        label.draw(at: CGPoint(x: x + 2, y: area.minY - caption + 3), withAttributes: [
            .font: NSFont.monospacedDigitSystemFont(ofSize: 15, weight: .medium), .foregroundColor: NSColor.white])
        NSGraphicsContext.restoreGraphicsState()
    }
    guard let image = context?.makeImage(),
          let target = CGImageDestinationCreateWithURL(URL(fileURLWithPath: output) as CFURL,
                                                       UTType.png.identifier as CFString, 1, nil) else {
        throw Failure(code: "failed", message: "Could not create \(output)")
    }
    CGImageDestinationAddImage(target, image, nil)
    guard CGImageDestinationFinalize(target) else { throw Failure(code: "failed", message: "Could not write \(output)") }
    return ["width": image.width, "height": image.height]
}
