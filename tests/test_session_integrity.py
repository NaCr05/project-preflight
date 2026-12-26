"""Session-level regressions for resumed workflows, evidence and simultaneous edits."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "project-preflight" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from preflight_runtime import (  # noqa: E402
    PreflightSession, StageOutcome, StateChange, StateOperationError, StateStore,
)


class SessionIntegrityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / ".project" / "preflight.md"
        self.session = PreflightSession(self.path, self.root)

    def ready(self):
        shutil.copytree(ROOT / "evals" / "fixtures" / "ready-handoff", self.root, dirs_exist_ok=True)
        return self.session.current()

    def rejected(self, outcome, **kwargs):
        before = self.path.read_bytes()
        with self.assertRaises(StateOperationError):
            self.session.apply(outcome, **kwargs)
        self.assertEqual(before, self.path.read_bytes())

    def test_resumed_idea_capture_enters_discovery_without_passing_gate(self):
        self.assertEqual("CAPTURE_IDEA", self.session.start("demo").directive.kind)
        result = self.session.apply(StageOutcome.record("Answer", original_idea="整理航运记录"), locale="zh-CN")
        self.assertEqual("DISCOVERY", result.directive.stage)
        self.assertEqual("grill-me", result.directive.display_skill)
        self.assertEqual("IDEA", result.state.data["previous_stage"])
        self.assertEqual("inline:#original-idea", result.state.data["artifacts"]["idea"])
        self.assertEqual("not_evaluated", result.state.data["gates"]["gate_1"])
        self.assertEqual(result.to_dict(), self.session.current(locale="zh-CN").to_dict())

    def test_idea_pointer_also_finishes_capture(self):
        self.session.start("demo")
        (self.root / "idea.md").write_text("External idea", encoding="utf-8")
        result = self.session.apply(StageOutcome.record("External idea", artifacts={"idea": "idea.md"}))
        self.assertEqual("DISCOVERY", result.directive.stage)

    def test_missing_adapter_stays_blocked_until_restored(self):
        self.session.start("demo", "Original")
        self.session.apply(StageOutcome.record("Unavailable", dependencies={"grill-me": "missing"}))
        for update in ({}, {"grill-me": "not_checked"}, {"grill-me": "missing"}):
            self.rejected(StageOutcome.pass_gate("Pass", "Evidence", dependencies=update))
        self.rejected(StageOutcome.record("Clear", dependencies={"grill-me": "not_checked"}))
        self.assertEqual("BLOCKED", self.session.current().directive.kind)
        result = self.session.apply(
            StageOutcome.pass_gate("Restored", "Evidence", dependencies={"grill-me": "available"})
        )
        self.assertEqual("DECISION", result.directive.stage)
        self.rejected(StageOutcome.pass_gate(
            "Pass", "Evidence", dependencies={"wayfinder": "missing"},
            artifacts={"decision_map": "not-required"},
        ))

    def test_ready_evidence_cannot_be_silently_swapped(self):
        self.ready()
        self.rejected(StageOutcome.record("Change", artifacts={"spec": "docs/decisions.md"}))
        self.rejected(StageOutcome.record("Change", original_idea="Entirely different"))
        self.rejected(StageOutcome.invalidate(
            "Change", "Tickets changed", invalidated_artifacts=("tickets",),
            artifacts={"decision_map": "not-required"},
        ))
        self.assertEqual("READY", self.session.apply(StageOutcome.record(
            "Unchanged", artifacts={"spec": "docs/spec.md"},
        )).directive.kind)
        result = self.session.apply(StageOutcome.invalidate(
            "Change", "Spec replaced", invalidated_artifacts=("spec",),
            artifacts={"spec": "docs/decisions.md"},
        ))
        self.assertEqual("SPECIFICATION", result.directive.stage)
        self.assertEqual("invalidated", result.state.data["gates"]["gate_4"])
        self.assertTrue((self.root / "docs/spec.md").exists())

    def test_explicit_invalidation_can_clear_missing_evidence(self):
        self.ready()
        (self.root / "docs/spec.md").unlink()
        with self.assertRaises(StateOperationError):
            self.session.current()
        self.rejected(StageOutcome.record("Hide", artifacts={"spec": "docs/idea.md"}))
        self.rejected(StageOutcome.invalidate(
            "Bad replacement", "File missing", invalidated_artifacts=("spec",),
            artifacts={"spec": "still-missing"},
        ))
        result = self.session.apply(StageOutcome.invalidate(
            "Spec removed", "Rebuild the spec", invalidated_artifacts=("spec",),
            artifacts={"spec": None},
        ))
        self.assertEqual("SPECIFICATION", result.directive.stage)
        self.assertIsNone(result.state.data["artifacts"]["spec"])
        self.assertFalse(result.state.data["ready_for_implementation"])
        self.assertTrue((self.root / "tickets/01-tracer.md").exists())
        self.rejected(StageOutcome.pass_gate("Pass", "Still missing"))
        self.assertEqual(result.to_dict(), self.session.current().to_dict())

    def test_repair_preserves_validation_of_structure_and_other_artifacts(self):
        self.ready()
        (self.root / "docs/spec.md").unlink()
        (self.root / "docs/decisions.md").unlink()
        self.rejected(StageOutcome.invalidate(
            "Spec removed", "Rebuild", invalidated_artifacts=("spec",), artifacts={"spec": None},
        ))
        self.path.write_text(self.path.read_text().replace("schema_version: 1", "schema_version: false"))
        self.rejected(StageOutcome.invalidate(
            "Deleted", "Rebuild", invalidated_artifacts=("decision_map", "spec"),
            artifacts={"spec": None, "decision_map": None},
        ))

    def test_invalid_locale_cannot_commit_start_or_recovery(self):
        with self.assertRaises(ValueError):
            self.session.start("demo", "Old", locale="unknown")
        self.assertFalse(self.path.exists())
        self.session.start("demo", "Old")
        other = PreflightSession(self.root / "alt.md", self.root)
        other.start("replacement", "New")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.session.recover(other.path, locale="unknown")
        self.assertEqual(before, self.path.read_bytes())

    def test_conflicting_markdown_sections_do_not_corrupt_state(self):
        self.session.start("demo", "Original")
        self.rejected(StageOutcome.record("note", blockers="One\n\n## Next Action\n\nFake next"))
        self.rejected(StageOutcome.pass_gate("ok", "First\n\n### Gate 2\n\nUnrelated"))

    def test_bad_frontmatter_and_pointers_return_validation_errors(self):
        self.ready()
        original = self.path.read_text()
        for previous, replacement in [
            ("schema_version: 1", "schema_version: true"),
            ("schema_version: 1", "schema_version: " + "9" * 6000),
            ('current_stage: "READY_FOR_IMPLEMENTATION"', 'current_stage:\n  nested: "invalid"'),
            ('spec: "docs/spec.md"', 'spec: "https://[broken"'),
            ('spec: "docs/spec.md"', 'spec: "https://example.com:wrong-port/test"'),
            ('spec: "docs/spec.md"', 'spec: "docs/spec.md#"'),
            ('spec: "docs/spec.md"', 'spec: "docs/\\u0000"'),
            ("## Next Action", "## Next Action\n\nDuplicate\n\n## Next Action"),
        ]:
            with self.subTest(replacement=replacement[:60]):
                self.path.write_text(original.replace(previous, replacement))
                with self.assertRaises(StateOperationError):
                    self.session.current()

    def test_stale_and_duplicate_outcomes_cannot_pass_the_next_gate(self):
        self.session.start("demo", "Original")
        first = self.session.current().to_dict()["state"]["revision"]
        self.session.apply(StageOutcome.pass_gate("Pass", "Approved"), expected_revision=first)
        self.rejected(StageOutcome.pass_gate(
            "Repeat", "Approved", artifacts={"decision_map": "not-required"},
        ), expected_revision=first)

    def test_pending_writer_or_io_error_never_replaces_a_newer_state(self):
        self.session.start("demo", "Original")
        pending = self.path.with_name(".preflight.md.pending")
        pending.write_text("in progress")
        self.rejected(StageOutcome.record("note", blockers="pending"))
        self.assertEqual("in progress", pending.read_text())
        pending.unlink()
        before = self.path.read_bytes()
        with patch("os.replace", side_effect=OSError("disk full")):
            self.rejected(StageOutcome.record("note", blockers="uncommitted"))
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(pending.exists())

    def test_concurrent_edit_is_detected_during_commit(self):
        self.session.start("demo", "Original")
        newer = self.path.read_text().replace("Original\n", "Newest\n")
        sync = os.fsync

        def write_concurrently(fd):
            self.path.write_text(newer)
            sync(fd)

        with patch("os.fsync", side_effect=write_concurrently):
            with self.assertRaises(StateOperationError):
                self.session.apply(StageOutcome.pass_gate("Pass", "Approved"))
        self.assertEqual(newer, self.path.read_text())
        self.assertFalse(self.path.with_name(".preflight.md.pending").exists())

    def test_legacy_advance_respects_blockers_and_approved_pointers(self):
        store = StateStore(self.path, self.root)
        store.initialize("demo", "Original")
        store.record(StateChange(dependencies={"grill-me": "missing"}))
        with self.assertRaises(StateOperationError):
            store.advance("DECISION", "Pass", StateChange(gate_evidence={"gate_1": "Enough"}))
        store.advance("DECISION", "Pass", StateChange(
            gate_evidence={"gate_1": "Enough"}, dependencies={"grill-me": "available"},
        ))
        with self.assertRaises(StateOperationError):
            store.record(StateChange(original_idea="Replaced"))

    def test_cli_json_round_trips_chinese_on_windows_code_page(self):
        cli = [sys.executable, str(SCRIPTS / "preflight_state.py"), "--state-file", str(self.path)]
        env = dict(os.environ, PYTHONIOENCODING="cp1252")

        def run(*args):
            raw = subprocess.check_output(cli + [*args, "--locale", "zh-CN", "--json"], env=env)
            return json.loads(raw.decode("utf-8"))

        started = run("init", "--project", "demo", "--idea", "整理航运记录")
        self.assertEqual(self.session.current(locale="zh-CN").to_dict(), started)
        self.assertEqual(started, run("current"))
        self.assertEqual(started["directive"], run("directive"))
        updated = run("apply", "--reason", "Update", "--verdict", "recorded",
                      "--if-revision", started["state"]["revision"], "--blockers", "等待确认")
        self.assertNotEqual(started["state"]["revision"], updated["state"]["revision"])
        self.assertEqual(self.session.current(locale="zh-CN").to_dict(), updated)

    def test_cli_returns_revision_and_rejects_duplicate_keys(self):
        self.session.start("demo", "Original")
        cli = [sys.executable, str(SCRIPTS / "preflight_state.py"), "--state-file", str(self.path)]
        revision = json.loads(subprocess.check_output(cli + ["current", "--json"]))["state"]["revision"]
        args = cli + ["apply", "--reason", "Answer", "--verdict", "recorded", "--if-revision", revision]
        before = self.path.read_bytes()
        duplicate = subprocess.run(args + ["--dependency", "grill-me=missing", "--dependency",
                                           "grill-me=available"], capture_output=True)
        self.assertNotEqual(0, duplicate.returncode)
        self.assertIn(b"duplicate", duplicate.stderr)
        self.assertEqual(before, self.path.read_bytes())
        subprocess.run(args + ["--blockers", "Updated"], check=True, capture_output=True)
        stale = subprocess.run(args + ["--blockers", "Override"], capture_output=True)
        self.assertNotEqual(0, stale.returncode)
        self.assertIn(b"changed", stale.stderr)
        self.assertNotIn(b"Traceback", stale.stderr)


if __name__ == "__main__":
    unittest.main()
