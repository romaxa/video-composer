"""Naming and handoff for the short macOS command."""

from contextlib import redirect_stderr, redirect_stdout
import fcntl
from io import StringIO
import json
import multiprocessing
import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from video_composer import cli, pipeline, preflight


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compose"
TIMEOUT = 15


def _run_competitor(home, barrier, ready, release, results, auto, description):
    source = home / "source"
    writes, projects = [], []
    validate, write = pipeline._validate_request, pipeline.write_json_atomic
    output, errors = StringIO(), StringIO()

    def validated(request):
        paths = validate(request)
        if not auto:
            barrier.wait(TIMEOUT)
        return paths

    def observed_write(path, payload):
        writes.append((path.name, payload["run_id"]))
        if len(writes) == 1:
            ready.put("writing")
            if not release.wait(TIMEOUT):
                raise TimeoutError("First job write was never released")
        write(path, payload)

    def editor(*args, **kwargs):
        operation = args[:2]
        if operation == ("session", "start"):
            if len(args) == 2:
                projects.append("created")
            return {"session_id": "session"}
        if operation == ("project", "get"):
            return {"layers": [{"number": 1}]}
        if operation == ("project", "save"):
            Path(args[2]).write_bytes(b"project")
        if operation == ("export", "start"):
            return {"job_id": args[2]}
        if operation == ("export", "status"):
            Path(args[2]).write_bytes(b"movie")
            return {"job_id": args[2], "state": "completed"}
        if operation == ("timeline", "overview"):
            times = {"start": 0, "end": 60}
            return {"items": [{"kind": "clip", "id": "clip", "file_id": "file",
                               "timeline": times, "source": {"trim": times}}]}
        if operation == ("file", "list"):
            return [{"id": "file"}]
        if operation == ("file", "get"):
            return {"id": "file", "path": str(source / "clip.mp4")}

    tools = preflight.ToolPaths(*(Path(sys.executable),) * 3)
    probe = json.dumps({"streams": [{"codec_type": "video", "duration": "60"}]})
    with (
        patch.object(preflight, "check_tools", return_value=(tools, ())),
        patch.object(pipeline, "_validate_request", validated),
        patch.object(pipeline, "write_json_atomic", observed_write),
        patch.object(pipeline, "subprocess") as process,
        patch.object(pipeline.OpenShotCLI, "call", side_effect=editor),
        patch.object(pipeline, "verify_movie", return_value={"actual_frames": 1800}),
        redirect_stdout(output), redirect_stderr(errors),
    ):
        process.run.return_value.stdout = probe
        if auto:
            os.environ["HOME"] = str(home)
            command = runpy.run_path(str(SCRIPT))
            candidates = []

            def choose(*args, **kwargs):
                path = command["output_folder"](*args, **kwargs)
                candidates.append(path)
                if len(candidates) == 1:
                    barrier.wait(TIMEOUT)
                return path

            sys.argv = [str(SCRIPT), str(source), "60", "film"]
            if description:
                sys.argv.extend(["--description", description])
            with patch.dict(command["main"].__globals__, output_folder=choose):
                code = command["main"]()
        else:
            code = cli.main(["compose", "--source", str(source), "--work", str(home / "work"),
                             "--duration-seconds", "60"])
    if not writes:
        ready.put("refused")
    results.put((code, writes, len(projects), output.getvalue(), errors.getvalue(), description))


class ComposeCommandTest(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, "path", sys.path.copy()), patch.object(sys, "dont_write_bytecode", True):
            self.command = runpy.run_path(str(SCRIPT))

    def test_auto_work_boundary(self):
        tools = preflight.ToolPaths(*(Path(sys.executable),) * 3)
        for stage in ("volume", "after-probes", "after-mkdir"):
            with self.subTest(stage=stage), TemporaryDirectory(prefix="vc-") as temp:
                home = Path(temp).resolve()
                movies = home / "Movies"
                movies.mkdir()
                source = home / ("movies" if stage == "volume" else "source")
                if stage == "volume":
                    if not source.exists():
                        source.symlink_to(movies, target_is_directory=True)
                    self.assertTrue(source.samefile(movies))
                else:
                    source.mkdir()
                original = source / "original"
                original.write_bytes(b"unchanged")
                before = original.stat().st_mtime_ns
                candidate = movies / "video-composer" / "film"
                original_stat = Path.stat
                probed = False

                def probe(*args, **kwargs):
                    nonlocal probed
                    probed = True
                    return tools, ()

                def changed(path, **kwargs):
                    if path == movies and probed and (stage == "after-probes" or
                                                      stage == "after-mkdir" and os.path.lexists(candidate)):
                        return original_stat(source)
                    return original_stat(path, **kwargs)

                with (
                    patch.object(Path, "home", return_value=home),
                    patch.object(sys, "argv", [str(SCRIPT), str(source), "60", "film"]),
                    patch.object(Path, "stat", changed),
                    patch.object(preflight, "check_tools", side_effect=probe) as probes,
                    patch.object(cli, "compose", return_value={}) as build,
                    redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors,
                ):
                    code = self.command["main"]()
                self.assertEqual(code, 3, errors.getvalue())
                probes.assert_called_once()
                build.assert_not_called()
                for message in ("Preflight error:", "disjoint", "Fix:"):
                    self.assertIn(message, errors.getvalue())
                self.assertNotIn("open ", errors.getvalue())
                self.assertEqual(list(source.iterdir()), [original])
                self.assertEqual((original.read_bytes(), original.stat().st_mtime_ns), (b"unchanged", before))
                if stage == "after-mkdir":
                    self.assertEqual(list(candidate.iterdir()), [])
                else:
                    self.assertFalse(candidate.parent.exists())

    def test_boundary_before_lock(self):
        for stage in ("before-mkdir", "after-flock", "replaced"):
            with self.subTest(stage=stage), TemporaryDirectory(prefix="vc-") as temp:
                home = Path(temp).resolve()
                source, parent = home / "source", home / "output"
                source.mkdir()
                parent.mkdir()
                work = parent / "film"
                request = pipeline.ComposeRequest(source, work, 60, openshot_path=sys.executable,
                                                  ffmpeg_path=sys.executable, ffprobe_path=sys.executable)
                validate, flock, original_stat = pipeline._validate_request, fcntl.flock, Path.stat
                changed = False

                def validated(request):
                    nonlocal changed
                    paths = validate(request)
                    changed = stage == "before-mkdir"
                    return paths

                def locked(fd, flags):
                    nonlocal changed
                    flock(fd, flags)
                    if stage == "replaced" and not changed:
                        work.rename(parent / "previous")
                        work.mkdir()
                    changed = True

                def alias_stat(path, **kwargs):
                    if changed and path == parent and stage != "replaced":
                        return original_stat(source)
                    return original_stat(path, **kwargs)

                with (
                    patch.object(Path, "stat", alias_stat),
                    patch.object(pipeline, "_validate_request", validated),
                    patch.object(fcntl, "flock", locked),
                    patch.object(os, "open", wraps=os.open) as opened,
                    patch.object(pipeline, "_compose_claimed") as build,
                ):
                    with self.assertRaises(pipeline.WorkUnavailable):
                        pipeline.compose(request)
                    self.assertTrue(changed)
                    self.assertEqual([c.args[0] for c in opened.call_args_list if c.args[1] & os.O_CREAT], [])
                    build.assert_not_called()
                self.assertEqual(list(source.iterdir()), [])
                self.assertFalse(any(path.is_file() for path in parent.rglob("*")))
                self.assertEqual(work.exists(), stage != "before-mkdir")

    def compete(self, home, auto=False):
        source = home / "source"
        source.mkdir()
        clip = source / "clip.mp4"
        clip.write_bytes(b"original")
        context = multiprocessing.get_context("spawn")
        barrier, release = context.Barrier(2), context.Event()
        ready, results = context.Queue(), context.Queue()
        workers = [context.Process(target=_run_competitor,
                                   args=(home, barrier, ready, release, results, auto, note))
                   for note in (None, "private" if auto else None)]
        try:
            for worker in workers:
                worker.start()
            try:
                for _ in workers:
                    ready.get(timeout=TIMEOUT)
            finally:
                release.set()
            runs = [results.get(timeout=TIMEOUT) for _ in workers]
            for worker in workers:
                worker.join(TIMEOUT)
                self.assertEqual(worker.exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join(TIMEOUT)
            ready.close()
            results.close()
        self.assertEqual(clip.read_bytes(), b"original")
        return sorted(runs, key=lambda run: run[0])

    def assert_result(self, run, work):
        code, writes, projects, output, errors, description = run
        self.assertEqual(code, 0, errors)
        self.assertEqual(projects, 1)
        report = json.loads(output)
        self.assertEqual(report, json.loads((work / "report.json").read_text()))
        self.assertEqual(json.loads((work / "job.json").read_text())["description"], description)
        self.assertEqual({row[1] for row in writes}, {report["run_id"]})
        for name in ("job.json", "cut-list.json", "report.json"):
            self.assertIn((name, report["run_id"]), writes)
            self.assertEqual(json.loads((work / name).read_text())["run_id"], report["run_id"])
        for extension in ("mp4", "osp"):
            path = work / ("first-film." + extension)
            self.assertEqual(report[extension + "_path"], str(path))
            self.assertTrue(path.is_file())

    def test_concurrent_explicit_work(self):
        for existing in (False, True):
            with self.subTest(existing=existing), TemporaryDirectory() as temp:
                home = Path(temp).resolve()
                work = home / "work"
                if existing:
                    work.mkdir()
                winner, loser = self.compete(home)
                attempts = {run_id for _, writes, *_ in (winner, loser)
                            for name, run_id in writes if name == "job.json"}
                self.assertEqual(len(attempts), 1, attempts)
                self.assert_result(winner, work)
                self.assertEqual(loser[:4], (cli.EXIT_PREFLIGHT, [], 0, ""))
                for message in ("Preflight error:", "Another job", "Fix:", "--work"):
                    self.assertIn(message, loser[4])

    def test_lock_survives_failure_and_rejects_links(self):
        with TemporaryDirectory() as temp:
            source, work = Path(temp) / "source", Path(temp) / "work"
            source.mkdir()
            work.mkdir()
            lock = work / "compose.lock"
            original = source / "original"
            original.write_bytes(b"original")
            lock.symlink_to(original)
            request = pipeline.ComposeRequest(source, work, 60, openshot_path=sys.executable,
                                              ffmpeg_path=sys.executable, ffprobe_path=sys.executable)
            with self.assertRaisesRegex(ValueError, "--work"):
                pipeline.compose(request)
            self.assertEqual(original.read_bytes(), b"original")
            self.assertEqual(list(work.iterdir()), [lock])
            lock.unlink()
            with self.assertRaises(ValueError):
                pipeline.compose(request)
            self.assertEqual(json.loads((work / "job.json").read_text())["status"], "failed")
            with lock.open("r+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_concurrent_auto_work(self):
        with TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            runs = self.compete(home, auto=True)
            self.assertEqual([run[0] for run in runs], [0, 0], [run[4] for run in runs])
            reports = [json.loads(run[3]) for run in runs]
            self.assertEqual(len({report["run_id"] for report in reports}), 2)
            paths = [Path(report["mp4_path"]).parent for report in reports]
            root = home / "Movies" / "video-composer"
            self.assertEqual(set(paths), {root / "film", root / "film-02"})
            for run, work in zip(runs, paths):
                self.assert_result(run, work)
                stem = f"~/Movies/video-composer/{work.name}/first-film"
                self.assertEqual([line for line in run[4].splitlines() if line.startswith("open ")], [
                    f"open {stem}.mp4", f'open -na "OpenShot Video Editor" --args {stem}.osp',
                ])

    def test_retry_only_for_work_conflict(self):
        tools = preflight.ToolPaths(*(Path(sys.executable),) * 3)
        failure = preflight.PreflightFinding("Tool unavailable", "Fix tool")
        for findings, error, expected in (
            ((failure,), None, cli.EXIT_PREFLIGHT),
            ((), RuntimeError("export failed"), cli.EXIT_OPENSHOT),
            ((), OSError("cannot write"), cli.EXIT_OPENSHOT),
        ):
            with self.subTest(error=error), TemporaryDirectory() as temp:
                home = Path(temp).resolve()
                args = [str(SCRIPT), str(home / "source"), "60", "film"]
                (home / "source").mkdir()
                with (
                    patch.object(Path, "home", return_value=home), patch.object(sys, "argv", args),
                    patch.object(preflight, "check_tools", return_value=(tools, findings)) as probes,
                    patch.object(cli, "compose", side_effect=error) as build,
                    redirect_stderr(StringIO()) as stderr,
                ):
                    self.assertEqual(self.command["main"](), expected)
                probes.assert_called_once()
                self.assertEqual(build.call_count, 0 if findings else 1)
                self.assertNotIn("open ", stderr.getvalue())
                if findings:
                    self.assertFalse((home / "Movies").exists())

    def test_auto_name_claim_rejects_link_before_compose(self):
        with TemporaryDirectory() as temp:
            home = Path(temp).resolve()
            source = home / "source"
            source.mkdir()
            root = home / "Movies" / "video-composer"
            root.mkdir(parents=True)
            args = [str(SCRIPT), str(source), "60", "film", "--finish", "recipe.json"]
            tools = preflight.ToolPaths(*(Path(sys.executable),) * 3)

            def probe(*args, **kwargs):
                if not (root / "film").is_symlink():
                    (root / "film").symlink_to(source)
                return tools, ()

            with (
                patch.object(Path, "home", return_value=home), patch.object(sys, "argv", args),
                patch.object(preflight, "check_tools", side_effect=probe),
                patch.object(cli, "compose", return_value={"mp4_path": "movie"}) as build,
                patch.object(cli, "finish", return_value={}) as finish,
                redirect_stdout(StringIO()), redirect_stderr(StringIO()) as errors,
            ):
                self.assertEqual(self.command["main"](), 0)
            build.assert_called_once()
            self.assertEqual(build.call_args.args[0].work_dir, root / "film-02")
            self.assertTrue((root / "film-02").is_dir())
            self.assertEqual(finish.call_args.args[1], root / "film-02" / "finished.mp4")
            self.assertIn("open ~/Movies/video-composer/film-02/finished.mp4", errors.getvalue())
            self.assertEqual(list(source.iterdir()), [])

    def test_name_has_no_spaces_and_stays_under_movies(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            for title, expected in (("Trip  Film", "trip-film"), ("../Café / Day 2!", "cafe-day-2"),
                                    ("Зима", "film"), ("...", "film")):
                with self.subTest(title=title):
                    self.assertEqual(self.command["output_folder"](root, title), root / expected)

    def test_repeat_skips_existing_folders_and_broken_links_and_preserves_input(self):
        with TemporaryDirectory() as temp:
            home = Path(temp)
            root = home / "Movies" / "video-composer"
            (root / "family-ski").mkdir(parents=True)
            (root / "family-ski-02").symlink_to(root / "missing")
            source = home / "Family Ski"
            args = [str(SCRIPT), str(source), "60"]
            stderr = StringIO()
            with patch.object(Path, "home", return_value=home), patch.object(sys, "argv", args), \
                    patch.object(cli, "main", return_value=0) as compose, redirect_stderr(stderr):
                self.assertEqual(self.command["main"](), 0)
            command = compose.call_args.args[0]
            self.assertEqual(command[command.index("--source") + 1], str(source))
            self.assertEqual(command[command.index("--work") + 1], str(root / "family-ski-03"))
            self.assertEqual(stderr.getvalue().splitlines(), [
                "open ~/Movies/video-composer/family-ski-03/first-film.mp4",
                'open -na "OpenShot Video Editor" --args ~/Movies/video-composer/family-ski-03/first-film.osp',
            ])

    def test_failure_preserves_exit_status_without_open_commands(self):
        stderr = StringIO()
        with patch.object(sys, "argv", [str(SCRIPT), "source", "59", "Trip Film"]), \
                patch.object(cli, "main", return_value=cli.EXIT_USAGE), redirect_stderr(stderr):
            self.assertEqual(self.command["main"](), cli.EXIT_USAGE)
        self.assertNotIn("open ", stderr.getvalue())

    def test_optional_delivery_handoff_matches_music_mode(self):
        for flags, output in [
            (["--music", "auto", "--music-library", "recordings"], "index.html"),
            (["--music", "score.wav", "--music-preview", "1"], "index.html"),
            (["--music", "auto", "--music-library", "recordings", "--music-preview", "0"], "scored-01.mp4"),
            (["--music", "score.wav"], "scored-01.mp4"),
        ]:
            with self.subTest(flags=flags), TemporaryDirectory() as temp:
                args = [str(SCRIPT), "clips", "60", "edit", "--annotations", "titles",
                        "--annotation-profile", "local.json", *flags]
                with (
                    patch.object(Path, "home", return_value=Path(temp)),
                    patch.object(sys, "argv", args),
                    patch.object(cli, "main", return_value=0) as compose,
                    redirect_stderr(StringIO()) as err,
                ):
                    self.assertEqual(self.command["main"](), 0)
                command = compose.call_args.args[0]
                for flag, value in zip(args[4::2], args[5::2]):
                    self.assertEqual(command[command.index(flag) + 1], value)
                self.assertIn(f"edit/soundtrack/{output}", err.getvalue())
                self.assertIn("edit/first-film.osp", err.getvalue())
