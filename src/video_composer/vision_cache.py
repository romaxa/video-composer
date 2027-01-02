"""Verified observations are portable between topics. Permissions never are."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import stat

from .archive import decoder_identity, digest, read, stamp
from .model import FPS
from .pipeline import write_json_atomic
from .sampling import LocalEventCue
from .vision_provider import PROMPT, VisionError, validate_reply, parse_json


def vision_digest(profile, ffmpeg, config):
    return digest([2, profile.to_dict(), str(ffmpeg), stamp(Path(ffmpeg)), "jpeg-480-q4-30fps",
                   config["sampling"], PROMPT])


class Budget:
    """Reserve before I/O under the job lock. Interrupted calls still cost one."""
    @staticmethod
    def create(root, limit):
        """Pin this fresh job's counter before publishing its recipe."""
        path = root/"vision-budget.json"
        if os.path.lexists(path) or type(limit) is not int or limit <= 0:
            raise VisionError("invalid_budget")
        binding = dict(version=1, job_id=os.urandom(16).hex())
        write_json_atomic(path, dict(used=0, limit=limit, **binding))
        return binding

    @classmethod
    def for_job(cls, root, config):
        if "budget" in config:
            binding = config["budget"]
            if (not isinstance(binding, dict) or set(binding) != {"version", "job_id"}
                    or type(binding["version"]) is not int or binding["version"] != 1
                    or not isinstance(binding["job_id"], str)
                    or not re.fullmatch("[a-f0-9]{32}", binding["job_id"])):
                raise VisionError("invalid_budget")
            return cls(root, config["max_calls"], binding=binding)
        # Legacy jobs first wrote the counter at reservation, after saving
        # vision-sampling.json. A missing counter then has unknown usage.
        if (not os.path.lexists(root/"vision-budget.json")
                and any(root.glob("attempt-*/vision-sampling.json"))):
            raise VisionError("invalid_budget")
        return cls(root, config["max_calls"])

    def __init__(self, root, limit, *, binding=None):
        self.path = root/"vision-budget.json"
        if type(limit) is not int or limit <= 0:
            raise VisionError("invalid_budget")
        self.limit = limit
        self.binding = dict(binding or {})
        self.used = self._load()

    def _load(self):
        try:
            try:
                info = self.path.lstat()
            except FileNotFoundError:
                if self.binding:
                    raise VisionError("invalid_budget")
                return 0
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
                raise VisionError("invalid_budget")
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                if not os.path.samestat(info, os.fstat(fd)):
                    raise VisionError("invalid_budget")
                row = parse_json(stream.read(4097))
            if (not isinstance(row, dict) or set(row) != {"used", "limit", *self.binding}
                    or any(type(row[k]) is not type(v) or row[k] != v for k, v in self.binding.items())
                    or type(row["used"]) is not int or not 0 <= row["used"] <= self.limit
                    or type(row["limit"]) is not int or row["limit"] != self.limit):
                raise VisionError("invalid_budget")
            return row["used"]
        except (OSError, ValueError):
            raise VisionError("invalid_budget") from None

    def check(self):
        if self._load() != self.used:
            raise VisionError("invalid_budget")
        if self.used >= self.limit:
            raise VisionError("budget_exhausted")

    def reserve(self):
        self.check()
        write_json_atomic(self.path, dict(used=self.used+1, limit=self.limit, **self.binding))
        self.used += 1


def _read_row(path):
    try:
        info = path.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 524288:
            row = parse_json(path.read_bytes())
            if isinstance(row, dict):
                return row
    except (OSError, ValueError):
        pass
    return {}


def _valid_motion(frames, spans, duration):
    def frame(value):
        return type(value) is int and 0 <= value < duration
    return (isinstance(frames, list) and all(map(frame, frames))
            and frames == sorted(set(frames)) and isinstance(spans, list)
            and all(isinstance(pair, (list, tuple)) and len(pair) == 2
                    and frame(pair[0]) and type(pair[1]) is int and pair[0] < pair[1] <= duration
                    for pair in spans))


class VisionCache:
    def __init__(self, archive, profile, ffmpeg):
        self.path = archive.cache
        config = archive.vision
        self.version = vision_digest(profile, ffmpeg, config)
        self.decoder = decoder_identity(ffmpeg)
        self.roots = [self.path]
        self.prior_images = {}
        if config.get("reuse"):
            root = Path(config["reuse"])/"cache"
            if not root.is_dir() or root.is_symlink() or root.resolve() != root:
                raise VisionError("invalid_cache")
            self.roots.append(root)
            if profile.scope == "lan":
                self.prior_images = read(root.parent/"vision-manifest.json").get("images", {})

    def staged_key(self, batch):
        # Derive only a lookup key. Never borrow private images or transfer rights.
        try:
            hashes = [self.prior_images[f"{batch.source.sha256}:{f}"][1] for f in batch.samples]
        except (TypeError, KeyError, IndexError):
            raise VisionError("approval_required") from None
        return digest([self.version, batch.source.sha256, batch.samples, hashes])

    def key(self, batch, images):
        return digest([self.version, batch.source.sha256, batch.samples,
                       [hashlib.sha256(data).hexdigest() for data in images]])

    def _slot(self, batch):
        return digest([1, self.version, batch.source.sha256, batch.source.duration_frames, batch.samples])

    def cached_observation(self, batch):
        slot = self._slot(batch)
        size = len(batch.samples)
        for root in self.roots:
            row = _read_row(root/f"preview-key-{slot}.json")
            hashes = row.get("images")
            if (set(row) != {"images", "key", "digest"} or not isinstance(hashes, list)
                    or len(hashes) != size
                    or not all(isinstance(h, str) and re.fullmatch("[a-f0-9]{64}", h) for h in hashes)):
                continue
            key = digest([self.version, batch.source.sha256, batch.samples, hashes])
            if row["key"] == key and row["digest"] == digest([slot, hashes, key]):
                reply = self.load_batch(key, size)
                if reply is not None:
                    return reply
        return None

    def save_observation_key(self, batch, images, key):
        slot = self._slot(batch)
        hashes = [hashlib.sha256(data).hexdigest() for data in images]
        write_json_atomic(self.path/f"preview-key-{slot}.json", dict(
            images=hashes, key=key, digest=digest([slot, hashes, key])))

    def load_batch(self, key, size, *, prior_only=False):
        for root in self.roots[1:] if prior_only else self.roots:
            row = _read_row(root/f"vision-{key}.json")
            try:
                if row["digest"] == digest([key, row["reply"]]):
                    return validate_reply(row["reply"], [f"p{i+1}" for i in range(size)])
            except (ValueError, TypeError, KeyError, RecursionError):
                continue
        return None

    def save_batch(self, key, result):
        write_json_atomic(self.path/f"vision-{key}.json", dict(digest=digest([key, result]), reply=result))

    def _motion_key(self, source):
        from .quality import HEIGHT, RATE, WIDTH
        return digest(["motion-v1", self.decoder, source.sha256, source.duration_frames,
                       FPS, WIDTH, HEIGHT, RATE])

    def load_motion(self, source):
        key = self._motion_key(source)
        for root in self.roots:
            row = _read_row(root/f"motion-{key}.json")
            frames, spans = row.get("frames"), row.get("dark_spans")
            if (_valid_motion(frames, spans, source.duration_frames)
                    and row.get("digest") == digest([key, frames, spans])):
                return [LocalEventCue(str(source.path), frame) for frame in frames], spans
        return None

    def save_motion(self, source, cues, spans):
        key = self._motion_key(source)
        frames = [cue.frame for cue in cues]
        if (any(cue.source_path != str(source.path) for cue in cues)
                or not _valid_motion(frames, spans, source.duration_frames)):
            raise VisionError("invalid_observation")
        write_json_atomic(self.path/f"motion-{key}.json", dict(
            frames=frames, dark_spans=spans, digest=digest([key, frames, spans])))
