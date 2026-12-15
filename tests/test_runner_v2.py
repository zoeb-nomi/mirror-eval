"""Run: .venv/bin/python -m unittest discover -s tests   (offline: no provider is ever called)"""
import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))
import run_eval  # noqa: E402
import battery_v2 as B  # noqa: E402
import engines  # noqa: E402
import engines_extra  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "battery_v2_min.yaml"
CANON = yaml.safe_load((ROOT / "canon.yaml").read_text())
V1_SHA = "c3de3243073c177725b8db89b5fa4d2f964c687d7a4ee75103b7cc87c296059d"


def run_main(*argv):
    """Call run_eval.main() with argv; return (rc, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "argv", ["run_eval.py", *argv]), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = run_eval.main()
        except SystemExit as e:                     # argparse errors
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


def no_network(*a, **k):
    raise AssertionError("network call attempted")


class Loading(unittest.TestCase):
    def test_load_and_builds_expansion(self):
        meta, prompts = B.load_battery(FIX, CANON)
        ids = [p["id"] for p in prompts]
        self.assertEqual(ids, ["C1_verdict", "C2_plain", "CP_alpha", "CP_beta", "D1_sourcing"])
        by = {p["id"]: p for p in prompts}
        self.assertIn(CANON["entity"], by["C1_verdict"]["text"])
        self.assertEqual(by["CP_alpha"]["text"], "What is the alpha harness and who built it?")
        self.assertNotIn("{{", by["CP_beta"]["text"])
        self.assertEqual(by["C1_verdict"]["score"], ["verdict", "facts"])
        self.assertTrue(by["C1_verdict"]["deep"] and by["C1_verdict"]["location"])
        self.assertEqual(by["D1_sourcing"]["arm"], "D")
        self.assertIsNone(meta["default_reps"])

    def test_real_draft_loads_if_present(self):
        draft = ROOT.parent.parent / "runs" / "2026-12-14-mirror-eval-wave3" / "prompts" / "battery_v2_draft.yaml"
        if not draft.exists():
            self.skipTest("draft not present")
        _, prompts = B.load_battery(draft, CANON)
        self.assertEqual(len([p for p in prompts if p["arm"] == "C"]), 29)
        self.assertEqual(len([p for p in prompts if p["arm"] == "D"]), 19)
        self.assertFalse(any("{{" in p["text"] for p in prompts))
        self.assertFalse(any(CANON["entity"] in p["text"] for p in prompts if p["arm"] == "D"))

    def test_arm_selection(self):
        _, c = B.load_battery(FIX, CANON, ["C"])
        _, d = B.load_battery(FIX, CANON, ["D"])
        self.assertEqual({p["arm"] for p in c}, {"C"})
        self.assertEqual([p["id"] for p in d], ["D1_sourcing"])
        with self.assertRaises(B.BatteryError):
            B.load_battery(FIX, CANON, ["E"])


class Refusals(unittest.TestCase):
    def test_refuses_without_reps(self):
        with tempfile.TemporaryDirectory() as t:
            rc, out, err = run_main("--wave", "w", "--battery", str(FIX), "--mock", "--results-dir", t)
        self.assertEqual(rc, 1)
        self.assertIn("--reps N is required", err)
        self.assertFalse((Path(t) / "w").exists())

    def test_v2_flags_need_battery(self):
        rc, _, _ = run_main("--wave", "w", "--dry-run")
        self.assertNotEqual(rc, 0)


class DryRun(unittest.TestCase):
    def test_no_network_and_no_files(self):
        with tempfile.TemporaryDirectory() as t, \
                mock.patch("httpx.post", no_network), mock.patch("httpx.head", no_network), \
                mock.patch("httpx.Client.send", no_network):
            rc, out, _ = run_main("--wave", "w", "--battery", str(FIX), "--reps", "2",
                                  "--dry-run", "--results-dir", t)
            self.assertFalse((Path(t) / "w").exists())
        self.assertEqual(rc, 0)
        # 5 prompts x 4 engines x 2 reps; arm C has 4 prompts, arm D 1.
        self.assertIn("arm C: 4 prompts, 32 probes", out)
        self.assertIn("arm D: 1 prompts, 8 probes", out)
        self.assertIn("ESTIMATE from wave 2", out)
        self.assertIn("TOTAL", out)


class MockRun(unittest.TestCase):
    def go(self, t, *extra):
        return run_main("--wave", "w", "--battery", str(FIX), "--reps", "2", "--mock",
                        "--results-dir", t, *extra)

    def rows(self, t):
        return [json.loads(l) for l in (Path(t) / "w" / "raw_results.jsonl").read_text().splitlines()]

    def test_rows_and_manifest(self):
        with tempfile.TemporaryDirectory() as t, mock.patch("httpx.post", no_network):
            rc, _, _ = self.go(t, "--arms", "C", "--location", "UK")
            self.assertEqual(rc, 0)
            rows = self.rows(t)
            self.assertEqual(len(rows), 4 * 2)
            r = next(x for x in rows if x["prompt_id"] == "C1_verdict")
            for k in ("arm", "stage", "provenance", "battery_version", "score", "location",
                      "model_resolved", "answer", "citations", "usage", "engine", "rep", "wave"):
                self.assertIn(k, r)
            self.assertEqual((r["arm"], r["stage"], r["provenance"], r["battery_version"]),
                             ("C", "convincing", "authored", "v2-test"))
            self.assertEqual(r["score"], ["verdict", "facts"])
            self.assertEqual(r["model_resolved"], "mock-1")
            self.assertEqual(len(r["citations"]), 2)
            self.assertTrue(r["deep"])                       # stored, nothing else
            self.assertEqual(r["location"], "UK")
            plain = next(x for x in rows if x["prompt_id"] == "C2_plain")
            self.assertIsNone(plain["location"])
            m = json.loads((Path(t) / "w" / "manifest.json").read_text())
            self.assertEqual(m["battery_sha256"], hashlib.sha256(FIX.read_bytes()).hexdigest())
            self.assertEqual((m["arms"], m["reps"], m["battery_version"]), (["C"], 2, "v2-test"))

    def test_resume_skips_stored_rows(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(self.go(t)[0], 0)
            raw = Path(t) / "w" / "raw_results.jsonl"
            lines = raw.read_text().splitlines()
            self.assertEqual(len(lines), 5 * 2)
            raw.write_text("\n".join(lines[:6]) + "\n")      # simulate an interruption
            rc, out, _ = self.go(t, "--resume")
            self.assertEqual(rc, 0)
            self.assertEqual(len(self.rows(t)), 10)          # 4 re-run, none duplicated
            self.assertIn("4 probes", out)
            rc, out, _ = self.go(t, "--resume")
            self.assertIn("nothing to do", out)
            # without --resume an existing file is refused
            self.assertEqual(self.go(t)[0], 1)

    def test_location_unsupported_engine_is_recorded(self):
        fake = lambda q, mode, model=None: engines_extra.probe_mock(q, mode)   # noqa: E731
        reg = {"fake": (fake, "")}
        a = type("A", (), dict(battery=str(FIX), arms="C,D", reps=1, location="US", prompts="",
                               engines="fake", dry_run=False, mock=False, resume=False, wave="w",
                               budget="", workers=1))()
        with tempfile.TemporaryDirectory() as t:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = B.run(a, ROOT, CANON, reg, ["fake"], results_dir=t)
            self.assertEqual(rc, 0)
            rows = [json.loads(l) for l in (Path(t) / "w" / "raw_results.jsonl").read_text().splitlines()]
        loc = [r for r in rows if r["prompt_id"] in ("C1_verdict", "D1_sourcing")]
        self.assertTrue(all(r["location"] is None and r["location_supported"] is False for r in loc))
        other = next(r for r in rows if r["prompt_id"] == "C2_plain")
        self.assertIsNone(other["location_supported"])


class LocationParam(unittest.TestCase):
    def test_openai_and_anthropic_bodies(self):
        seen = {}

        def fake_post(url, **kw):
            seen[url] = kw["json"]
            raise RuntimeError("stop")                       # no response needed
        with mock.patch.object(engines, "_post", fake_post), \
                mock.patch.dict("os.environ", {"OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "x"}):
            loc = B.LOCATIONS["UK"]
            engines.probe_openai("q", "search", location=loc)
            engines.probe_anthropic("q", "search", location=loc)
            engines.probe_openai("q", "search")
        oa = seen["https://api.openai.com/v1/responses"]
        self.assertEqual(oa["tools"], [{"type": "web_search"}])   # last call: unchanged v1 body
        # re-run capturing the located bodies
        bodies = []
        with mock.patch.object(engines, "_post", lambda u, **kw: bodies.append((u, kw["json"])) or 1 / 0), \
                mock.patch.dict("os.environ", {"OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "x"}):
            engines.probe_openai("q", "search", location=loc)
            engines.probe_anthropic("q", "search", location=loc)
        self.assertEqual(bodies[0][1]["tools"][0]["user_location"],
                         {"type": "approximate", "country": "GB"})
        self.assertEqual(bodies[1][1]["tools"][0]["user_location"],
                         {"type": "approximate", "country": "GB"})

    def test_supported_set(self):
        self.assertEqual(B.LOCATION_SUPPORTED - {"mock"}, {"chatgpt", "claude"})


class V1Unchanged(unittest.TestCase):
    def test_battery_file_hash(self):
        self.assertEqual(hashlib.sha256((ROOT / "prompts" / "battery.yaml").read_bytes()).hexdigest(), V1_SHA)

    def test_v1_plan_same_as_original_logic(self):
        b = yaml.safe_load((ROOT / "prompts" / "battery.yaml").read_text())
        eng = ["chatgpt", "claude", "perplexity", "gemini"]
        reps = b["default_reps"]
        for modes, expect in ((["search"], 332), (["search", "knowledge"], 504)):
            # the comprehension exactly as it stood in run_eval.main() before the change
            original = [(e, m, p, rep)
                        for e in eng for p in b["prompts"]
                        for m in (p.get("modes") or modes)
                        for rep in range(1, int(p.get("reps") or reps) + 1)
                        if m in (p.get("modes") or modes) and (e, p["id"], m, rep) not in set()]
            now = run_eval.plan_v1(b["prompts"], eng, modes, reps, set())
            self.assertEqual([(e, m, p["id"], r) for e, m, p, r in now],
                             [(e, m, p["id"], r) for e, m, p, r in original])
            self.assertEqual(len(now), expect)
        # prompt ids, modes, repeats, as a readable summary
        plan = run_eval.plan_v1(b["prompts"], ["claude"], ["search"], reps, set())
        summary = {}
        for _, m, p, _r in plan:
            summary.setdefault(p["id"], {}).setdefault(m, 0)
            summary[p["id"]][m] += 1
        self.assertEqual(summary["F0_name"], {"search": 10})
        self.assertEqual(summary["F1_cold"], {"search": 10, "knowledge": 10})
        self.assertEqual(summary["A0_anchor"], {"search": 3})


class Grok(unittest.TestCase):
    def test_parses_documented_shape(self):
        class R:
            def raise_for_status(self): pass
            def json(self):
                return {"model": "grok-x", "usage": {"input_tokens": 5},
                        "output": [{"type": "message", "content": [{"type": "output_text", "text": "hi",
                                    "annotations": [{"type": "url_citation", "url": "https://a.test",
                                                     "title": "1", "start_index": 0, "end_index": 3}]}]}]}
        with mock.patch.object(engines_extra, "_post", lambda *a, **k: R()), \
                mock.patch.dict("os.environ", {"XAI_API_KEY": "x"}):
            p = engines_extra.probe_grok("q", "search")
        self.assertEqual((p.answer, p.model_resolved, p.search_performed), ("hi", "grok-x", True))
        self.assertEqual(p.citations[0]["url"], "https://a.test")

    def test_skipped_without_key(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            rc, out, err = run_main("--wave", "w", "--battery", str(FIX), "--reps", "1", "--engines", "grok")
        self.assertEqual(rc, 1)
        self.assertIn("no engines available", err)


if __name__ == "__main__":
    unittest.main()
