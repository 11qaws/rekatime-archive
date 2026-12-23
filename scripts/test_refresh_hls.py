"""No network access or real signed paths required."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import refresh_hls as h

NOW = 1800000000
ROWS = [{"date": "2026-12-01", "video_id": "101", "platform": "chzzk"},
        {"date": "2026-12-02", "video_id": "102", "platform": "chzzk"}]
D1, D2 = (s["date"] for s in ROWS)


def link(hours):
    stamp = NOW + hours * 3600
    return {"url": f"https://stream.example.invalid/list?exp={stamp}", "exp": stamp}


GOOD = (link(17)["url"], "")
FAIL = ("", "fail")
GONE = ("", "gone")


@patch("refresh_hls.time.sleep", return_value=None)
class Renewal(unittest.TestCase):
    def test_retains_only_live_fallback_and_never_trusts_exp_field(self, _):
        for hours in (2, -1):
            old = {**link(hours), "exp": NOW + 24 * 3600}
            result = h.refresh(ROWS, [], {"sessions": {D1: old}},
                               Mock(side_effect=[FAIL, FAIL, GOOD]), NOW)
            self.assertEqual(result["sessions"].get(D1), link(hours) if hours > 0 else None)
            self.assertEqual(result["sessions"][D2], link(17))
            self.assertEqual(result["pending"], ["101"])
            self.assertFalse(result["gone"])

    def test_404_is_separate_from_expiry(self, _):
        result = h.refresh(ROWS, [], {"sessions": {D2: link(1)}},
                           Mock(side_effect=[GOOD, GONE]), NOW)
        self.assertNotIn(D2, result["sessions"])
        self.assertEqual(result["gone"], [{"date": D2, "video_id": "102"}])
        self.assertNotIn("pending", result)

    def test_partial_recovery_and_alternate(self, _):
        lookup = Mock(side_effect=[FAIL, GOOD, GOOD, GOOD])
        result = h.refresh(ROWS, ["103"], {}, lookup, NOW)
        self.assertEqual(lookup.call_count, 4)
        self.assertEqual(result["videos"]["103"], link(17))
        self.assertNotIn("pending", result)

    def test_unknown_expiry_and_insecure_paths_cannot_replace(self, _):
        for bad in ("https://example.invalid/list", "http://example.invalid/?exp=1999999999",
                    link(-2)["url"], "https://[broken"):
            response = (bad, "")
            result = h.refresh(ROWS, [], {"sessions": {D1: link(9)}},
                               Mock(side_effect=[response, response, GOOD]), NOW)
            self.assertEqual(result["sessions"][D1], link(9))
            self.assertEqual(result["pending"], ["101"])

    def test_shorter_lifetime_does_not_regress(self, _):
        result = h.refresh(ROWS, [], {"sessions": {D1: link(18)}}, Mock(return_value=GOOD), NOW)
        self.assertEqual(result["sessions"][D1], link(18))
        self.assertEqual(h.expires_at(link(17)["url"] + "&exp=123"), 123)

    def test_duplicate_date_refused(self, _):
        with self.assertRaises(ValueError):
            h.refresh([ROWS[0], ROWS[0]], [], {}, Mock(), NOW)

    def test_total_failure_never_changes_prior_file(self, _):
        for answers in ([FAIL, FAIL, FAIL, FAIL], [GONE, FAIL, FAIL]):
            with self.assertRaises(RuntimeError):
                h.refresh(ROWS, [], {"sessions": {D2: link(7)}}, Mock(side_effect=answers), NOW)

    def test_all_targets_404_publishes_gone_once(self, _):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "sessions.json").write_text(json.dumps(ROWS), encoding="utf-8")
            path = folder / "hls.json"
            path.write_text(json.dumps({"sessions": {D2: link(6)}}), encoding="utf-8")
            args = ["refresh_hls.py", "--force"]
            with patch.object(h, "DATA", folder), patch.object(h, "OUT", path), \
                    patch.object(sys, "argv", args), patch.object(h, "alternate_video_ids", return_value=["103"]), \
                    patch.object(h, "chzzk_hls", return_value=GONE) as lookup:
                with patch.object(h.time, "time", return_value=NOW):
                    h.main()
                first = path.read_bytes()
                self.assertEqual(json.loads(first), {
                    "sessions": {}, "videos": {}, "generated_at": NOW,
                    "gone": [{"date": D1, "video_id": "101"}, {"date": D2, "video_id": "102"},
                             {"video_id": "103"}],
                })
                with patch.object(h.time, "time", return_value=NOW + 4 * 3600):
                    h.main()
                self.assertEqual(path.read_bytes(), first)
                self.assertEqual(lookup.call_count, 6)
                lookup.side_effect = [GONE, GONE, FAIL, FAIL]
                with self.assertRaises(RuntimeError):
                    h.main()
                self.assertEqual(path.read_bytes(), first)

    def test_cli_commits_healthy_entries_before_reporting_partial_failure(self, _):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "sessions.json").write_text(json.dumps(ROWS), encoding="utf-8")
            path = folder / "hls.json"
            path.write_text(json.dumps({"sessions": {D2: link(6)}}), encoding="utf-8")
            output = folder / "output.txt"
            args = ["refresh_hls.py", "--data", tmp, "--out", str(path), "--force"]
            with patch.object(h, "DATA", folder), patch.object(h, "OUT", path), \
                    patch.object(sys, "argv", args), patch.object(h.time, "time", return_value=NOW), \
                    patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}):
                with patch.object(h, "chzzk_hls", side_effect=[GOOD, FAIL, FAIL]):
                    h.main()
                self.assertEqual(json.loads(path.read_text("utf-8"))["sessions"], {D1: link(17), D2: link(6)})
                self.assertEqual(output.read_text("utf-8").strip(), "pending=1")
                old = path.read_bytes()
                with patch.object(h, "chzzk_hls", return_value=FAIL), self.assertRaises(RuntimeError):
                    h.main()
                self.assertEqual(path.read_bytes(), old)
