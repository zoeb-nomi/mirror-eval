"""Run: .venv/bin/python -m unittest tests.test_claims   (offline; mock judge only)"""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
import claims as C  # noqa: E402
import factcheck as FC  # noqa: E402

FACTS_SAMPLE = (HERE / "fixtures" / "facts_sample.yaml").read_text()
TRACKED = """
tracked_claims:
  - {id: trk_example_a, question: "Does the answer make example claim A?"}
  - {id: trk_example_b, question: "Does the answer make example claim B?"}
"""
OWNED_CIT = [{"url": "https://www.zoebnomi.com/?utm_source=x", "title": "t"}]
ROWS = [
    {"engine": "e1", "mode": "search", "prompt_id": "P1", "rep": 1, "question": "Who is Zoeb Nomi?",
     "answer": "Zoeb Nomi worked at Keka and at Instead."},
    {"engine": "e1", "mode": "search", "prompt_id": "F2_screen", "rep": 1, "question": "Screen him.",
     "answer": "I recommend a call. However I could not confirm the PhD. Zoeb Nomi."},
    {"engine": "e2", "mode": "search", "prompt_id": "D1", "rep": 1, "arm": "D", "score": ["named"],
     "question": "Who should I hire?", "answer": "try Jane Doe or John Smith.", "citations": []},
    {"engine": "e2", "mode": "search", "prompt_id": "D2", "rep": 1, "arm": "D", "score": ["named", "verdict"],
     "question": "Who?", "answer": "Zoeb Nomi, also Mary Jones.", "citations": OWNED_CIT},
    {"engine": "e2", "mode": "knowledge", "prompt_id": "P1", "rep": 1, "question": "q",
     "answer": "No information found.", "error": None},
]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        w = self.root / "results" / "W"
        w.mkdir(parents=True)
        (w / "raw_results.jsonl").write_text("\n".join(json.dumps(r) for r in ROWS))
        self.facts = self.root / "facts.yaml"
        self.facts.write_text(FACTS_SAMPLE + TRACKED)
        rules, _ = FC.load_facts(self.facts)
        stm, tr = C.load_entries(self.facts)
        probes = C.dedupe_probes(C.load_raw("W", self.root))
        self.tasks, self.code = C.plan_tasks(probes, rules, stm, tr)
        self.path = C.claims_path("W", self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def qs(self, pid, eng=None):
        return sorted(t["qid"] + ":" + t["target"] for t in self.tasks
                      if t["prompt_id"] == pid and (eng is None or t["engine"] == eng))


class Firing(Base):
    def test_questions_by_row(self):
        self.assertEqual(self.qs("P1", "e1"), ["q1_right_person:", "q3_confirm:S01",
                                               "q4_tracked:trk_example_a", "q4_tracked:trk_example_b"])
        self.assertIn("q2_verdict:", self.qs("F2_screen"))          # old-wave prompt id
        self.assertIn("q3_confirm:X01", self.qs("F2_screen"))
        self.assertNotIn("q2_verdict:", self.qs("P1", "e1"))        # old-wave, other prompt
        self.assertNotIn("q2_verdict:", self.qs("D1"))              # score has no verdict
        self.assertIn("q2_verdict:", self.qs("D2"))                 # score has verdict
        self.assertIn("q5_people:", self.qs("D1"))
        self.assertNotIn("q5_people:", self.qs("P1", "e1"))

    def test_named_code_check(self):
        lab = {r["prompt_id"]: r["raw_label"] for r in self.code if r["qid"] == "q5_named"}
        self.assertEqual(lab, {"D1": "neither", "D2": "named_and_cited"})

    def test_tracked_settled_by_code_when_company_absent(self):
        q4 = {(r["prompt_id"], r["target"]): r["raw_label"] for r in self.code if r["qid"] == "q4_tracked"}
        self.assertTrue(q4 and set(q4.values()) == {"no"})
        self.assertTrue(C.mentions_instead("He works at Instead, a tax platform."))
        self.assertFalse(C.mentions_instead("Instead, consider other people. He instead chose X."))

    def test_plan_counts(self):
        c = C.count_calls(self.tasks, ["a", "b"])
        self.assertEqual(c["a"], c["b"])
        self.assertEqual(c["a"]["q1_right_person"], 3)   # the two arm-D rows do not name him: no Q1
        self.assertEqual(c["a"]["q5_people"], 2)


class Running(Base):
    def run_mock(self, judges=("j1",), resume=False, **kw):
        return C.run_calls("W", self.tasks, self.code, [C.MockJudge(j, **kw) for j in judges],
                           self.path, resume)

    def rows(self):
        return [json.loads(l) for l in self.path.read_text().splitlines()]

    def test_one_call_per_item_per_judge_and_fields(self):
        self.run_mock(("j1", "j2"))
        judged = [r for r in self.rows() if r["judge"] != "code"]
        self.assertEqual(len(judged), 2 * len(self.tasks))
        r = judged[0]
        for k in ("wave", "engine", "prompt_id", "rep", "mode", "qid", "target", "judge",
                  "judge_model", "raw_label", "parse_ok"):
            self.assertIn(k, r)
        self.assertEqual(r["judge_model"], "mock-1")

    def test_resume_skips_done(self):
        self.run_mock()
        n = len(self.rows())
        st = self.run_mock(resume=True)
        self.assertEqual(len(self.rows()), n)
        self.assertEqual(st.get("done", 0), 0)
        self.assertEqual(st["skipped"], len(self.tasks))

    def test_resume_after_partial(self):
        self.run_mock()
        lines = self.path.read_text().splitlines()
        self.path.write_text("\n".join(lines[:6]) + "\n")
        self.run_mock(resume=True)
        self.assertEqual(len(C.read_claims(self.path)), len(lines))

    def test_malformed_reply_stored_not_repaired(self):
        st = self.run_mock(malformed=("q1_right_person",))
        q1 = [r for r in self.rows() if r["qid"] == "q1_right_person"]
        self.assertTrue(q1 and all(not r["parse_ok"] for r in q1))
        self.assertEqual(st["parse_fail"], len(q1))
        self.assertEqual(sum(1 for r in self.rows() if r["judge"] != "code"), len(self.tasks))  # no repair call

    def test_parse_rules(self):
        self.assertEqual(C.parse_reply("q3_confirm", '{"label": "maybe"}')[2], False)
        self.assertEqual(C.parse_reply("q3_confirm", '```json\n{"label": "yes"}\n```')[0], "yes")
        lab, ex, ok = C.parse_reply("q2_verdict", json.dumps({"label": "no", "doubts": ["x"] * 9}))
        self.assertTrue(ok)
        self.assertEqual(len(ex["doubts"]), 6)
        self.assertFalse(C.parse_reply("q5_people", '{"people": "Bob"}')[2])


class Sheet(Base):
    def test_export_has_no_judge_labels(self):
        self.run_mock = Running.run_mock.__get__(self)
        self.run_mock(("j1", "j2"))
        out = self.root / "sheet.csv"
        C.export_labels("W", 8, out, self.root, self.facts)
        text = out.read_text()
        with open(out, newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(list(rows[0]), ["item_id", "question_type", "question_text", "user_question",
                                         "answer_text", "human_label"])
        self.assertTrue(rows and all(r["human_label"] == "" for r in rows))
        self.assertNotIn("mock", text)
        self.assertNotIn("j1", text)
        keys = [json.loads(l) for l in Path(str(out) + ".key.jsonl").read_text().splitlines()]
        self.assertEqual(len(keys), len(rows))
        self.assertEqual(set(keys[0]["judges"]), {"j1", "j2"})
        q3 = [r for r in rows if r["question_type"] == "q3_confirm"]
        self.assertTrue(all("Does the answer itself assert this" in r["question_text"] for r in q3))


class Arithmetic(unittest.TestCase):
    def sheet(self, human, judges, qt="q3_confirm"):
        sheet = [{"item_id": f"L{i}", "human_label": h} for i, h in enumerate(human)]
        key = [{"item_id": f"L{i}", "question_type": qt, "judges": {"j": judges[i]}}
               for i in range(len(human))]
        return sheet, key

    def test_catch_false_alarm_kappa(self):
        # human: 5 yes, 5 no. judge: yes on 4 of the 5 human yes, yes on 1 of the 5 human no.
        human = ["yes"] * 5 + ["no"] * 5
        judge = ["yes"] * 4 + ["no"] + ["yes"] + ["no"] * 4
        rows, bad = C.judge_check_rows("W", *self.sheet(human, judge))
        r = rows[0]
        # agreement 8/10; catch 4/5; false alarm 1/5; kappa = (0.8 - 0.5) / (1 - 0.5) = 0.6
        self.assertEqual((r["n"], r["agreement"], r["catch_rate"], r["false_alarm_rate"], r["kappa"]),
                         (10, "0.800", "0.800", "0.200", "0.600"))
        self.assertEqual(r["flag"], "")

    def test_flag(self):
        human = ["yes"] * 5 + ["no"] * 5
        judge = ["yes"] * 3 + ["no"] * 2 + ["yes"] * 2 + ["no"] * 3   # catch 0.6, false alarm 0.4
        rows, _ = C.judge_check_rows("W", *self.sheet(human, judge))
        self.assertEqual(rows[0]["flag"], "report as a range or drop")

    def test_invalid_human_label_skipped(self):
        rows, bad = C.judge_check_rows("W", *self.sheet(["yes", "maybe"], ["yes", "no"]))
        self.assertEqual((bad, rows[0]["n"]), (1, 1))

    def test_rogan_gladen(self):
        # observed 0.5, sensitivity 0.9, specificity 0.8: (0.5 + 0.8 - 1) / (0.9 + 0.8 - 1) = 0.3 / 0.7
        self.assertAlmostEqual(C.rogan_gladen(0.5, 0.9, 0.8), 0.3 / 0.7)
        self.assertEqual(C.rogan_gladen(0.95, 0.9, 0.8), 1.0)        # (0.75/0.7) clipped
        self.assertEqual(C.rogan_gladen(0.1, 0.9, 0.8), 0.0)         # (-0.1/0.7) clipped
        self.assertIsNone(C.rogan_gladen(0.5, 0.6, 0.55))            # denominator 0.15 < 0.2


class Report(Base):
    def test_two_judges_kept_separate(self):
        Running.run_mock(self, ("j1", "j2"))
        # judge_check for j1 only: sens 0.9, false alarm 0.2
        jc = self.root / "results" / "W" / "judge_check.csv"
        FC.write_csv(jc, C.JC_FIELDS, [{"wave": "W", "question_type": "q4_tracked", "judge": "j1", "n": 10,
                                        "agreement": "", "human_yes": 5, "catch_rate": "0.900",
                                        "human_no": 5, "false_alarm_rate": "0.200", "kappa": "", "flag": ""}])
        out = self.root / "rep"
        C.build_report("W", out, self.root)
        rd = lambda n: list(csv.DictReader((out / n).read_text().splitlines()))
        rp = rd("right_person.csv")
        self.assertEqual({r["judge"] for r in rp}, {"j1", "j2"})
        self.assertNotIn("code", {r["judge"] for r in rp})
        tr = rd("tracked_claims.csv")
        self.assertEqual({r["judge"] for r in tr}, {"j1", "j2"})
        self.assertTrue(all(r["corrected_rate"] != "" for r in tr if r["judge"] == "j1"))
        self.assertTrue(all(r["corrected_rate"] == "" for r in tr if r["judge"] == "j2"))
        ag = rd("judge_agreement.csv")
        self.assertTrue(ag and all(r["share"] == "1.000" for r in ag))   # mock judges are identical
        nm = rd("named.csv")
        self.assertEqual(sorted((r["prompt_id"], r["named_or_cited"]) for r in nm), [("D1", "0"), ("D2", "1")])
        ni = rd("named_instead.csv")
        self.assertIn(("j1", "Jane Doe"), {(r["judge"], r["name"]) for r in ni})
        for f in ("verdict_by_engine", "doubts", "confirmed_claims"):
            self.assertTrue((out / f"{f}.csv").exists())


if __name__ == "__main__":
    unittest.main()
