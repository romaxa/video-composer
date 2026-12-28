"""Score only explicitly annotated, held-out frames using local appearance intervals."""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys

from .archive import read
from .outfits import UNKNOWN_PARTICIPANT
from .pipeline import write_json_atomic
from .verify import verify_freshness, hash_file


def score_frames(samples, files, rows, labels, sample_sources):
    if not isinstance(samples, list) or not samples or not labels:
        raise ValueError("Expected a non-empty list of labelled frames and outfit labels.")

    def empty():
        return {label: dict(tp=0, fp=0, fn=0) for label in sorted(labels)}

    totals = empty()
    categories = defaultdict(empty)
    seen = set()
    unknown = 0
    for sample in samples:
        frame = sample["frame"]
        path = sample["source_path"]
        people = sample["participants"]
        case = sample.get("case", "general")
        if path not in files or path in sample_sources:
            raise ValueError("Use only indexed videos that were not used as outfit samples.")
        if type(frame) is not int or not 0 <= frame < files[path] or (path, frame) in seen:
            raise ValueError("Invalid or repeated test frame.")
        if not isinstance(people, list) or not set(people) <= labels or len(set(people)) != len(people):
            raise ValueError("Expected known, distinct participant labels.")
        if not isinstance(case, str) or not case.strip():
            raise ValueError("Invalid test case.")
        seen.add((path, frame))
        observed = {
            r["participant"]
            for r in rows
            if r["source_path"] == path and r["source_in_frame"] <= frame < r["source_out_frame"]
        }
        unknown += int(UNKNOWN_PARTICIPANT in observed)
        if observed - labels - {UNKNOWN_PARTICIPANT}:
            raise ValueError("Appearance list from a different roster.")
        truth = set(people)
        for counters in (totals, categories[case]):
            for name in labels:
                counters[name]["tp"] += int(name in truth and name in observed)
                counters[name]["fp"] += int(name not in truth and name in observed)
                counters[name]["fn"] += int(name in truth and name not in observed)
    return dict(
        annotated_frames=len(seen), unknown_frames=unknown, by_participant=totals, by_case=dict(categories)
    )


def evaluate(root, answers):
    job = read(root / "trip.json")
    report = read(root / "run-report.json")
    index = read(root / "index.json")
    if report.get("status") != "verified" or report.get("catalog_digest") != index.get("catalog_digest"):
        raise ValueError("A verified job matching the current index is required.")
    attempt = Path(report["attempt"]).resolve()
    if attempt.parent != root:
        raise ValueError("Invalid trip output folder.")
    export = read(attempt / "report.json")
    verify_freshness(attempt / "first-film.osp", attempt / "first-film.mp4", export)
    viewed = answers.get("reviewed_entire_archive")
    if type(viewed) is not bool:
        raise ValueError("Record whether you reviewed the entire archive.")
    result = dict(
        schema_version=1,
        attempt=attempt.name,
        reviewed_entire_archive=viewed,
        setup_seconds=report.get("setup_seconds"),
        processing_seconds=report["cumulative_processing_seconds"],
        actual_frames=export["actual_frames"],
    )
    specs = job.get("outfits", [])
    if specs:
        files = {item["path"]: item for item in index["files"] if item["status"] == "indexed"}
        held_out = set()
        for spec in specs:
            if spec.get("sample_path"):
                source = read(Path(spec["sample_path"] + ".json")).get("source_path")
                if source not in files:
                    raise ValueError("Provide the indexed origin of every sample before scoring.")
                held_out.add(source)
        checked = set()
        for sample in answers["frames"]:
            path = sample["source_path"]
            if path not in files or path in held_out:
                raise ValueError("Test clip must be an indexed non-reference source.")
            if path not in checked and hash_file(Path(path)) != files[path]["sha256"]:
                raise ValueError("Test source changed after indexing.")
            checked.add(path)
        rows = read(attempt / "appearance-list.json")["appearances"]
        result["outfits"] = score_frames(
            answers["frames"],
            {p: r["duration_frames"] for p, r in files.items()},
            rows,
            {s["label"] for s in specs},
            held_out,
        )
    elif answers.get("frames"):
        raise ValueError("No outfit labels in this trip.")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", type=Path)
    parser.add_argument("answers", type=Path)
    args = parser.parse_args(argv)
    try:
        root = args.job.resolve(strict=True)
        result = evaluate(root, read(args.answers))
        dest = root / "pilot-report.json"
        if dest == args.answers.resolve():
            raise ValueError("Choose a separate file for the observations.")
        write_json_atomic(dest, result)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    except (OSError, KeyError, ValueError, TypeError, RuntimeError) as exc:
        print(f"Проверка остановлена. {exc}", file=sys.stderr)
        return 1
