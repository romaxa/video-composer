"""Verified observations are portable between topics. Permissions never are."""
from __future__ import annotations

from dataclasses import asdict
import hashlib
from pathlib import Path

from .archive import digest, read, stamp
from .pipeline import write_json_atomic
from .vision_provider import PROMPT, VisionError, validate_reply, parse_json


def vision_digest(profile, ffmpeg, config):
    return digest([2, asdict(profile), str(ffmpeg), stamp(Path(ffmpeg)), "jpeg-480-q4-30fps",
                   config["sampling"], PROMPT])


class Budget:
    """Reserve before I/O under the job lock. Interrupted calls still cost one."""
    def __init__(self, root, limit):
        self.path = root/"vision-budget.json"
        if self.path.is_symlink():
            raise VisionError("invalid_budget")
        self.limit = limit
        self.used = read(self.path).get("used") if self.path.exists() else 0
        if type(self.used) is not int or self.used < 0:
            raise VisionError("invalid_budget")

    def reserve(self):
        if self.used >= self.limit:
            raise VisionError("budget_exhausted")
        self.used += 1
        write_json_atomic(self.path, dict(used=self.used, limit=self.limit))


class VisionCache:
    def __init__(self, archive, profile, ffmpeg):
        self.path = archive.cache
        config = archive.vision
        self.version = vision_digest(profile, ffmpeg, config)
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

    def load_batch(self, key, size):
        for root in self.roots:
            file = root/f"vision-{key}.json"
            if not file.is_file() or file.is_symlink() or file.stat().st_size > 524288:
                continue
            try:
                row = parse_json(file.read_bytes())
                if row["digest"] == digest([key, row["reply"]]):
                    return validate_reply(row["reply"], [f"p{i+1}" for i in range(size)])
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return None

    def save_batch(self, key, result):
        write_json_atomic(self.path/f"vision-{key}.json", dict(digest=digest([key, result]), reply=result))
