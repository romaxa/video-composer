"""Small adapter around OpenShot's documented JSON command-line interface."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Iterable

from .recovery import ArchiveUnavailable
from .verify import VerificationError, hash_file


class UnconfirmedExport(RuntimeError):
    """The editor could still be writing the destination."""

    trip_guidance = ("Check the original OpenShot session and destination before retrying. "
                     "Keep both copies of export-state.json in the job and the attempt.")


class ExportInterrupted(ArchiveUnavailable):
    """OpenShot confirmed termination across a loss of source access."""


class OpenShotCLI:
    """Run structured OpenShot commands with bounded timeouts and stderr capture."""

    def __init__(self, executable: str, *, timeout_seconds: int = 120) -> None:
        self.executable = str(Path(executable).expanduser().resolve())
        self.timeout_seconds = timeout_seconds
        self.guard = None
        self.export_checkpoint = None
        self._writer: tuple[str, str | None] | None = None
        self._saved_sha256: str | None = None
        self._exported_sha256: str | None = None

    @staticmethod
    def _snapshot_result(path: Path) -> str:
        """Capture the editor's output while the writing session is still open."""
        def identity():
            info = path.stat()
            return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

        try:
            before = identity()
            digest = hash_file(path)
            if identity() != before:
                raise VerificationError(f"OpenShot output changed while hashing: {path}")
            return digest
        except OSError as error:
            raise VerificationError(f"Cannot read OpenShot output: {path}") from error

    def call(
        self, *arguments: str, session_id: str | None = None, timeout: float | None = None
    ) -> Any:
        command = [self.executable, "--cli"]
        if session_id:
            command += ["--session", session_id]
        command += list(arguments)
        try:
            completed = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout or self.timeout_seconds,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"OpenShot command timed out: {' '.join(arguments)}") from error
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise RuntimeError(
                f"OpenShot returned non-JSON for {' '.join(arguments)}: {completed.stderr.strip()}"
            ) from error
        if completed.returncode != 0 or not payload.get("ok"):
            raise RuntimeError(payload.get("error") or completed.stderr.strip() or str(payload))
        return payload["result"]

    def start_session(self, project: Path | None = None) -> str:
        arguments = ["session", "start"]
        if project is not None:
            arguments += ["--project", str(project)]
        result = self.call(*arguments)
        session_id = result.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise RuntimeError("OpenShot did not return a session ID")
        return session_id

    def stop_session(self, session_id: str, *, discard: bool = False) -> None:
        arguments = ["session", "stop"]
        if discard:
            arguments.append("--discard")
        if self.guard and self.guard.window.deadline is not None:
            remaining = self.guard.window.remaining()
            if not remaining:
                return
            self.call(*arguments, session_id=session_id, timeout=min(remaining, self.timeout_seconds))
        else:
            self.call(*arguments, session_id=session_id)

    def _read(self, *args, session_id):
        """Retry only non-mutating commands in the current session."""
        if not self.guard:
            return self.call(*args, session_id=session_id)
        guard = self.guard
        while (remaining := guard.window.remaining()):
            generation = guard.generation
            try:
                result = self.call(*args, session_id=session_id,
                                   timeout=min(self.timeout_seconds, remaining))
            except (OSError, RuntimeError):
                guard.check_root(retrying=True)
                if generation == guard.generation:
                    guard.window.reset()
                    raise
            else:
                guard.check_root()
                return result
        raise ArchiveUnavailable()

    @staticmethod
    def _data(payload: Any) -> Any:
        """Unwrap the native CLI's revision envelope without inventing project data."""
        return payload.get("data", payload) if isinstance(payload, dict) else payload

    @classmethod
    def _file_items(cls, payload: Any) -> list[dict[str, Any]]:
        data = cls._data(payload)
        if isinstance(data, dict):
            data = data.get("files", data.get("items", []))
        if not isinstance(data, list):
            raise RuntimeError("OpenShot file list had an unexpected shape")
        return [item for item in data if isinstance(item, dict)]

    @staticmethod
    def _layer_numbers(project: Any) -> list[int]:
        def search(value: Any) -> Iterable[int]:
            if isinstance(value, dict):
                layers = value.get("layers")
                if isinstance(layers, list):
                    for layer in layers:
                        if isinstance(layer, dict) and not layer.get("lock") and isinstance(layer.get("number"), int):
                            yield layer["number"]
                for child in value.values():
                    yield from search(child)
        return list(search(project))

    def create_project(self, scenes: list[dict[str, Any]], destination: Path) -> None:
        """Build and save one linked clip per cut row, then stop its session."""
        self._saved_sha256 = None
        session_id = self.start_session()
        saved = False
        try:
            profile = {
                "width": 1280,
                "height": 720,
                "display_ratio": {"num": 16, "den": 9},
                "fps": {"num": 30, "den": 1},
            }
            self.call(
                "project", "profile", "set", "--json", json.dumps(profile), session_id=session_id
            )
            layers = self._layer_numbers(self.call("project", "get", session_id=session_id))
            if not layers:
                raise RuntimeError("OpenShot did not expose an unlocked timeline layer")
            self._apply_scenes(session_id, layers[0], scenes)
            self.call("project", "save", str(destination), session_id=session_id)
            saved = True
            self._saved_sha256 = self._snapshot_result(destination)
        finally:
            self.stop_session(session_id, discard=not saved)

    def _apply_scenes(self, session_id: str, layer: int, scenes: list[dict[str, Any]]) -> None:
        """Limit import timeouts. OpenShot aliases are scoped to a single edit batch."""
        imported = {}
        with tempfile.TemporaryDirectory(prefix="video-composer-edits-") as temporary:
            batch_path = Path(temporary) / "edits.json"
            batch = "@" + str(batch_path)
            for first in range(0, len(scenes), 10):
                operations = []
                pending = {}
                for scene in scenes[first : first + 10]:
                    path = scene["source_path"]
                    if path not in imported and path not in pending:
                        alias = f"media{len(pending)}"
                        pending[path] = {"$ref": f"{alias}.id"}
                        operations.append({"method": "file.import", "as": alias, "params": {"path": path}})
                    operations.append({
                        "method": "clip.add",
                        "params": {
                            "file_id": imported[path] if path in imported else pending[path],
                            "layer": layer,
                            "position": scene["timeline_start_frame"] / 30,
                            "start": scene["source_start_frame"] / 30,
                            "end": scene["source_end_frame"] / 30,
                        },
                    })
                batch_path.write_text(json.dumps(operations), encoding="utf-8")
                if self.guard:
                    self.guard.check_root()
                self._read("edit", "apply", "--json", batch, "--dry-run", session_id=session_id)
                response = self.call("edit", "apply", "--json", batch, session_id=session_id)
                if first + 10 < len(scenes):
                    for row in self._file_items(response):
                        if row.get("path") in pending and row.get("id"):
                            imported[row["path"]] = row["id"]
                    if pending.keys() - imported.keys():
                        raise RuntimeError("OpenShot did not confirm every imported source in the batch.")

    def read_timeline(self, project: Path) -> dict[str, Any]:
        """Read the fresh session through public timeline and file commands only."""
        session_id = self.start_session(project)
        try:
            return self.read_timeline_from_session(session_id)
        finally:
            self.stop_session(session_id)

    def confirm_stopped(self, session_id, job_id):
        """A lost response never authorizes a second writer."""
        if not all(isinstance(key, str) and key.strip() and not key.startswith("-")
                   for key in (session_id, job_id)):
            raise UnconfirmedExport("export_unconfirmed")
        try:
            status = self._data(self.call("export", "status", job_id, session_id=session_id, timeout=5))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise UnconfirmedExport("export_unconfirmed") from exc
        if (not isinstance(status, dict) or status.get("job_id") != job_id
                or status.get("state") not in ("completed", "failed", "cancelled")):
            raise UnconfirmedExport("export_unconfirmed")
        return status["state"]

    def _export(self, session_id: str, destination: Path, target_frames: int) -> None:
        """Obtain a job ID before waiting, so recovery never submits the export twice."""
        uncertain = "Export state unknown. Check OpenShot before removing partial files. Use a new --work directory."
        if self.guard:
            uncertain = "export_unconfirmed"
            self.guard.check_root()
        if self.export_checkpoint:
            self.export_checkpoint(session_id, None, "starting")
        # Once the command is sent, even a local I/O failure cannot establish
        # that it is safe to stop the editor.
        self._writer = (session_id, None)
        try:
            job = self._data(self.call(
                "export", "start", str(destination), "--start-frame", "1", "--end-frame", str(target_frames),
                session_id=session_id,
            ))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as error:
            if self.guard or isinstance(error.__cause__, subprocess.TimeoutExpired):
                raise UnconfirmedExport(uncertain) from error
            raise
        job_id = job.get("job_id") if isinstance(job, dict) else None
        if not isinstance(job_id, str) or not job_id.strip() or job_id.startswith("-"):
            raise UnconfirmedExport(uncertain)
        self._writer = (session_id, job_id)
        if self.guard:
            if self.export_checkpoint:
                try:
                    self.export_checkpoint(session_id, job_id, "running")
                except Exception:
                    # A failed write may have left only one record with the ID.
                    state = self.confirm_stopped(session_id, job_id)
                    self._writer = None
                    self.export_checkpoint(session_id, job_id, state)
                    raise
            return self._wait_guarded(session_id, job_id, uncertain)

        def status(wait: int = 0) -> str:
            flags = ["--wait", "--wait-timeout", str(wait)] if wait else []
            data = self._data(self.call("export", "status", job_id, *flags, session_id=session_id,
                                        timeout=wait + self.timeout_seconds))
            if not isinstance(data, dict) or data.get("job_id") != job_id:
                raise RuntimeError("OpenShot returned an unrelated export status")
            return data.get("state", "unknown")

        terminal = {"completed", "failed", "cancelled"}
        try:
            try:
                state = status(600)
            except (RuntimeError, OSError):
                # The editor keeps working after its client-side wait expires.
                state = status()
            if state not in terminal:
                try:
                    self.call("export", "cancel", job_id, session_id=session_id)
                    state = status(30)
                except (RuntimeError, OSError):
                    state = status()
        except (RuntimeError, OSError) as error:
            raise UnconfirmedExport(uncertain) from error
        if state not in terminal:
            raise UnconfirmedExport(uncertain)
        self._writer = None
        if state != "completed":
            raise RuntimeError(f"OpenShot export {state}.")

    def _wait_guarded(self, session_id, job_id, uncertain):
        """Bound each editor call by both its own budget and any active archive loss."""
        guard = self.guard
        window = guard.window
        generation = guard.generation
        terminal = {"completed", "failed", "cancelled"}
        state = None
        next_probe = 0

        def command(action, wait=0):
            remaining = window.remaining()
            if not remaining:
                raise UnconfirmedExport(uncertain)
            flags = ["--wait", "--wait-timeout", str(wait)] if wait else []
            return self._data(self.call("export", action, job_id, *flags, session_id=session_id,
                                        timeout=min(wait + 5, remaining)))

        def observe(wait=0):
            nonlocal state, next_probe
            data = command("status", wait)
            if not isinstance(data, dict) or data.get("job_id") != job_id:
                raise UnconfirmedExport(uncertain)
            state = data.get("state")
            if not isinstance(state, str) or state == "unknown":
                raise UnconfirmedExport(uncertain)
            if state in terminal:
                self._writer = None
                if self.export_checkpoint:
                    self.export_checkpoint(session_id, job_id, state)
            next_probe = window.clock() + 5

        def offline():
            if state not in terminal and window.clock() >= next_probe:
                observe()

        try:
            # The normal ten-minute editor budget is independent of source
            # availability. Never restart an export after an ambiguous reply.
            until = window.clock() + 600
            while state not in terminal and window.clock() < until:
                try:
                    observe(min(5, max(1, int(until - window.clock()))))
                except UnconfirmedExport:
                    raise
                except (OSError, RuntimeError):
                    observe()
                before = window.clock()
                guard.check_root(during_wait=offline)
                until += window.clock() - before
                if state not in terminal:
                    window.sleep(.1)
            if state not in terminal:
                try:
                    command("cancel")
                    observe(5)
                except UnconfirmedExport:
                    raise
                except (OSError, RuntimeError):
                    observe()
                guard.check_root(during_wait=offline)
        except ArchiveUnavailable as error:
            if state in terminal:
                raise
            raise UnconfirmedExport(uncertain) from error
        except (RuntimeError, OSError) as error:
            raise UnconfirmedExport(uncertain) from error
        if state not in terminal:
            raise UnconfirmedExport(uncertain)
        if state != "completed":
            if guard.generation != generation:
                raise ExportInterrupted()
            raise RuntimeError(f"OpenShot export {state}.")

    def reopen_and_export(self, project: Path, destination: Path, target_frames: int) -> dict[str, Any]:
        """Open a saved project in a new session and export an exact inclusive frame range."""
        self._exported_sha256 = None
        if self.guard:
            self.guard.check_root()
        session_id = self.start_session(project)
        try:
            self._export(session_id, destination, target_frames)
            self._exported_sha256 = self._snapshot_result(destination)
            return self.read_timeline_from_session(session_id)
        except Exception as error:
            if self._writer and not isinstance(error, UnconfirmedExport):
                raise UnconfirmedExport("export_unconfirmed") from error
            raise
        finally:
            if self._writer is None:
                self.stop_session(session_id)

    def read_timeline_from_session(self, session_id: str) -> dict[str, Any]:
        overview = self._read("timeline", "overview", session_id=session_id)
        files = self._read("file", "list", session_id=session_id)
        file_items = self._file_items(files)
        details = [
            self._data(self._read("file", "get", str(item["id"]), session_id=session_id))
            for item in file_items
            if isinstance(item, dict) and item.get("id")
        ]
        return {"overview": overview, "files": details}
