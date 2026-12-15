#!/usr/bin/env python3
"""String-rule fact check of stored Mirror Eval answers against a fact list.

No model calls, no network. First half of a two-step scorer: a later step asks a
model yes/no questions only where strings cannot decide.

    .venv/bin/python src/factcheck.py --facts <facts.yaml> --waves 2026-08-06 2026-09-04 --out <dir>

Match rule (same as v2/dossier/metrics.py field_accuracy, canon README "Match rules"):
a token starting with a capital letter is matched case-sensitively as a whole
word; any other token is a case-insensitive substring. A rule matches when every
`all` token matches AND, if `any` is non-empty, at least one `any` token matches.
A `match` given as a plain list means `any`.

CANDIDATES. A hit on `facts` is treated as the fact being stated. A hit on
`superseded`, `not_to_be_said`, `false_claims` or `wrong_person_markers` is only
a CANDIDATE: a string hit, not a verified claim ("he is no longer at Keka"
contains "Keka"). Those columns carry the word `candidate`, and
spot_check_sample.csv exists so a human can check them.

An entry with no usable match, or `matchable: false`, is reported in
unscored.csv and never counted as zero.

Probe rule: citations.dedupe_probes (drop errored/empty, last row per
engine, prompt_id, mode, rep). Both search and knowledge modes; `mode` is a column.
Outputs hold counts and ids; spot_check_sample.csv holds answer snippets and
must stay on this Mac.
"""
import argparse
import csv
import random
import re
import sys
from collections import defaultdict
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from citations import dedupe_probes, load_raw  # noqa: E402

CAND_LISTS = ("superseded", "not_to_be_said", "false_claims", "wrong_person")
SEED = 20261214
SAMPLE_SIZE = 80
SNIP = 160


# ---------------------------------------------------------------- matching
def token_span(token, text):
    """(start, end) of the first match of one token in text, or None."""
    token = str(token)
    if not token:
        return None
    if token[:1].isupper():
        m = re.search(r"\b" + re.escape(token) + r"\b", text)
        return m.span() if m else None
    i = text.lower().find(token.lower())
    return (i, i + len(token)) if i >= 0 else None


def token_match(token, text):
    return token_span(token, text) is not None


def normalise_match(match):
    """-> {'all': [...], 'any': [...]} of strings. A plain list means any."""
    if isinstance(match, (list, tuple)):
        return {"all": [], "any": [str(t) for t in match if str(t)]}
    if isinstance(match, dict):
        return {k: [str(t) for t in (match.get(k) or []) if str(t)] for k in ("all", "any")}
    return {"all": [], "any": []}


def is_usable(entry, match):
    return entry.get("matchable") is not False and bool(match["all"] or match["any"])


def rule_match(match, text):
    """(matched, first_span). first_span = span of the first matched token (all first, then any)."""
    text = text or ""
    first = None
    for t in match["all"]:
        sp = token_span(t, text)
        if sp is None:
            return False, None
        first = first or sp
    if match["any"]:
        for t in match["any"]:
            sp = token_span(t, text)
            if sp is not None:
                return True, first or sp
        return False, None
    return True, first


# ---------------------------------------------------------------- fact list
def load_facts(path):
    """-> (rules, unscored). rules: {list_name: [(id, match, extra)]}."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    rules = {k: [] for k in ("facts",) + CAND_LISTS}
    unscored = []
    for lname, key in (("facts", "facts"), ("superseded", "superseded"),
                       ("not_to_be_said", "not_to_be_said"), ("false_claims", "false_claims")):
        for e in data.get(key) or []:
            eid = str(e.get("id"))
            m = normalise_match(e.get("match"))
            if not is_usable(e, m):
                why = "matchable: false" if e.get("matchable") is False else "no usable match rule"
                unscored.append({"list": lname, "id": eid, "reason": why})
                continue
            extra = {"category": e.get("category") or "",
                     "published_since_wave2": str(e.get("published_since_wave2", "unknown")).lower()}
            rules[lname].append((eid, m, extra))
    for i, s in enumerate(data.get("wrong_person_markers") or [], 1):
        if str(s):
            rules["wrong_person"].append((f"wp{i:02d}:{s}", {"all": [], "any": [str(s)]}, {}))
    return rules, unscored


# ---------------------------------------------------------------- per answer
def check_answer(text, rules, question=""):
    """-> {list_name: {id: first_span}} for every rule that matched.

    A fact whose rule already matches the QUESTION is not credited: the engine may only be
    repeating what the asker supplied ("...improved precision from 0.981 to 0.994. Can you
    verify?"). Those ids go under the key "given" and are left out of that fact's recall
    for that probe, numerator and denominator both.
    """
    out = {}
    given = set()
    for lname, entries in rules.items():
        hits = {}
        for eid, m, _ in entries:
            if lname == "facts" and question and rule_match(m, question)[0]:
                given.add(eid)
                continue
            ok, sp = rule_match(m, text)
            if ok:
                hits[eid] = sp
        out[lname] = hits
    out["given"] = given
    return out


def snippet(text, span, width=SNIP):
    if span is None:
        return ""
    a, b = span
    return re.sub(r"\s+", " ", text[max(0, a - width):b + width]).strip()


def check_probes(probes, rules):
    return [(p, check_answer(p.get("answer") or "", rules, p.get("question") or "")) for p in probes]


# ---------------------------------------------------------------- aggregation
def _share(n, d):
    return f"{n / d:.3f}" if d else ""


def aggregate(wave_checked, rules):
    """wave_checked: {wave: [(probe, hits)]} -> (recall, engines, prompts) row lists."""
    fact_entries = rules["facts"]
    recall, engines, prompts = [], [], []
    for wave in sorted(wave_checked):
        groups = defaultdict(list)
        for p, h in wave_checked[wave]:
            groups[(p.get("engine"), p.get("mode"))].append((p, h))
        for (eng, mode) in sorted(groups, key=str):
            items = groups[(eng, mode)]
            n = len(items)
            for fid, _, extra in fact_entries:
                k = sum(1 for _, h in items if fid in h["facts"])
                g = sum(1 for _, h in items if fid in h.get("given", ()))
                recall.append({"wave": wave, "engine": eng, "mode": mode, "fact_id": fid,
                               "category": extra["category"],
                               "published_since_wave2": extra["published_since_wave2"],
                               "probes": n - g, "probes_given_in_prompt": g,
                               "probes_stating": k, "share": _share(k, n - g)})
            counts = [len(h["facts"]) for _, h in items]
            row = {"wave": wave, "engine": eng, "mode": mode, "probes": n,
                   "facts_scored": len(fact_entries),
                   "mean_facts_stated_per_answer": f"{sum(counts) / n:.3f}",
                   "share_answers_stating_none": _share(sum(1 for c in counts if c == 0), n)}
            for ln in CAND_LISTS:
                row[f"{ln}_candidate"] = _share(sum(1 for _, h in items if h[ln]), n)
            engines.append(row)
            byp = defaultdict(list)
            for p, h in items:
                byp[p.get("prompt_id")].append(len(h["facts"]))
            for pid in sorted(byp, key=str):
                c = byp[pid]
                prompts.append({"wave": wave, "engine": eng, "mode": mode, "prompt_id": pid,
                                "probes": len(c),
                                "mean_facts_stated_per_answer": f"{sum(c) / len(c):.3f}"})
    return recall, engines, prompts


def spot_sample(wave_checked, size=SAMPLE_SIZE, seed=SEED):
    """Fixed-seed sample spread round-robin across (engine, list); one row per probe+list+id."""
    pool = defaultdict(list)
    for wave in sorted(wave_checked):
        for p, h in wave_checked[wave]:
            text = p.get("answer") or ""
            for ln, hits in h.items():
                if ln == "given":
                    continue
                for eid, sp in sorted(hits.items()):
                    pool[(p.get("engine"), ln)].append({
                        "wave": wave, "engine": p.get("engine"), "prompt_id": p.get("prompt_id"),
                        "rep": p.get("rep"), "list": ln if ln != "facts" else "facts", "id": eid,
                        "snippet": snippet(text, sp), "mode": p.get("mode")})
    rng = random.Random(seed)
    keys = sorted(pool, key=str)
    for k in keys:
        pool[k] = sorted(pool[k], key=lambda r: (r["wave"], str(r["prompt_id"]), str(r["rep"]),
                                                 str(r["mode"]), r["id"]))
        rng.shuffle(pool[k])
    out = []
    while len(out) < size and any(pool[k] for k in keys):
        for k in keys:
            if pool[k] and len(out) < size:
                out.append(pool[k].pop())
    return out


# ---------------------------------------------------------------- output
def write_csv(path, fields, rows):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def run(facts_path, waves, out_dir, root=None):
    rules, unscored = load_facts(facts_path)
    wave_checked = {w: check_probes(dedupe_probes(load_raw(w, root)), rules) for w in waves}
    recall, engines, prompts = aggregate(wave_checked, rules)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    write_csv(out / "fact_recall.csv", ["wave", "engine", "mode", "fact_id", "category",
              "published_since_wave2", "probes", "probes_given_in_prompt", "probes_stating", "share"], recall)
    write_csv(out / "engine_summary.csv", ["wave", "engine", "mode", "probes", "facts_scored",
              "mean_facts_stated_per_answer", "share_answers_stating_none",
              "superseded_candidate", "not_to_be_said_candidate", "false_claim_candidate",
              "wrong_person_candidate"], [
        {**{k: v for k, v in r.items() if not k.endswith("_candidate")},
         "superseded_candidate": r["superseded_candidate"],
         "not_to_be_said_candidate": r["not_to_be_said_candidate"],
         "false_claim_candidate": r["false_claims_candidate"],
         "wrong_person_candidate": r["wrong_person_candidate"]} for r in engines])
    write_csv(out / "prompt_summary.csv", ["wave", "engine", "mode", "prompt_id", "probes",
              "mean_facts_stated_per_answer"], prompts)
    write_csv(out / "unscored.csv", ["list", "id", "reason"], unscored)
    write_csv(out / "spot_check_sample.csv", ["wave", "engine", "prompt_id", "rep", "list", "id",
              "snippet", "mode"], spot_sample(wave_checked))
    return {"facts_scored": len(rules["facts"]), "unscored": len(unscored),
            "probes": sum(len(v) for v in wave_checked.values())}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--facts", required=True)
    ap.add_argument("--waves", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if not Path(a.facts).exists():
        print(f"facts file not found: {a.facts}", file=sys.stderr)
        return 2
    r = run(a.facts, a.waves, a.out)
    print(f"probes={r['probes']} facts_scored={r['facts_scored']} unscored={r['unscored']} out={a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
