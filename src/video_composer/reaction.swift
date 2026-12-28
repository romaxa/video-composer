// Render a local system emoji on a transparent tile. No photo or audio input.
import AppKit

let args = CommandLine.arguments
let glyph = args[1] as NSString
let tile = NSImage(size: NSSize(width: 256, height: 256))
tile.lockFocus()
let style: [NSAttributedString.Key: Any] = [.font: NSFont(name: "Apple Color Emoji", size: 194)!]
let size = glyph.size(withAttributes: style)
glyph.draw(at: NSPoint(x: (256-size.width)/2, y: (256-size.height)/2), withAttributes: style)
tile.unlockFocus()
let bitmap = NSBitmapImageRep(data: tile.tiffRepresentation!)!
try bitmap.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: args[2]))
