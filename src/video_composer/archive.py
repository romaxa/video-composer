"""Resumable, local trip index and validated analysis checkpoints."""

from __future__ import annotations

from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import uuid

from . import pipeline
from .model import Source, Scene, CutList, FPS, SCHEMA_VERSION, build_cut_list, validate_cut_list
from .moments import protected_windows, sample_windows
from .outfits import Appearance, OutfitPolicy, UNKNOWN_PARTICIPANT, validate_appearances
from .recovery import ArchiveUnavailable, SourceGuard, check_root, progress, read_source, source_hash, stamp
from .review import ReviewAsset, ReviewFailure, _evidence_schema, read_review_json, review_context, validate_evidence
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


class _UnreadableMedia(ValueError):
    """An isolated source error. Failure to publish a checkpoint is fatal."""


def decoder_identity(ffmpeg):
    executable = Path(ffmpeg).resolve(strict=True)
    before = stamp(executable)
    version = subprocess.run([str(executable), "-version"], capture_output=True, check=True,
                             timeout=10).stdout.partition(b"\n")[0].decode(errors="replace")
    if before != stamp(executable):
        raise ValueError("Decoder changed during version check.")
    return [str(ffmpeg), str(executable), before, version]


def _snapshot(source, work, photo_mode):
    """Return deterministic, non-following entries and the stamps for this pass."""
    entries = []

    def inaccessible(exc):
        check_root(source, work)
        if Path(exc.filename) == source:
            raise exc
        entries.append((Path(exc.filename), str(exc), None))

    for folder, dirs, files in os.walk(source, followlinks=False, onerror=inaccessible):
        parent = Path(folder)
        progress()
        dirs.sort()
        for name in list(dirs):
            child = parent / name
            link = child.is_symlink()
            if link or name.startswith("."):
                dirs.remove(name)
                entries.append((child, "symlink" if link else "hidden_directory", None))
        for name in sorted(files):
            path = parent / name
            photo = path.suffix.lower() in JPEG
            reason = before = None
            try:
                if path.is_symlink():
                    reason = "symlink"
                elif photo and photo_mode == "off" and not name.startswith("."):
                    reason = "photo_disabled"
                elif name.startswith(".") or (not photo and path.suffix.lower() not in pipeline.VIDEO_EXTENSIONS):
                    reason = "unsupported_or_hidden"
                elif not path.is_file():
                    check_root(source, work)
                    reason = "not_regular"
                elif path.resolve(strict=True) != path:
                    reason = "symlink"
                else:
                    before = stamp(path)
            except OSError as exc:
                check_root(source, work)
                reason = str(exc)
            entries.append((path, reason, before))
            progress()
    return entries


def _media_data(media):
    # Already canonicalized in the worker. Source.to_dict would resolve again.
    data = asdict(media)
    data["path"] = str(media.path)
    if media.capture_day is None:
        del data["capture_day"]
    return data


class _IndexedSource(Source):
    """Canonical paths were resolved by the bounded inventory worker."""

    @property
    def resolved_path(self):
        return str(self.path)


class TripCache:
    """Cache metadata only. Selected photo clips belong to the export attempt."""

    def __init__(self, root, *, guard=None):
        self.root = root.resolve()
        self.guard = guard
        self.inventory_complete = False
        self.processed = set()
        self.reused = {}
        self.cache = self.root / "cache"
        self.cache.mkdir(exist_ok=True, mode=0o700)
        if self.cache.is_symlink() or not self.cache.is_dir():
            raise ValueError("Expected a private local cache directory")
        self.counts = dict(probes_reused=0, outfits_reused=0, outfits_completed=0,
                           review_reused=0, review_completed=0, screen_completed=0, screen_reused=0)
        self.items = []
        self.moments = ()
        self.group = None
        self.photo_mode = "off"
        self.photos = ()
        self.details = {}
        self.target = 0
        self.quality = False
        self.review_context = None
        self.input_digest = None

    def cut_identity(self, request):
        from .quality import WIDTH, HEIGHT, RATE
        return digest(["trip-cut-v2", FPS, self.target, self.probe_version, WIDTH, HEIGHT, RATE,
                       decoder_identity(request.ffmpeg_path), self.input_digest, self.catalog_digest,
                       self.review_context, getattr(self, "review_preparation", None),
                       getattr(self, "review_schedule_digest", None), getattr(self, "manifest_digest", None),
                       self._outfit_key(request) if request.outfit_specs else None,
                       sorted((str(p), frame) for p, frame in self.excluded)])

    def _photo_plan(self):
        reserved = sum(b - a for a, b in protected_windows(self.catalog, self.moments))
        return photo_plan(self.photos, self.target, sum(s.duration_frames for s in self.catalog), reserved)

    def _cut_files(self, request):
        files = {"cut-list.json", "selection-trace.json"}
        photos = self._photo_plan() if self.photos else ()
        if photos:
            files.add("photos.json")
        if self.quality and sum(length for _, length in photos) < self.target:
            files.add("screening.json")
        if request.outfit_specs:
            files.add("appearance-list.json")
        if request.review_mode == "codex":
            files.update(("review.json", "candidates.json"))
        if self.vision:
            files.update(("vision-sampling.json", "vision-observations.json", "vision-decisions.json"))
        return files

    def save_pending_cut(self, request, run_id, appearances):
        folder = request.work_dir
        artifacts = {}
        for name in sorted(self._cut_files(request)):
            path = folder / name
            if path.is_symlink() or not path.is_file():
                raise ValueError("invalid_pending_cut")
            artifacts[name] = hash_file(path)
        pending = dict(schema_version=1, attempt=str(folder), run_id=run_id,
                       input_digest=self.input_digest, catalog_digest=self.catalog_digest,
                       cut_identity=self.cut_identity(request), artifacts=artifacts,
                       tracks=[row.track_id for row in appearances])
        pipeline.write_json_atomic(self.root / "pending-cut.json", {**pending, "checksum": digest(pending)})

    def load_pending_cut(self, request):
        from .vision_provider import parse_json
        path = self.root / "pending-cut.json"
        if not os.path.lexists(path):
            return None
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError
            pending = parse_json(path.read_bytes())
            checksum = pending.pop("checksum")
            if (set(pending) != {"schema_version", "attempt", "run_id", "input_digest",
                                 "catalog_digest", "cut_identity", "artifacts", "tracks"}
                    or not isinstance(pending["tracks"], list)
                    or not all(isinstance(pending[k], str) and re.fullmatch("[0-9a-f]{64}", pending[k])
                               for k in ("input_digest", "catalog_digest", "cut_identity"))
                    or type(pending["schema_version"]) is not int or pending["schema_version"] != 1
                    or checksum != digest(pending)
                    or str(uuid.UUID(pending["run_id"])) != pending["run_id"]):
                raise ValueError
            folder = Path(pending["attempt"])
            if (str(folder) != pending["attempt"] or folder.parent != self.root
                    or not re.fullmatch(r"attempt-[0-9]{3,5}", folder.name)
                    or folder.is_symlink() or not folder.is_dir()):
                raise ValueError
            if (pending["input_digest"] != self.input_digest or pending["catalog_digest"] != self.catalog_digest
                    or pending["cut_identity"] != self.cut_identity(request)):
                return None
            job = folder / "job.json"
            if job.is_symlink() or not job.is_file() or read(job).get("run_id") != pending["run_id"]:
                raise ValueError
            artifacts = pending["artifacts"]
            if not isinstance(artifacts, dict) or set(artifacts) != self._cut_files(request):
                raise ValueError
            data = {}
            for name, expected in artifacts.items():
                artifact = folder / name
                if artifact.is_symlink() or not artifact.is_file():
                    raise ValueError
                content = artifact.read_bytes()
                if hashlib.sha256(content).hexdigest() != expected:
                    raise ValueError
                data[name] = parse_json(content)
                if not isinstance(data[name], dict):
                    raise ValueError
            if any(data[name]["run_id"] != pending["run_id"]
                   for name in ("cut-list.json", "selection-trace.json")):
                raise ValueError
            return folder, data, pending["tracks"]
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise ValueError("invalid_pending_cut") from None

    def note_source(self, path, reused=None):
        if reused:
            self.reused.setdefault(str(path), set()).add(reused)
        if reused != "probe":
            self.processed.add(str(path))

    def processing(self):
        skipped = []
        duplicates = []
        indexed = []
        for row in self.items:
            if row["status"] in ("indexed", "photo"):
                indexed.append(row["path"])
            else:
                dest = duplicates if row["reason"].startswith("duplicate_of ") else skipped
                dest.append(dict(path=row["path"], reason=row["reason"]))
        return dict(indexed=indexed, processed=sorted(self.processed), duplicates=duplicates,
                    skipped=skipped, reused={path: sorted(kinds) for path, kinds in self.reused.items()})

    def _path(self, kind, identity):
        return self.cache / (kind + "-" + digest(identity) + ".json")

    def _probe(self, path, tool):
        before = self.stamps[path]
        key = [2, str(path), before, str(tool), self.probe_version]
        slot = self._path("probe", key)
        cached = read(slot)
        if cached.get("key") == key:
            try:
                media = Source.from_dict(cached["source"])
                if (
                    media.path == path and media.sha256 and media.duration_frames > 0
                    and (media.size, media.mtime_ns) == tuple(before[2:4])
                    and digest(cached["source"]) == cached["digest"]
                ):
                    self.counts["probes_reused"] += 1
                    self.note_source(path, "probe")
                    return media
            except (KeyError, ValueError, TypeError):
                pass

        def inspect():
            if path.resolve(strict=True) != path or stamp(path) != before:
                raise ValueError("Source changed before indexing")
            probe = probe_photo if path.suffix.lower() in JPEG else pipeline._probe_video
            media = replace(probe(tool, path), sha256=source_hash(path))
            if before != stamp(path):
                raise ValueError("Source changed during indexing")
            return media

        try:
            media = self.guard.read_source(inspect)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise _UnreadableMedia(str(exc) or "unreadable") from exc
        data = _media_data(media)
        pipeline.write_json_atomic(slot, dict(source=data, key=key, digest=digest(data)))
        return media

    def _collect(self, snapshot, ffprobe):
        seen, catalog = {}, []
        self.items = []
        self.reused.clear()
        self.counts["probes_reused"] = 0
        self.stamps = {path: before for path, _, before in snapshot if before}
        self.checksums = {}
        for path, reason, _ in snapshot:
            if not reason:
                try:
                    media = _IndexedSource(**asdict(self._probe(path, ffprobe)))
                    self.checksums[path] = media.sha256
                except _UnreadableMedia as exc:
                    reason = str(exc)
                else:
                    if media.sha256 in seen:
                        reason = "duplicate_of " + seen[media.sha256]
                    else:
                        seen[media.sha256] = str(path)
                        catalog.append(media)
                        status = "photo" if path.suffix.lower() in JPEG else "indexed"
                        self.items.append(dict(status=status, **_media_data(media)))
            if reason:
                self.items.append(dict(path=str(path), status="skipped", reason=reason))
        self.guard.check_root()
        included, self.details = groups(catalog, self.group, self.moments, self.target)
        selected = {s.sha256 for s in included}
        for item in self.items:
            if item["status"] in ("indexed", "photo") and item["sha256"] not in selected:
                item.update(status="skipped", reason="other_group")
        self.photos = tuple(m for m in included if m.path.suffix.lower() in JPEG)
        self.catalog = tuple(m for m in included if m.path.suffix.lower() not in JPEG)
        self.catalog_digest = digest([_media_data(m) for m in self.catalog])

    def index(self, source, ffprobe):
        self.inventory_complete = False
        if not self.guard:
            self.guard = SourceGuard(source, self.root)
        guard = self.guard
        guard.on_recovery = None
        if source != guard.source:
            raise ArchiveUnavailable("archive_changed")
        guard.check_root()
        self.probe_version = None
        if Path(ffprobe).is_absolute():
            version = subprocess.check_output([ffprobe, "-version"], stderr=subprocess.PIPE, timeout=10)
            self.probe_version = version.partition(b"\n")[0].decode(errors="replace")

        def snapshot():
            return _snapshot(source, self.root, self.photo_mode)

        while True:
            generation = guard.generation
            entries = guard.read_source(snapshot)
            self._collect(entries, ffprobe)
            confirmed = guard.read_source(snapshot)
            guard.check_root()
            if generation == guard.generation:
                if entries != confirmed:
                    raise ArchiveUnavailable("archive_changed")
                break
        pipeline.write_json_atomic(
            self.root / "index.json",
            dict(schema_version=1, source=str(source), source_identity=guard.expected,
                 inventory_complete=True, catalog_digest=self.catalog_digest, files=self.items,
                 **self.details),
        )
        self.inventory_complete = True
        self.snapshot = entries
        guard.stamps = self.stamps
        self.selection = self._selection()
        guard.known = self.items
        guard.on_recovery = self.recheck_catalog
        return self.catalog

    def _selection(self):
        return (self.catalog_digest, self.catalog, self.photos, self.group, self.photo_mode,
                self.target, tuple(self.moments), self.details.get("groups"))

    def recheck_catalog(self, *, publication=False):
        """Confirm the original complete walk without publishing a second index."""
        guard = self.guard

        def confirm():
            entries = _snapshot(guard.source, self.root, self.photo_mode)
            if publication and entries == self.snapshot:
                return check_root(guard.source, self.root) == guard.expected
            # Device and inode may change on remount. Check content even
            # when a replacement preserves file size and modification time.
            def inventory(rows):
                return [(path, reason, stamp and stamp[2:4]) for path, reason, stamp in rows]

            if inventory(entries) != inventory(self.snapshot):
                return False
            for path, expected in self.checksums.items():
                if source_hash(path) != expected:
                    return False
            if (entries != _snapshot(guard.source, self.root, self.photo_mode)
                    or check_root(guard.source, self.root) != guard.expected):
                return False
            return True if publication else {p: before for p, _, before in entries if before}

        if publication:
            if not guard.read_source(confirm) or self.selection != self._selection():
                raise ArchiveUnavailable("archive_changed")
            return
        while guard.window.remaining():
            try:
                unchanged = read_source(confirm, guard.window, heartbeat=False)
            except OSError:
                if not guard.window.wait():
                    break
            else:
                if unchanged is False or self.selection != self._selection():
                    raise ArchiveUnavailable("archive_changed")
                guard.stamps = unchanged
                return
        raise ArchiveUnavailable()

    def prepare_cut(self, request, target):
        reserved = sum(b - a for a, b in protected_windows(self.catalog, self.moments))
        photos = photo_plan(self.photos, target, sum(s.duration_frames for s in self.catalog), reserved)
        remaining = target - sum(length for _, length in photos)
        cut = self.local_cut(remaining, request=request) if remaining else None
        if photos:
            cut, evidence = insert_photos(cut, photos, target, request.work_dir / "photos",
                                          request.ffmpeg_path, self.photo_mode, guard=self.guard)
            for photo, _ in photos:
                self.note_source(photo.path)
            pipeline.write_json_atomic(request.work_dir / "photos.json", dict(photos=evidence))
        return cut

    def local_cut(self, target, *, request=None):
        """Sample the whole archive by time when there is no semantic analysis."""
        catalog = sorted(
            self.catalog, key=lambda s: (s.capture_day is None, s.capture_day or 0, s.resolved_path)
        )
        total = sum(s.duration_frames for s in catalog)
        if total < target or (not self.quality and not self.moments and total <= target * 5 // 4):
            return pipeline._guarded_source_read(self, lambda: build_cut_list(catalog, target))
        protected = protected_windows(catalog, self.moments)
        windows = sample_windows(total, target, protected)
        if self.quality:
            from .quality import screen
            windows, audit = screen(request.ffmpeg_path, catalog, windows, protected, self.cache,
                                    guard=self.guard, checkpoint=self)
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

    def _outfit_key(self, request):
        return digest([
            3, decoder_identity(request.ffmpeg_path), hash_file(Path(__file__).with_name("outfit_vision.swift")),
            OutfitPolicy().to_dict(), pipeline._OUTFIT_CHUNK, pipeline._OUTFIT_PERIOD, pipeline._BURST, FPS,
        ])

    def outfits(self, request, excluded):
        self.outfit_key = self._outfit_key(request)
        self.samples = {s.sample_path: pipeline._guarded_source_read(self, lambda: source_hash(s.sample_path))
                        for s in request.outfit_specs if s.sample_path}
        self.excluded = excluded
        return pipeline._local_outfit_appearances(request, self.catalog, excluded, checkpoint=self)

    def outfit_source(self, source, specs):
        self.labels = {s.label for s in specs} | {UNKNOWN_PARTICIPANT}
        self.outfit_source_key = digest([
            self.outfit_key, source.resolved_path, source.sha256, source.duration_frames, source.capture_day,
            [(s.to_dict(), self.samples.get(s.sample_path)) for s in specs],
        ])

    def _outfit_identity(self, source, chunk):
        first = chunk * pipeline._OUTFIT_CHUNK
        blocked = sorted(frame for path, frame in self.excluded
                         if path == source.path and first <= frame < first + pipeline._OUTFIT_CHUNK)
        return [self.outfit_source_key, chunk, blocked]

    def _validate_chunk(self, source, chunk, rows):
        a = chunk * pipeline._OUTFIT_CHUNK
        b = min(a + pipeline._OUTFIT_CHUNK, source.duration_frames)
        for row in rows:
            if (row.participant not in self.labels or row.source_path != source.resolved_path
                    or not a <= row.source_in_frame < row.source_out_frame <= b
                    or any((source.path, i) in self.excluded
                           for i in range(row.source_in_frame, row.source_out_frame))):
                raise ValueError("Appearance outside the requested outfit chunk.")
        # Multiple specs may nominate the same track before ambiguity resolution.
        validate_appearances(pipeline._merge_appearances(rows), self.catalog)

    def outfit_chunk(self, source, chunk, key):
        identity = self._outfit_identity(source, chunk)
        cached = read(self._path("outfit", identity))
        try:
            if (cached.get("key") != identity or not isinstance(cached["rows"], list)
                    or digest([identity, cached["rows"]]) != cached["digest"]):
                return None
            rows = [Appearance(**dict(row, source_key=key)) for row in cached["rows"]]
            self._validate_chunk(source, chunk, rows)
        except (ValueError, KeyError, TypeError):
            return None
        self.counts["outfits_reused"] += 1
        self.note_source(source.path, "outfit")
        return rows

    def save_outfit_chunk(self, source, chunk, rows):
        self._validate_chunk(source, chunk, rows)
        identity = self._outfit_identity(source, chunk)
        data = [asdict(row) for row in rows]
        pipeline.write_json_atomic(self._path("outfit", identity),
                                   dict(key=identity, rows=data, digest=digest([identity, data])))
        self.counts["outfits_completed"] += 1
        self.note_source(source.path)

    def bind_review_context(self, request, forbidden_roots=()):
        """Pin consent under the job lock. A cache entry never grants consent."""
        context = review_context(request.review_approval, request.review_codex_home,
                                 request.review_runner, forbidden_roots=forbidden_roots, guard=self.guard)
        path = self.cache / "review-context.json"
        binding = dict(schema_version=1, context_digest=context)
        if path.is_symlink() or path.exists():
            try:
                saved, _ = read_review_json(path, limit=1024)
            except (ValueError, OSError, RecursionError):
                raise ReviewFailure("approval_required") from None
            if saved != binding or type(saved["schema_version"]) is not int:
                raise ReviewFailure("approval_required")
        else:
            # Legacy slots omit the decoder/schema and only checksum the items.
            # The old audit has no receipt digest. Neither proves compatibility,
            # even when the current receipt happens to be approved.
            if (self.review_context is not None or any(self.cache.glob("batch-*.json"))
                    or any(self.root.glob("attempt-*/review-audit/*.json"))):
                raise ReviewFailure("approval_required")
            pipeline.write_json_atomic(path, binding)
        self.review_context = context
        self.review_preparation = digest([
            2, "jpeg-480-q4-no-metadata", FPS, decoder_identity(request.ffmpeg_path), _evidence_schema(),
        ])
        return context

    def batch_slot(self, request, brief, samples):
        if (not self.review_context or not 1 <= len(samples) <= 12
                or any(row.source != samples[0].source for row in samples)):
            raise ReviewFailure("invalid review batch")
        source = samples[0].source
        return self._path("batch", [
            self.review_context, self.review_preparation, brief, source.sha256, source.duration_frames,
            [(row.source_frame, row.kind, row.window_index) for row in samples],
        ])

    def _review_assets(self, samples):
        return tuple(
            ReviewAsset(r.asset_id, self.cache / (r.asset_id + ".jpg"), r.source_frame * 1000 // FPS,
                        r.source, r.source_frame)
            for r in samples
        )

    def load_batch(self, slot, samples):
        try:
            cached, _ = read_review_json(slot, limit=64 * 1024 * 1024)
            if (not isinstance(cached, dict) or set(cached) != {"items", "digest"}
                    or not isinstance(cached["items"], list)
                    or cached["digest"] != digest([slot.name, cached["items"]])):
                return None
            assets = self._review_assets(samples)
            items = []
            for item in cached["items"]:
                if (not isinstance(item, dict) or set(item) != {"index", "evidence"}
                        or not isinstance(item["evidence"], dict) or "asset_id" in item["evidence"]):
                    return None
                i = item["index"]
                if type(i) is not int or not 0 <= i < len(assets):
                    return None
                items.append(dict(item["evidence"], asset_id=assets[i].asset_id))
            evidence = validate_evidence({"items": items}, assets)
        except (OSError, KeyError, ValueError, TypeError, RecursionError):
            return None
        self.counts["review_reused"] += 1
        for sample in samples:
            self.note_source(sample.source.path, "review")
        return assets, evidence

    def save_batch(self, slot, samples, reply):
        rows = validate_evidence({"items": [row.to_dict() for row in reply]}, self._review_assets(samples))
        positions = {r.asset_id: i for i, r in enumerate(samples)}
        items = []
        for row in rows:
            evidence = row.to_dict()
            items.append(dict(index=positions[evidence.pop("asset_id")], evidence=evidence))
        pipeline.write_json_atomic(slot, dict(items=items, digest=digest([slot.name, items])))
        self.counts["review_completed"] += 1
        for sample in samples:
            self.note_source(sample.source.path)
