import CoreGraphics
import Foundation
import ImageIO
import Vision

struct Frame: Decodable { let image_path: String; let frame_index: Int }
struct Sample: Decodable { let image_path: String; let box: [Double] }
struct Request: Decodable {
    let schema_version: Int
    let source_key: String
    let day_key: String?
    let frames: [Frame]
    let sample: Sample?
}

struct Track {
    let id: Int
    let observation: VNDetectedObjectObservation
}

func arguments() -> (String, String)? {
    let args = CommandLine.arguments
    guard args.count == 5, args[1] == "--request", args[3] == "--output" else { return nil }
    return (args[2], args[4])
}

func isJSONBool(_ value: Any) -> Bool {
    guard let number = value as? NSNumber else { return false }
    return CFGetTypeID(number) == CFBooleanGetTypeID()
}

func nonNegativeInt(_ value: Any) -> Bool {
    guard !isJSONBool(value), let value = value as? Int else { return false }
    return value >= 0
}

func normalizedBox(_ value: Any) -> Bool {
    guard let values = value as? [Any], values.count == 4 else { return false }
    let numbers = values.compactMap { item -> Double? in
        guard !isJSONBool(item), let number = item as? NSNumber else { return nil }
        let value = number.doubleValue
        return value.isFinite ? value : nil
    }
    guard numbers.count == 4 else { return false }
    return numbers[0] >= 0 && numbers[0] < 1 && numbers[1] >= 0 && numbers[1] < 1
        && numbers[2] > 0 && numbers[2] <= 1 && numbers[3] > 0 && numbers[3] <= 1
        && numbers[0] + numbers[2] <= 1 && numbers[1] + numbers[3] <= 1
}

func validRequest(_ data: Data) -> Bool {
    guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
    let allowed = Set(["schema_version", "source_key", "day_key", "frames", "sample"])
    let required = Set(["schema_version", "source_key", "day_key", "frames"])
    guard Set(root.keys).isSubset(of: allowed), required.isSubset(of: Set(root.keys)),
          !isJSONBool(root["schema_version"] as Any), (root["schema_version"] as? Int) == 1,
          let source = root["source_key"] as? String, !source.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
          root["day_key"] is NSNull || root["day_key"] == nil || ((root["day_key"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty == false),
          let frames = root["frames"] as? [[String: Any]], !frames.isEmpty else { return false }
    var seen = Set<Int>()
    for frame in frames {
        guard Set(frame.keys) == Set(["image_path", "frame_index"]),
              let path = frame["image_path"] as? String, !path.isEmpty,
              nonNegativeInt(frame["frame_index"] as Any), let index = frame["frame_index"] as? Int,
              seen.insert(index).inserted else { return false }
    }
    if let sample = root["sample"] {
        guard let sample = sample as? [String: Any], Set(sample.keys) == Set(["image_path", "box"]),
              let path = sample["image_path"] as? String, !path.isEmpty, normalizedBox(sample["box"] as Any) else { return false }
    }
    return true
}

func readImage(_ path: String) -> CGImage? {
    guard FileManager.default.isReadableFile(atPath: path),
          let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil) else { return nil }
    return CGImageSourceCreateImageAtIndex(source, 0, nil)
}

func imageRect(_ image: CGImage, _ box: CGRect) -> CGRect {
    let width = CGFloat(image.width), height = CGFloat(image.height)
    return CGRect(x: box.minX * width, y: (1 - box.maxY) * height, width: box.width * width, height: box.height * height).integral
}

func crop(_ image: CGImage, _ box: CGRect) -> CGImage? {
    let rect = imageRect(image, box).intersection(CGRect(x: 0, y: 0, width: image.width, height: image.height))
    guard !rect.isNull, rect.width >= 1, rect.height >= 1 else { return nil }
    return image.cropping(to: rect)
}

func featurePrint(_ image: CGImage) -> VNFeaturePrintObservation? {
    let request = VNGenerateImageFeaturePrintRequest()
    let handler = VNImageRequestHandler(cgImage: image, options: [:])
    guard (try? handler.perform([request])) != nil else { return nil }
    return request.results?.first as? VNFeaturePrintObservation
}

func distance(_ sample: VNFeaturePrintObservation?, _ person: CGImage) -> Double? {
    guard let sample, let candidate = featurePrint(person) else { return nil }
    var measured: Float = 0
    guard (try? sample.computeDistance(&measured, to: candidate)) != nil, measured.isFinite else { return nil }
    return Double(measured)
}

func meanRGB(_ image: CGImage, _ box: CGRect) -> (Double, Double, Double)? {
    guard let body = crop(image, box) else { return nil }
    let width = min(body.width, 64), height = min(body.height, 64)
    guard width > 0, height > 0 else { return nil }
    var pixels = [UInt8](repeating: 0, count: width * height * 4)
    let rendered = pixels.withUnsafeMutableBytes { buffer in
        CGContext(data: buffer.baseAddress, width: width, height: height, bitsPerComponent: 8,
                  bytesPerRow: width * 4, space: CGColorSpaceCreateDeviceRGB(),
                  bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)
    }
    guard let context = rendered else { return nil }
    context.interpolationQuality = .low
    context.draw(body, in: CGRect(x: 0, y: 0, width: width, height: height))
    var red = 0, green = 0, blue = 0
    for offset in stride(from: 0, to: pixels.count, by: 4) {
        red += Int(pixels[offset]); green += Int(pixels[offset + 1]); blue += Int(pixels[offset + 2])
    }
    let count = Double(width * height)
    return (Double(red) / count, Double(green) / count, Double(blue) / count)
}

func colorName(_ rgb: (Double, Double, Double)?) -> String {
    guard let (red, green, blue) = rgb else { return "unknown" }
    let maximum = max(red, green, blue), minimum = min(red, green, blue)
    if maximum < 58 { return "black" }
    if minimum > 205 { return "white" }
    if maximum - minimum < 28 { return "gray" }
    if red > green * 1.35 && red > blue * 1.35 { return "red" }
    if blue > red * 1.2 && blue > green * 1.1 { return "blue" }
    if green > red * 1.25 && green > blue * 1.15 { return "green" }
    if red > blue * 1.5 && green > blue * 1.25 { return "yellow" }
    if red > green * 1.25 && green > blue * 1.1 { return "orange" }
    return "unknown"
}

func clothingCues(_ image: CGImage, _ box: CGRect) -> [String] {
    let lower = CGRect(x: box.minX, y: box.minY, width: box.width, height: box.height * 0.38)
    let torso = CGRect(x: box.minX, y: box.minY + box.height * 0.38, width: box.width, height: box.height * 0.62)
    return ["torso:\(colorName(meanRGB(image, torso)))", "lower:\(colorName(meanRGB(image, lower)))"]
}

func intersectionOverUnion(_ first: CGRect, _ second: CGRect) -> CGFloat {
    let intersection = first.intersection(second)
    guard !intersection.isNull else { return 0 }
    let union = first.width * first.height + second.width * second.height - intersection.width * intersection.height
    return union > 0 ? intersection.width * intersection.height / union : 0
}

func overlapping(_ boxes: [VNHumanObservation], _ index: Int) -> Bool {
    boxes.enumerated().contains { otherIndex, other in
        otherIndex != index && intersectionOverUnion(boxes[index].boundingBox, other.boundingBox) > 0
    }
}

guard let paths = arguments() else { exit(2) }
try? FileManager.default.removeItem(atPath: paths.1)
guard let input = try? Data(contentsOf: URL(fileURLWithPath: paths.0)), validRequest(input),
      let request = try? JSONDecoder().decode(Request.self, from: input), request.schema_version == 1 else { exit(2) }

let samplePrint: VNFeaturePrintObservation?
if let sample = request.sample {
    guard let image = readImage(sample.image_path), sample.box.count == 4 else { exit(3) }
    let box = CGRect(x: sample.box[0], y: 1 - sample.box[1] - sample.box[3], width: sample.box[2], height: sample.box[3])
    guard let selected = crop(image, box) else { exit(3) }
    samplePrint = featurePrint(selected)
} else {
    samplePrint = nil
}

var observations: [[String: Any]] = []
var activeTracks: [Track] = []
var nextTrack = 1
var previousFrame: Int?
var tracker = VNSequenceRequestHandler()
for frame in request.frames {
    if previousFrame != frame.frame_index - 1 {
        activeTracks.removeAll()
        tracker = VNSequenceRequestHandler()
    }
    previousFrame = frame.frame_index
    guard frame.frame_index >= 0, let image = readImage(frame.image_path) else { exit(3) }
    var tracked: [Track] = []
    if !activeTracks.isEmpty {
        let requests = activeTracks.map { VNTrackObjectRequest(detectedObjectObservation: $0.observation) }
        if (try? tracker.perform(requests, on: image)) != nil {
            for (index, request) in requests.enumerated() {
                if let result = request.results?.first as? VNDetectedObjectObservation, result.confidence > 0 {
                    tracked.append(Track(id: activeTracks[index].id, observation: result))
                }
            }
        }
    }
    let peopleRequest = VNDetectHumanRectanglesRequest()
    peopleRequest.upperBodyOnly = false
    let peopleHandler = VNImageRequestHandler(cgImage: image, options: [:])
    guard (try? peopleHandler.perform([peopleRequest])) != nil else { exit(4) }
    let people = peopleRequest.results ?? []
    let candidates = people.map { person in tracked.filter { intersectionOverUnion($0.observation.boundingBox, person.boundingBox) >= 0.15 } }
    var nextTracks: [Track] = []
    for (index, person) in people.enumerated() {
        if overlapping(people, index) { continue }
        let candidatesForPerson = candidates[index]
        let assigned: Track?
        if candidatesForPerson.count == 1,
           candidates.filter({ $0.contains(where: { $0.id == candidatesForPerson[0].id }) }).count == 1 {
            assigned = candidatesForPerson[0]
        } else {
            assigned = nil
        }
        let trackID = assigned?.id ?? nextTrack
        if assigned == nil { nextTrack += 1 }
        nextTracks.append(Track(id: trackID, observation: VNDetectedObjectObservation(boundingBox: person.boundingBox)))
        let movement: String? = {
            guard let old = activeTracks.first(where: { $0.id == trackID }) else { return nil }
            let previous = old.observation.boundingBox
            let delta = hypot(previous.midX - person.boundingBox.midX, previous.midY - person.boundingBox.midY)
            return delta >= 0.015 ? "visible_movement" : nil
        }()
        let personCrop = crop(image, person.boundingBox)
        let featureDistance = personCrop.flatMap { distance(samplePrint, $0) }
        observations.append([
            "frame_index": frame.frame_index,
            "box": [person.boundingBox.origin.x, person.boundingBox.origin.y, person.boundingBox.width, person.boundingBox.height],
            "track_id": "track-\(trackID)",
            "visible_cues": clothingCues(image, person.boundingBox),
            "feature_distance": featureDistance ?? NSNull(),
            "action": movement ?? NSNull(),
        ])
    }
    activeTracks = nextTracks
}

let result: [String: Any] = ["schema_version": 1, "source_key": request.source_key, "day_key": request.day_key ?? NSNull(),
                             "processed_frames": request.frames.count, "observations": observations]
guard JSONSerialization.isValidJSONObject(result),
      let data = try? JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]) else { exit(5) }
do { try data.write(to: URL(fileURLWithPath: paths.1), options: .atomic) } catch { exit(6) }
