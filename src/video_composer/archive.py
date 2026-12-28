"""Resumable, local trip index and validated analysis checkpoints."""

from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import subprocess

from . import pipeline
from .model import Source, Scene, CutList, FPS, SCHEMA_VERSION, build_cut_list, validate_cut_list
from .moments import protected_windows, sample_windows
from .outfits import Appearance
from .review import ReviewAsset, validate_evidence, isolation_profile_digest
from .verify import hash_file
from .trip_media import JPEG, groups, probe_photo, photo_plan, insert_photos


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read(path):
    try:
        if path.is_symlink():
            return {}
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def stamp(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


class TripCache:
    """Cache metadata only. Selected photo clips belong to the export attempt."""

    def __init__(self, root):
        self.root = root.resolve()
        self.cache = self.root / "cache"
        self.cache.mkdir(exist_ok=True, mode=0o700)
        if self.cache.is_symlink() or not self.cache.is_dir():
            raise ValueError("Expected a private local cache directory")
        self.counts = {"probes_reused": 0, "outfits_reused": 0, "review_reused": 0, "review_completed": 0}
        self.items = []
        self.moments = ()
        self.group = None
        self.photo_mode = "off"
        self.photos = ()
        self.details = {}
        self.target = 0
        self.quality = False

    def _path(self, kind, identity):
        return self.cache / (kind + "-" + digest(identity) + ".json")

    def _probe(self, path, tool):
        before = stamp(path)
        key = [1, str(path), before, tool]
        slot = self._path("probe", key)
        cached = read(slot)
        if cached.get("key") == key:
            try:
                media = Source.from_dict(cached["source"])
                if (
                    media.resolved_path == str(path)
                    and media.sha256
                    and media.duration_frames > 0
                    and (media.size, media.mtime_ns) == tuple(before[2:4])
                    and digest(cached["source"]) == cached["digest"]
                ):
                    self.counts["probes_reused"] += 1
                    return media
            except (KeyError, ValueError, TypeError):
                pass
        probe = probe_photo if path.suffix.lower() in JPEG else pipeline._probe_video
        media = probe(tool, path)
        media = replace(media, sha256=hash_file(path))
        if before != stamp(path):
            raise ValueError("Source changed during indexing")
        data = media.to_dict()
        pipeline.write_json_atomic(slot, dict(source=data, key=key, digest=digest(data)))
        return media

    def index(self, source, ffprobe):
        source = source.resolve(strict=True)
        if source == self.root or self.root in source.parents or source in self.root.parents:
            raise ValueError("Trip output must be separate from sources.")
        self.items = []
        seen = {}
        catalog = []

        def skip(path, reason):
            self.items.append(dict(path=str(path), status="skipped", reason=reason))

        def inaccessible(exc):
            skip(exc.filename, str(exc))

        for folder, dirs, files in os.walk(source, followlinks=False, onerror=inaccessible):
            parent = Path(folder)
            dirs.sort()
            for sub in list(dirs):
                child = parent / sub
                if child.is_symlink() or sub.startswith("."):
                    dirs.remove(sub)
                    skip(child, "symlink" if child.is_symlink() else "hidden_directory")
            for filename in sorted(files):
                path = parent / filename
                if path.is_symlink():
                    skip(path, "symlink")
                    continue
                photo = path.suffix.lower() in JPEG
                if photo and self.photo_mode == "off" and not filename.startswith("."):
                    skip(path, "photo_disabled")
                    continue
                if filename.startswith(".") or (not photo and path.suffix.lower() not in pipeline.VIDEO_EXTENSIONS):
                    skip(path, "unsupported_or_hidden")
                    continue
                try:
                    if not path.is_file():
                        skip(path, "not_regular")
                        continue
                    media = self._probe(path, ffprobe)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    skip(path, str(exc))
                    continue
                if media.sha256 in seen:
                    skip(path, "duplicate_of " + seen[media.sha256])
                    continue
                seen[media.sha256] = str(path)
                catalog.append(media)
                self.items.append(dict(status="photo" if photo else "indexed", **media.to_dict()))
        included, self.details = groups(catalog, self.group, self.moments, self.target)
        selected = {s.sha256 for s in included}
        for item in self.items:
            if item["status"] in ("indexed", "photo") and item["sha256"] not in selected:
                item.update(status="skipped", reason="other_group")
        self.photos = tuple(m for m in included if m.path.suffix.lower() in JPEG)
        self.catalog = tuple(m for m in included if m.path.suffix.lower() not in JPEG)
        self.catalog_digest = digest([m.to_dict() for m in self.catalog])
        pipeline.write_json_atomic(
            self.root / "index.json",
            dict(schema_version=1, source=str(source), catalog_digest=self.catalog_digest, files=self.items,
                 **self.details),
        )
        return self.catalog

    def prepare_cut(self, request, target):
        reserved = sum(b - a for a, b in protected_windows(self.catalog, self.moments))
        photos = photo_plan(self.photos, target, sum(s.duration_frames for s in self.catalog), reserved)
        remaining = target - sum(length for _, length in photos)
        cut = self.local_cut(remaining, request=request) if remaining else None
        if photos:
            cut, evidence = insert_photos(cut, photos, target, request.work_dir / "photos",
                                          request.ffmpeg_path, self.photo_mode)
            pipeline.write_json_atomic(request.work_dir / "photos.json", dict(photos=evidence))
        return cut

    def local_cut(self, target, *, request=None):
        """Sample the whole archive by time when there is no semantic analysis."""
        catalog = sorted(
            self.catalog, key=lambda s: (s.capture_day is None, s.capture_day or 0, s.resolved_path)
        )
        total = sum(s.duration_frames for s in catalog)
        if total < target or (not self.quality and not self.moments and total <= target * 5 // 4):
            return build_cut_list(catalog, target)
        protected = protected_windows(catalog, self.moments)
        windows = sample_windows(total, target, protected)
        if self.quality:
            from .quality import screen
            windows, audit = screen(request.ffmpeg_path, catalog, windows, protected, self.cache)
            pipeline.write_json_atomic(request.work_dir / "screening.json", audit)
        offset = at = window = 0
        scenes = []
        used = {}
        # Both lists are chronological. Keep a window active across a file
        # boundary and advance past it only after consuming its final frame.
        for media in catalog:
            limit = offset + media.duration_frames
            while window < len(windows) and windows[window][0] < limit:
                start, end = windows[window]
                a = max(0, start - offset)
                b = min(media.duration_frames, end - offset)
                path = media.resolved_path
                scenes.append(Scene(path, a, b, at, at + b - a, media.has_audio))
                used[path] = media
                at += b - a
                if end > limit:
                    break
                window += 1
            if window == len(windows):
                break
            offset = limit
        cut = CutList(SCHEMA_VERSION, FPS, target, tuple(scenes), tuple(used.values()))
        validate_cut_list(cut)
        return cut

    def outfits(self, request, excluded):
        specs = [s.to_dict() for s in request.outfit_specs]
        samples = [hash_file(s.sample_path) for s in request.outfit_specs if s.sample_path]
        self.outfit_key = digest(
            [
                2,
                specs,
                samples,
                pipeline._OUTFIT_CHUNK,
                pipeline._OUTFIT_PERIOD,
                pipeline._BURST,
                sorted((str(path), frame) for path, frame in excluded),
            ]
        )
        return pipeline._local_outfit_appearances(request, self.catalog, excluded, checkpoint=self)

    def _outfit_slot(self, source, chunk):
        return self._path("outfit", [self.outfit_key, source.to_dict(), chunk])

    def outfit_chunk(self, source, chunk, key):
        cached = read(self._outfit_slot(source, chunk))
        try:
            if digest(cached["rows"]) != cached["digest"]:
                return None
            rows = [Appearance(**dict(row, source_key=key)) for row in cached["rows"]]
            a = chunk * pipeline._OUTFIT_CHUNK
            b = min(a + pipeline._OUTFIT_CHUNK, source.duration_frames)
            if any(
                row.source_path != source.resolved_path
                or not a <= row.source_in_frame < row.source_out_frame <= b
                for row in rows
            ):
                return None
        except (ValueError, KeyError, TypeError):
            return None
        self.counts["outfits_reused"] += 1
        return rows

    def save_outfit_chunk(self, source, chunk, rows):
        data = [asdict(row) for row in rows]
        pipeline.write_json_atomic(self._outfit_slot(source, chunk), dict(rows=data, digest=digest(data)))

    def batch_slot(self, request, brief, samples):
        # Bind to content, the exact schedule, consent, prompt and isolation policy.
        # No simulation can ever seed a real provider checkpoint.
        return self._path(
            "batch",
            [
                1,
                brief,
                hash_file(request.review_approval),
                isolation_profile_digest(),
                request.review_runner is not None and request.review_runner is not subprocess.run,
                samples[0].source.sha256,
                [r.source_frame for r in samples],
            ],
        )

    def load_batch(self, slot, samples):
        cached = read(slot)
        try:
            if cached["digest"] != digest(cached["items"]):
                return None
            assets = tuple(
                ReviewAsset(
                    r.asset_id,
                    self.cache / (r.asset_id + ".jpg"),
                    r.source_frame * 1000 // pipeline.FPS,
                    r.source,
                    r.source_frame,
                )
                for r in samples
            )
            items = []
            for item in cached["items"]:
                i = item["index"]
                if type(i) is not int or not 0 <= i < len(assets):
                    return None
                items.append(dict(item["evidence"], asset_id=assets[i].asset_id))
            evidence = validate_evidence({"items": items}, assets)
        except (KeyError, ValueError, TypeError):
            return None
        self.counts["review_reused"] += 1
        return assets, evidence

    def save_batch(self, slot, samples, reply):
        positions = {r.asset_id: i for i, r in enumerate(samples)}
        items = [dict(index=positions[row.asset_id], evidence=row.to_dict()) for row in reply]
        pipeline.write_json_atomic(slot, dict(items=items, digest=digest(items)))
        self.counts["review_completed"] += 1
