"""Read-only comparison of verified, unpinned trip variants. No provider access."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import shutil

from .action import coverage, takes
from .archive import read
from .model import FPS
from .moments import Moment
from .pipeline import write_json_atomic
from .verify import verify_freshness, hash_file


def compare_cuts(before, after):
    unused = list(enumerate(before))
    changes = []
    for index, current in enumerate(after):
        matches = [(min(old.end, current.end)-max(old.start, current.start), n, old)
                   for n, old in unused if old.sha256 == current.sha256]
        overlap, n, old = max(matches, default=(0, None, None))
        if overlap <= 0:
            changes.append(dict(scene=index, change="replaced"))
            continue
        unused.remove((n, old))
        if (current.start, current.end) != (old.start, old.end):
            changes.append(dict(scene=index, old_scene=n, change="trimmed"))
        if index != n:
            changes.append(dict(scene=index, old_scene=n, change="reordered"))
    changes.extend(dict(old_scene=n, change="removed") for n, _ in unused)
    def timeline(items):
        return [[x.sha256, x.start, x.end] for x in items]
    return dict(identical=not changes, changes=changes, before=timeline(before), after=timeline(after),
                **{k: sum(c["change"] == k for c in changes)
                   for k in ("trimmed", "replaced", "reordered", "removed")})


def explain_edit(before, after, decisions, stats):
    diff = compare_cuts(before, after)
    selected = {(row["sha256"], row["selected_start"], row["selected_end"]): (key, row)
                for key, row in decisions.items() if "selected_start" in row}
    evidence = []
    for index, clip in enumerate(after):
        match = selected.get((clip.sha256, clip.start, clip.end))
        if match:
            key, row = match
            evidence.append(dict(scene=index, candidate_id=key, reason=row["reason"],
                                 action=row["action"], scores=row.get("scores", {}),
                                 context_frames=row.get("context_frames", [0, 0]),
                                 evidence_ids=row["evidence_ids"]))
    if stats and len(evidence) != len(after):
        raise ValueError("Missing evidence for a selected scene")
    diff["selection"] = evidence
    diff["impact"] = ("no_analysis" if not evidence else
                      "scored_same_edit" if diff["identical"] else "changed_edit")
    return diff


def score_events(clips, labels, observations, samples, decisions=None):
    """All views of a labelled event share a denominator. All ranges are half open."""
    events = labels.get("events", [])
    results = {}
    duplicates = false_falls = violations = 0
    for event in events:
        views = event["views"]
        if not views or event["id"] in results:
            raise ValueError("Invalid or repeated event")
        recognized = sampled = complete = near_peak = recovery = False
        hits = set()
        for v in views:
            start, peak, end = (v[k] for k in ("start", "peak", "end"))
            if not (all(type(f) is int for f in (start, peak, end)) and 0 <= start <= peak < end):
                raise ValueError("Invalid labelled interval")
            sha = v["sha256"]
            sampled |= any(b["sha256"] == sha and any(start <= n < end for n in b["frames"])
                           for b in samples)
            near_peak |= any(b["sha256"] == sha and any(start <= n < end and abs(n-peak) <= FPS//3
                                                       for n in b["frames"]) for b in samples)
            recognized |= any(r["sha256"] == sha and r["action"] == event["action"]
                              and r["start"] <= peak < r["end"] for r in observations or [])
            hits.update(i for i, c in enumerate(clips) if c.sha256 == sha and c.start <= peak < c.end)
            complete |= coverage(clips, Moment(sha, start, end)) == "covered"
            recovery |= any(c.sha256 == sha and c.start <= peak and c.end >= end for c in clips)
        duplicates += max(0, len(hits)-1)
        stage = ("complete" if complete else "trimmed" if hits else "not_selected" if observations is None
                 else "not_sampled" if not sampled else "unrecognized" if not recognized else "ranked_out")
        if stage == "ranked_out" and decisions:
            reasons = [r["reason"] for r in decisions.values() for v in views
                       if r["sha256"] == v["sha256"] and r["start"] <= v["peak"] < r["end"]
                       and r.get("action") == event["action"]]
            if reasons and all(s == reasons[0] for s in reasons):
                stage = reasons[0]
        results[event["id"]] = dict(sampled=sampled, near_peak=near_peak, recognized=recognized,
                                     included=bool(hits), recovery=recovery, complete=complete, stage=stage)
    false_selected = 0
    negatives = labels.get("negative", [])
    for negative in negatives:
        def overlap(sha, lo, hi):
            return (sha == negative["sha256"] and hi > negative["start"] and lo < negative["end"])
        selected = any(overlap(c.sha256, c.start, c.end) for c in clips)
        falls = [r for r in observations or [] if r["action"] == "fall"
                 and overlap(r["sha256"], r["start"], r["end"])]
        false_falls += int(bool(falls))
        false_selected += int(any(c.sha256 == r["sha256"]
                                  and max(c.start, r["start"], negative["start"])
                                  < min(c.end, r["end"], negative["end"])
                                  for c in clips for r in falls))
        violations += int(selected and negative.get("forbidden", False))
    def fraction(name):
        if not results or (observations is None and name in ("recognized", "sampled", "near_peak")):
            return None
        return [sum(int(r[name]) for r in results.values()), len(results)]
    evaluated = observations is not None and bool(negatives)
    return dict(events=results, duplicates=duplicates if results else None,
                false_falls=false_falls if evaluated else None,
                false_selected=false_selected if evaluated else None,
                violations=violations if negatives else None,
                **{k: fraction(k) for k in ("sampled", "near_peak", "recognized", "included",
                                           "recovery", "complete")})


def checked_sources(index):
    """Include unused clips, since a missing alternative can change the edit."""
    indexed = {}
    for row in index["files"]:
        if row["status"] != "indexed":
            continue
        path = Path(row["path"])
        if not path.is_absolute() or path.is_symlink() or not path.is_file() or hash_file(path) != row["sha256"]:
            raise ValueError("Changed comparison source")
        indexed[row["sha256"]] = row["duration_frames"]
    return indexed


def _job(root):
    root = root.resolve(strict=True)
    report, recipe, index = (read(root/name) for name in ("run-report.json", "trip.json", "index.json"))
    if (report.get("status") != "verified" or recipe.get("moments") or report.get("edit")
            or report.get("catalog_digest") != index.get("catalog_digest")):
        raise ValueError("Expected a verified trip without pins or subsequent edits")
    attempt = Path(report["attempt"])
    if attempt.parent != root or attempt.is_symlink() or not attempt.name.startswith("attempt-"):
        raise ValueError("Invalid attempt directory")
    project, movie = attempt/"first-film.osp", attempt/"first-film.mp4"
    verified = read(attempt/"report.json")
    verify_freshness(project, movie, verified)
    cut = read(attempt/"cut-list.json")
    if (cut["scenes"] != verified["scenes"] or cut["sources"] != verified["sources"]
            or cut["run_id"] != verified["run_id"] or cut["target_frames"] != verified["actual_frames"]
            or verified["actual_frames"] != recipe["seconds"]*FPS):
        raise ValueError("Changed cut list")
    clips = list(takes(cut))
    indexed = checked_sources(index)
    if any(c.sha256 not in indexed for c in clips):
        raise ValueError("Unknown selected source")
    data = read(attempt/"vision-observations.json")
    schedule = read(attempt/"vision-sampling.json")
    decisions = read(attempt/"vision-decisions.json").get("decisions", {})
    mode = recipe.get("selection", "quality")
    if mode == "vision" and "events" not in data:
        raise ValueError("Missing vision evidence")
    metrics = dict(mode=mode, seconds=report["processing_seconds"], stats=report.get("vision", {}),
                   client_peak_bytes=report.get("client_peak_bytes"), server_peak_bytes=None,
                   reused_export=report["reused_export"], model=data.get("model"), revision=data.get("revision"))
    return dict(movie=movie, clips=clips, observations=data.get("events"), decisions=decisions,
                samples=schedule.get("base", [])+schedule.get("refined", []), metrics=metrics,
                fingerprint=(indexed, recipe["seconds"], recipe.get("group"), cut["fps"]),
                topic=recipe.get("analysis_brief"), rules=recipe.get("vision", {}).get("rules", {}))


def blind_order(jobs, output):
    private = output/"blind-key.json"
    copies = output/"watch"
    copies.mkdir(mode=0o700)
    order = list(range(len(jobs)))
    random.SystemRandom().shuffle(order)
    key = {}
    for index, original in enumerate(order, 1):
        name = f"film-{index}.mp4"
        path = copies/name
        shutil.copyfile(jobs[original]["movie"], path)
        if hash_file(path) != hash_file(jobs[original]["movie"]):
            raise ValueError("Blind copy changed")
        key[name] = original
    write_json_atomic(private, key)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--variant", type=Path, action="append", required=True)
    parser.add_argument("--labels", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--blind", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not 1 <= len(args.variant) <= 2:
            raise ValueError("Supply one or two variants.")
        jobs = [_job(root) for root in [args.baseline, *args.variant]]
        if (jobs[0]["metrics"]["mode"] != "quality"
                or any(j["fingerprint"] != jobs[0]["fingerprint"] for j in jobs)
                or any(j["metrics"]["mode"] != "vision" or j["topic"] != jobs[1]["topic"]
                       or j["rules"] != jobs[1]["rules"] for j in jobs[1:])):
            raise ValueError("Expected matching quality and vision jobs with the same media and settings.")
        labels = json.loads(args.labels.read_text()) if args.labels else {}
        indexed = jobs[0]["fingerprint"][0]
        for v in [v for e in labels.get("events", []) for v in e["views"]] + labels.get("negative", []):
            if not 0 <= v["start"] < v["end"] <= indexed[v["sha256"]]:
                raise ValueError("Invalid reference interval")
        result = []
        for j in jobs:
            result.append(dict(metrics=j["metrics"], diff=explain_edit(
                jobs[0]["clips"], j["clips"], j["decisions"], j["metrics"]["stats"]),
                               score=score_events(j["clips"], labels, j["observations"], j["samples"],
                                                  j["decisions"])))
        args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
        write_json_atomic(args.output/"comparison.json", dict(versions=result))
        if args.blind:
            blind_order(jobs, args.output)
        print(json.dumps(dict(verified_versions=len(result), blind=args.blind)))
        return 0
    except (KeyError, ValueError, RuntimeError, TypeError, OSError) as exc:
        parser.error(str(exc))
