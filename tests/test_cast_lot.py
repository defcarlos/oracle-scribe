#!/usr/bin/env python3
"""Unit, CLI, dataset integrity, and documentation sync tests for oracle-scribe."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cast_lot  # noqa: E402


def _run_cli(*argv: str) -> tuple[int, str, str]:
    """Invoke cast_lot.main() in-process and capture (exit_code, stdout, stderr)."""
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with redirect_stdout(stdout_buf), redirect_stderr(stderr_buf):
        code = cast_lot.main(list(argv))
    return code, stdout_buf.getvalue(), stderr_buf.getvalue()


class TestOracleDatasetIntegrity(unittest.TestCase):
    """Verify resources/sortes_homericae.json completeness and schema invariants."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.data = cast_lot.load_oracle_data()
        cls.lots = cls.data["lots"]
        cls.hemeralogia = cls.data["hemeralogia"]

    def test_all_216_rolls_present_and_consistent(self) -> None:
        expected_rolls = {
            f"{d1}-{d2}-{d3}"
            for d1 in range(1, 7)
            for d2 in range(1, 7)
            for d3 in range(1, 7)
        }
        self.assertEqual(set(self.lots.keys()), expected_rolls)
        self.assertEqual(self.data["total_combinations"], 216)

    def test_lacunae_and_surviving_entries_valid(self) -> None:
        lacunae = [entry for entry in self.lots.values() if entry["is_lacuna"]]
        self.assertEqual(len(lacunae), self.data["lacunae_count"])
        self.assertEqual(len(lacunae), 25)

        for key, entry in self.lots.items():
            self.assertEqual(entry["roll"], key)
            self.assertTrue(1 <= entry["line"] <= 216)
            if entry["is_lacuna"]:
                self.assertIsNone(entry["lot"])
                self.assertIsNotNone(entry["fragment"])
                frag = entry["fragment"]
                assert frag is not None
                self.assertTrue(frag["greek_fragment"])
                self.assertTrue(frag["whisper"])
                self.assertTrue(frag["apparatus"])
            else:
                self.assertTrue(entry["lot"], f"Missing lot text for {key}")
                self.assertTrue(entry["greek"], f"Missing Greek hexameter for {key}")
                self.assertTrue(entry["lexicon"], f"Missing lexicon for {key}")
                for item in entry["lexicon"]:
                    self.assertTrue(item["term"])
                    self.assertTrue(item["meaning"])

    def test_hemeralogia_30_days_reference_valid_windows(self) -> None:
        days = self.hemeralogia["days"]
        windows = self.hemeralogia["windows"]
        self.assertEqual(set(days.keys()), {str(d) for d in range(1, 31)})
        for day_str, win_key in days.items():
            self.assertIn(win_key, windows, f"Day {day_str} references unknown window '{win_key}'")


class TestCastLotUnit(unittest.TestCase):
    """Unit tests for core helpers in scripts/cast_lot.py."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.data = cast_lot.load_oracle_data()
        cls.lots = cls.data["lots"]
        cls.hemeralogia = cls.data["hemeralogia"]

    def test_normalize_roll_accepts_valid_formats(self) -> None:
        for raw, expected in [
            ("4-2-6", "4-2-6"),
            ("4,2,6", "4-2-6"),
            ("4 2 6", "4-2-6"),
            ("4:2:6", "4-2-6"),
            ("426", "4-2-6"),
            ("  1-6-3  ", "1-6-3"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(cast_lot.normalize_roll(raw), expected)

    def test_normalize_roll_rejects_invalid_and_unsafe_inputs(self) -> None:
        for bad in ["0-1-1", "7-1-1", "1-2", "1-2-3-4", "abc", "1-2-3; rm -rf /", ""]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    cast_lot.normalize_roll(bad)

    def test_evaluate_hour_statuses_and_day_31_clamp(self) -> None:
        # Day 1 is dawn (5-10)
        propitious = cast_lot.evaluate_hour(self.hemeralogia, day_of_month=1, hour_24=7)
        self.assertEqual(propitious.status, "Propitious")
        self.assertIsNone(propitious.next_propitious_window)

        off_hour = cast_lot.evaluate_hour(self.hemeralogia, day_of_month=1, hour_24=15)
        self.assertEqual(off_hour.status, "Cautionary (Off-Hour)")
        self.assertIsNotNone(off_hour.next_propitious_window)

        forbidden = cast_lot.evaluate_hour(self.hemeralogia, day_of_month=3, hour_24=10)
        self.assertEqual(forbidden.status, "Forbidden Day (Apophras)")
        self.assertIn("Tomorrow (Day 4)", forbidden.next_propitious_window or "")

        # Day 31 maps to Day 30 (afternoon 14-18)
        day_31 = cast_lot.evaluate_hour(self.hemeralogia, day_of_month=31, hour_24=16)
        self.assertEqual(day_31.day_of_month, 30)
        self.assertEqual(day_31.status, "Propitious")

    def test_next_propitious_window_dawn_and_afternoon_narrowing(self) -> None:
        # Day 17 is Forbidden -> next propitious is Day 18 (dawn_and_afternoon), 05:00-10:00 -> At Dawn
        day_17 = cast_lot.evaluate_hour(self.hemeralogia, day_of_month=17, hour_24=10)
        self.assertEqual(
            day_17.next_propitious_window,
            "Tomorrow (Day 18), 05:00–10:00 — At Dawn [ἕωθεν (heōthen)]",
        )

        # Day 18 at noon (12:00) -> later today at 14:00-18:00 -> In the Afternoon
        day_18_noon = cast_lot.evaluate_hour(self.hemeralogia, day_of_month=18, hour_24=12)
        self.assertEqual(
            day_18_noon.next_propitious_window,
            "Today (Day 18), 14:00–18:00 — In the Afternoon [δείλης (deilēs)]",
        )

        # Day 30 after afternoon (20:00) -> wraps to Day 1
        day_30_late = cast_lot.evaluate_hour(self.hemeralogia, day_of_month=30, hour_24=20)
        self.assertIn("Tomorrow (Day 1)", day_30_late.next_propitious_window or "")

    def test_lacuna_auto_reroll_and_bounded_guard(self) -> None:
        # Roll 1-1-4 is a lacuna; mock next roll to legible 1-1-1
        with patch.object(cast_lot, "roll_3d6", return_value="1-1-1"):
            res = cast_lot.cast_or_lookup(self.lots, specific_roll="1-1-4", auto_reroll=True)
        self.assertEqual(res.roll, "1-1-1")
        self.assertFalse(res.is_lacuna)
        self.assertEqual(res.lacuna_rerolls, ("1-1-4",))
        self.assertEqual(len(res.shadow_omens), 1)

        # Bounded reroll loop raises RuntimeError instead of hanging forever
        with patch.object(cast_lot, "roll_3d6", return_value="1-1-4"):
            with self.assertRaises(RuntimeError):
                cast_lot.cast_or_lookup(self.lots, specific_roll="1-1-4", auto_reroll=True)


class TestCastLotCLI(unittest.TestCase):
    """CLI behavior and output contract tests for 12B/Hermes routing."""

    def test_hour_only_on_forbidden_day_does_not_emit_gate(self) -> None:
        code, out, err = _run_cli("--hour-only", "--day", "3", "--hour", "10")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Branch: A (Threshold Check)\n"))
        self.assertIn("The Hour: Forbidden Day (Apophras)", out)
        self.assertIn("Next Propitious Window:", out)
        self.assertNotIn("Gate: Casting withheld", out)
        self.assertNotIn("The Cast:", out)

    def test_check_hour_on_forbidden_day_gates_cast(self) -> None:
        code, out, err = _run_cli("--check-hour", "--day", "3", "--hour", "10")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Branch: A (Forbidden Day Gate)\n"))
        self.assertIn("Gate: Casting withheld", out)
        self.assertNotIn("The Cast:", out)

    def test_check_hour_force_on_forbidden_day_casts_lot(self) -> None:
        code, out, err = _run_cli("--check-hour", "--force", "--day", "3", "--hour", "10")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Branch: B (Full Reading)\n"))
        self.assertIn("The Hour: Forbidden Day (Apophras)", out)
        self.assertIn("The Cast:", out)
        self.assertIn("Utterance:", out)
        self.assertNotIn("Gate: Casting withheld", out)

    def test_roll_lookup_on_forbidden_day_does_not_gate(self) -> None:
        code, out, err = _run_cli("--roll", "4-2-6", "--check-hour", "--day", "3", "--hour", "10")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Branch: B (Full Reading)\n"))
        self.assertIn("The Cast: 4-2-6", out)
        self.assertNotIn("Gate: Casting withheld", out)

    def test_json_output_includes_branch_and_respects_include_ref(self) -> None:
        code, out, err = _run_cli("--roll", "6-6-6", "--json")
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["branch"], "B (Full Reading)")
        self.assertEqual(payload["roll"], "6-6-6")
        self.assertNotIn("reference", payload)

        code_ref, out_ref, err_ref = _run_cli("--roll", "6-6-6", "--include-ref", "--json")
        self.assertEqual(code_ref, 0, err_ref)
        payload_ref = json.loads(out_ref)
        self.assertIn("reference", payload_ref)

        code_gate, out_gate, _ = _run_cli("--hour-only", "--day", "3", "--hour", "10", "--json")
        self.assertEqual(code_gate, 0)
        payload_gate = json.loads(out_gate)
        self.assertEqual(payload_gate["branch"], "A (Threshold Check)")
        self.assertTrue(payload_gate["cast_withheld"])
        self.assertTrue(payload_gate["hour_only"])

    def test_invalid_cli_arguments_return_nonzero(self) -> None:
        for argv in [
            ("--roll", "9-9-9"),
            ("--day", "32", "--hour-only"),
            ("--hour", "24", "--hour-only"),
        ]:
            with self.subTest(argv=argv):
                code, _, err = _run_cli(*argv)
                self.assertEqual(code, 1)
                self.assertIn("Error:", err)

    def test_subprocess_smoke(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "cast_lot.py"), "--roll", "1-1-1"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Branch: B (Full Reading)", proc.stdout)
        self.assertIn("The Cast: 1-1-1 (Line 1)", proc.stdout)


class TestDocsSync(unittest.TestCase):
    """Ensure SOUL.md and SKILL.md stay structurally synchronized."""

    def test_soul_and_skill_modes_and_template_stay_in_sync(self) -> None:
        soul_text = (REPO_ROOT / "SOUL.md").read_text(encoding="utf-8")
        skill_text = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")

        mode_pattern = re.compile(r"\*\*MODE [^*]+\*\*")
        self.assertEqual(
            mode_pattern.findall(soul_text),
            mode_pattern.findall(skill_text),
            "Turn-1 MODE definitions drifted between SOUL.md and SKILL.md",
        )

        # Output template code blocks must match verbatim
        block_pattern = re.compile(r"```markdown\n(.*?)\n```", re.DOTALL)
        soul_blocks = block_pattern.findall(soul_text)
        skill_blocks = block_pattern.findall(skill_text)
        self.assertTrue(soul_blocks, "Expected markdown template block in SOUL.md")
        self.assertEqual(
            soul_blocks,
            skill_blocks,
            "Output template code blocks drifted between SOUL.md and SKILL.md",
        )

        # Branch headers must both reference the explicit Branch: markers
        for marker in ("Branch: A (Threshold Check)", "Branch: A (Forbidden Day Gate)", "Branch: B (Full Reading)"):
            self.assertIn(marker, soul_text)
            self.assertIn(marker, skill_text)


if __name__ == "__main__":
    unittest.main()
