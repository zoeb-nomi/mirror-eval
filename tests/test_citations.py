"""Run: python3 -m pytest tests/test_citations.py -q   (or python3 -m unittest tests.test_citations)"""
import json
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))
import citations as C  # noqa: E402

POISON = ["weekday.works", "naukri.com", "portfolio-a5z.pages.dev"]
FIX = [json.loads(l) for l in (HERE / "fixtures" / "citations_sample.jsonl").read_text().splitlines()]


class Normalise(unittest.TestCase):
    def test_tracking_www_fragment_slash(self):
        self.assertEqual(C.normalise_url("https://www.zoebnomi.com/?utm_source=openai")[0], "https://zoebnomi.com")
        self.assertEqual(C.normalise_url("HTTP://WWW.ZoebNomi.com/about/#top")[0], "https://zoebnomi.com/about")
        self.assertEqual(C.normalise_url("https://x.com/a?id=3&fbclid=z&ref=q")[0], "https://x.com/a?id=3")

    def test_www_equals_bare(self):
        self.assertEqual(C.normalise_url("https://www.github.com/zoeb-nomi")[0],
                         C.normalise_url("https://github.com/zoeb-nomi/")[0])

    def test_redirects(self):
        self.assertEqual(C.normalise_url("https://www.google.com/url?q=https%3A%2F%2Fzoebnomi.com%2F&sa=U"),
                         ("https://zoebnomi.com", "ok"))
        n, st = C.normalise_url("https://vertexaisearch.cloud.google.com/grounding-api-redirect/AbC")
        self.assertEqual(st, "unresolved")
        self.assertEqual(C.classify(n, POISON, st), "unresolved_redirect")


class Classify(unittest.TestCase):
    def cl(self, u):
        n, st = C.normalise_url(u)
        return C.classify(n, POISON, st)

    def test_classes(self):
        self.assertEqual(self.cl("https://www.zoebnomi.com/x"), "owned_site")
        self.assertEqual(self.cl("https://github.com/zoeb-nomi"), "owned_github")
        self.assertEqual(self.cl("https://github.com/Zoeb-Nomi/crosssource"), "owned_github")
        self.assertEqual(self.cl("https://github.com/someone-else/zoeb-nomi"), "other_github")
        self.assertEqual(self.cl("https://github.com/zoeb-nomi-fake/x"), "other_github")
        self.assertEqual(self.cl("https://in.linkedin.com/in/zoebnomi"), "owned_linkedin")
        self.assertEqual(self.cl("https://www.linkedin.com/in/someoneelse"), "other_linkedin")
        self.assertEqual(self.cl("https://www.weekday.works/people/x"), "poisoned")
        self.assertEqual(self.cl("https://example.org/"), "other")
        self.assertEqual(self.cl("https://notzoebnomi.com/"), "other")


class Counting(unittest.TestCase):
    def setUp(self):
        self.t = C.count_all({"test": FIX}, POISON)

    def test_dedupe(self):
        u = C.dedupe_probes(FIX)
        self.assertEqual(len(u), 6)     # 8 rows - 1 error row - 1 duplicate
        self.assertFalse(any(p.get("error") for p in u))

    def test_headline(self):
        h = self.t[0]
        c = h[("test", "chatgpt")]
        self.assertEqual((c["probes"], c["probes_citing_owned_site"], c["probes_citing_owned_github"]), (2, 2, 1))
        k = h[("test", "claude")]          # knowledge probe excluded
        self.assertEqual((k["probes"], k["probes_citing_owned_site"], k["probes_citing_poisoned"],
                          k["probes_citing_owned_linkedin"], k["probes_citing_owned_github"]), (1, 0, 1, 1, 0))
        self.assertEqual(h[("test", "perplexity")]["probes_with_no_citations"], 1)

    def test_owned_pickup(self):
        o = self.t[1]
        site = o[("test", "chatgpt", "https://zoebnomi.com", "owned_site")]
        self.assertEqual((site["probes_citing"], site["total_citations"]), (1, 1))
        about = o[("test", "chatgpt", "https://zoebnomi.com/about", "owned_site")]
        self.assertEqual(about["probes_citing"], 1)
        self.assertFalse(any(k[1] == "claude" and k[3] == "owned_site" for k in o))

    def test_unresolved(self):
        self.assertEqual(self.t[4][("test", "gemini")], 1)

    def test_prompt_table(self):
        self.assertEqual(self.t[3][("test", "chatgpt", "P1")]["probes"], 2)


class Canon(unittest.TestCase):
    def test_poisoned_list_loaded(self):
        p = C.load_poisoned()
        self.assertIn("weekday.works", p)
        self.assertNotIn("any keka-era press or job listing", p)


    def test_host_counts_probe_once(self):
        """A probe citing several pages of one host is one citing probe for that host."""
        rows = {"w": [{"engine": "claude", "prompt_id": "P", "mode": "search", "rep": 0, "answer": "a",
                       "citations": [{"url": "https://en.wikipedia.org/wiki/A"},
                                     {"url": "https://en.wikipedia.org/wiki/B"},
                                     {"url": "https://en.wikipedia.org/wiki/C"}]}]}
        _, _, dom, _, _ = C.count_all(rows, ())
        d = dom[("w", "claude", "en.wikipedia.org", "other")]
        self.assertEqual((d["probes_citing"], d["total_citations"]), (1, 3))

    def test_own_posts_and_raw_files_are_owned(self):
        self.assertEqual(C.classify(C.normalise_url("https://www.linkedin.com/posts/zoebnomi_evals-activity-1")[0]), "owned_linkedin")
        self.assertEqual(C.classify(C.normalise_url("https://raw.githubusercontent.com/zoeb-nomi/crosssource/main/README.md")[0]), "owned_github")
        self.assertEqual(C.classify(C.normalise_url("https://www.linkedin.com/posts/someoneelse_x-activity-2")[0]), "other_linkedin")

if __name__ == "__main__":
    unittest.main()
