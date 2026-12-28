"""Process-free CLI acceptance with real selection and isolated review validation."""

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

if __package__:
    from .fixtures import create_phase2_case
    from .phase2_support import invoke, read, assert_success, reject_cases
else:
    from fixtures import create_phase2_case
    from phase2_support import invoke, read, assert_success, reject_cases

TOOLS = ("/bin/echo",) * 3


class FastCLI(unittest.TestCase):
    def test_complete_controller_uses_frozen_blind_schedules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            case = create_phase2_case(None, root)
            work = root / "work"
            code, error, captures, adapter = invoke(case, work, TOOLS)
            self.assertEqual(code, 0, error)
            adapter.assert_called_once()
            adapter.return_value.create_project.assert_called_once()
            assert_success(self, work, captures)
            first = read(work, "quality-report")
            self.assertEqual(first["dense"]["exclusion_violations"], 0)
            mutated = replace(
                case,
                annotations=tuple(
                    dict(
                        event,
                        event_id=f"new-{i}",
                        tags=frozenset({"new"}),
                        in_frame=2,
                        out_frame=4,
                        boundary_frame=4,
                        participant=None,
                    )
                    for i, event in enumerate(case.annotations)
                ),
            )
            code, error, again, _ = invoke(mutated, root / "mutated", TOOLS)
            self.assertEqual(code, 0, error)
            second = read(root / "mutated", "quality-report")
            self.assertEqual(captures, again)
            self.assertEqual(first["schedule_digests"], second["schedule_digests"])
            self.assertNotEqual(first["annotation_digest"], second["annotation_digest"])
            self.assertNotEqual(first["dense"]["theme_hits"], second["dense"]["theme_hits"])

    def test_rejected_before_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            reject_cases(self, create_phase2_case(None, root), root, TOOLS, False)
