"""Run: .venv/bin/python -m unittest tests.test_factcheck"""
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
import factcheck as F  # noqa: E402

FACTS = HERE / "fixtures" / "facts_sample.yaml"
ANSWERS = HERE / "fixtures" / "answers_sample.jsonl"


def stated(text, fid):
    rules, _ = F.load_facts(FACTS)
    return fid in F.check_answer(text, rules)["facts"]


class TokenRules(unittest.TestCase):
    def test_capital_whole_word_case_sensitive(self):
        self.assertTrue(F.token_match("Instead", "works at Instead, a tax platform"))
        self.assertFalse(F.token_match("Instead", "did X instead of Y"))
        self.assertFalse(F.token_match("Instead", "InsteadOf"))

    def test_lowercase_substring_case_insensitive(self):
        self.assertTrue(F.token_match("tax", "A TAXING job"))

    def test_employer_fact(self):
        self.assertTrue(stated("works at Instead, a tax platform", "F01"))
        self.assertFalse(stated("did X instead of Y, tax aside", "F01"))
        self.assertFalse(stated("Instead is a word", "F01"))  # all ok, any missing

    def test_all_and_any(self):
        self.assertFalse(stated("raised $2.7M", "F02"))          # all missing
        self.assertFalse(stated("Acme raised money", "F02"))     # any missing
        self.assertTrue(stated("Acme raised $2.7M", "F02"))

    def test_number_variants(self):
        self.assertTrue(stated("Acme raised $2.7M", "F02"))
        self.assertTrue(stated("Acme raised 2.7 million", "F02"))

    def test_plain_list_is_any(self):
        self.assertTrue(stated("see cross-source repo", "F03"))
        self.assertFalse(stated("see another repo", "F03"))


class FactList(unittest.TestCase):
    def test_unmatchable_not_scored(self):
        rules, unscored = F.load_facts(FACTS)
        ids = {u["id"]: u["reason"] for u in unscored}
        self.assertEqual(set(ids), {"F05", "F06"})
        self.assertEqual(ids["F05"], "matchable: false")
        self.assertNotIn("F05", [e[0] for e in rules["facts"]])
        self.assertEqual(len(rules["facts"]), 4)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        d = root / "results" / "w1"
        d.mkdir(parents=True)
        d.joinpath("raw_results.jsonl").write_text(ANSWERS.read_text())
        self.out = root / "out"
        F.run(FACTS, ["w1"], self.out, root=root)

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self, name):
        with open(self.out / name) as f:
            return list(csv.DictReader(f))

    def test_duplicate_probe_counted_once(self):
        r = [x for x in self.rows("fact_recall.csv")
             if x["engine"] == "e1" and x["mode"] == "search" and x["fact_id"] == "F02"][0]
        # probes: P1 reps 1,2,3 + P2 rep 1 (retried twice, errored one dropped) = 4
        self.assertEqual(r["probes"], "4")
        self.assertEqual(r["probes_stating"], "2")
        self.assertEqual(r["share"], "0.500")

    def test_engine_summary_and_candidates(self):
        s = [x for x in self.rows("engine_summary.csv") if x["engine"] == "e1"][0]
        self.assertEqual(s["facts_scored"], "4")
        self.assertEqual(s["superseded_candidate"], "0.250")
        self.assertEqual(s["false_claim_candidate"], "0.250")
        self.assertEqual(s["wrong_person_candidate"], "0.250")
        self.assertEqual(s["not_to_be_said_candidate"], "0.000")
        self.assertEqual(s["share_answers_stating_none"], "0.250")

    def test_unscored_unmatchable_not_in_recall(self):
        self.assertNotIn("F05", {x["fact_id"] for x in self.rows("fact_recall.csv")})
        self.assertEqual({x["id"] for x in self.rows("unscored.csv")}, {"F05", "F06"})

    def test_spot_check_fixed_and_flat(self):
        a = self.rows("spot_check_sample.csv")
        self.assertTrue(a)
        self.assertTrue(all("\n" not in x["snippet"] for x in a))
        self.assertTrue(any(x["list"] == "wrong_person" for x in a))
        again = F.spot_sample({"w1": F.check_probes(
            F.dedupe_probes([json.loads(l) for l in ANSWERS.read_text().splitlines()]),
            F.load_facts(FACTS)[0])})
        self.assertEqual(len(again), len(a))

    def test_both_modes_present(self):
        self.assertEqual({x["mode"] for x in self.rows("prompt_summary.csv")}, {"search", "knowledge"})



class PromptEcho(unittest.TestCase):
    """A fact the question itself supplied is not credited to the engine."""

    def test_fact_given_in_question_is_excluded(self):
        rules = {"facts": [("prec", {"all": ["0.981", "0.994"], "any": []}, {})],
                 "superseded": [], "not_to_be_said": [], "false_claims": [], "wrong_person": []}
        q = "He claims precision rose from 0.981 to 0.994. Can you verify this?"
        h = F.check_answer("Yes: 0.981 to 0.994 is documented.", rules, q)
        self.assertNotIn("prec", h["facts"])
        self.assertIn("prec", h["given"])
        h2 = F.check_answer("Precision went from 0.981 to 0.994.", rules, "Who is he?")
        self.assertIn("prec", h2["facts"])
        self.assertEqual(h2["given"], set())

if __name__ == "__main__":
    unittest.main()
