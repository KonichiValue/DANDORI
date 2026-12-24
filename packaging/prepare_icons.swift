// Run from the checkout root with swift packaging/prepare_icons.swift.
// App artwork stays transparent. Only macOS gets the white backing plate.
import AppKit

let root = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
let logo = NSImage(contentsOf: root.appendingPathComponent("packaging/dandori.svg"))!
func render(_ size: Int, dock: Bool = false) -> Data {
    let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: size, pixelsHigh: size,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: bitmap)
    let scale = CGFloat(size) / 1024
    NSGraphicsContext.current!.cgContext.scaleBy(x: scale, y: scale)
    if dock {
        NSColor.white.setFill()
        NSBezierPath(roundedRect: NSRect(x: 100, y: 100, width: 824, height: 824),
                     xRadius: 186, yRadius: 186).fill()
    }
    let inset: CGFloat = dock ? 144 : 0
    logo.draw(in: NSRect(x: inset, y: inset, width: 1024-2*inset, height: 1024-2*inset))
    NSGraphicsContext.restoreGraphicsState()
    precondition(bitmap.colorAt(x: 0, y: 0)!.alphaComponent == 0)
    precondition(bitmap.colorAt(x: size/2, y: size/2)!.alphaComponent > 0.99)
    return bitmap.representation(using: .png, properties: [:])!
}

func save(_ data: Data, _ name: String) throws {
    try data.write(to: root.appendingPathComponent(name), options: .atomic)
}
let small = render(192)
try save(small, "packaging/icon-192.png")
try save(small, "desktop/ui/daruma.png")
try save(render(512), "packaging/icon-512.png")
try save(render(1024), "packaging/dandori.png")
try save(render(192, dock: true), "desktop/icons/icon.png")
try save(render(1024, dock: true), "packaging/dock.png")

// Include small native resolutions as well as the high-DPI taskbar image.
let sizes = [16, 24, 32, 48, 64, 128, 256]
var ico = Data([0,0,1,0,UInt8(sizes.count),0])
var payload = Data()
func append32(_ value: Int) {
    withUnsafeBytes(of: UInt32(value).littleEndian) { ico.append(contentsOf: $0) }
}
for size in sizes {
    let entry = render(size)
    let width = UInt8(truncatingIfNeeded: size)
    ico.append(contentsOf: [width,width,0,0,1,0,32,0])
    append32(entry.count)
    append32(6 + 16*sizes.count + payload.count)
    payload.append(entry)
}
ico.append(payload)
try save(ico, "packaging/dandori.ico")
try save(ico, "desktop/icons/icon.ico")

// Prepack all Dock resolutions so neither the installer nor the end user
// needs a Swift toolchain or the macOS Icon Services daemon.
func bigEndian(_ count: Int) -> Data {
    withUnsafeBytes(of: UInt32(count).bigEndian) { Data($0) }
}
var chunks = Data()
for (size, standard, retina) in [(16,"icp4","ic11"), (32,"icp5","ic12"),
    (128,"ic07","ic13"), (256,"ic08","ic14"), (512,"ic09","ic10")] {
    for (type, width) in [(standard,size),(retina,size*2)] {
        let pixels = render(width, dock: true)
        chunks += Data(type.utf8) + bigEndian(pixels.count+8) + pixels
    }
}
try save(Data("icns".utf8) + bigEndian(chunks.count+8) + chunks, "packaging/dock.icns")
