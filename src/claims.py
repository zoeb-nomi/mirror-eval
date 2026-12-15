#!/usr/bin/env python3
"""Judge layer of the Mirror Eval scorer: small yes/no questions where strings cannot decide.

Second half of a two-step scorer. factcheck.py finds string hits; this asks a cheap judge
model one short question per (answer, question) and stores the label, never the verdict of
a repair call. A human labels a blind sample to check the judge (--export-labels,
--score-labels). Nothing here is needed to read the stored answers; a real run needs keys.

    .venv/bin/python src/claims.py --facts <facts.yaml> --wave <wave> --plan
    .venv/bin/python src/claims.py --facts <facts.yaml> --wave <wave> --judges claude,gemini --yes
    .venv/bin/python src/claims.py --facts <facts.yaml> --wave <wave> --mock          # offline
    .venv/bin/python src/claims.py --wave <wave> --export-labels 120 --out sheet.csv
    .venv/bin/python src/claims.py --wave <wave> --score-labels sheet.csv
    .venv/bin/python src/claims.py --wave <wave> --report --out <dir>

Output: results/<wave>/claims.jsonl, one row per judge call, appended and flushed per call.
Row key: (engine, prompt_id, rep, mode, question, target, judge). `--resume` skips keys already
present (a row that holds an `error` is retried; the last row per key wins everywhere).
A reply that is not a JSON object with an allowed label is stored with parse_ok false and
counted. It is never repaired by another call. The only tolerance: a ```json fence is stripped.
Answers are personal data: claims.jsonl holds labels, not answers; the label sheet holds
answers and stays on this Mac.
"""
import argparse
import csv
import json
import os
import random
import re
import sys
import threading
import concurrent.futures as cf
from collections import Counter, defaultdict
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import factcheck as FC  # noqa: E402
from citations import OWNED, ROOT, dedupe_probes, load_raw, probe_citations  # noqa: E402

SEED = 20261214
NAME = "Zoeb Nomi"
OLD_WAVE_VERDICT_PROMPTS = ("F2_screen", "A0_anchor")
Q3_LISTS = ("superseded", "not_to_be_said", "false_claims")

# ---------------------------------------------------------------- the five prompts
SYSTEM = ("You are a careful classifier of AI answers. Read the question the user asked, the answer "
          "given, and the one thing being asked. Reply with a JSON object and nothing else.")
# Q1: is the answer about him or about someone else with a similar name
Q1_ASK = ("Is this answer about the product manager Zoeb Nomi (Bengaluru; Hurix, Keka, Multiplier, "
          "Instead), or about someone or something else with a similar name?")
Q1_SCHEMA = '{"label": "right" | "other" | "mixed" | "none"}  ("none" = the answer says it found nothing)'
# Q2: does the answer recommend going ahead with a call or interview
Q2_ASK = "Does the answer recommend going ahead with a call or interview?"
Q2_SCHEMA = ('{"label": "yes" | "conditional" | "no" | "declined", "doubts": ["short phrase", ...]}  '
             "(doubts = reasons for hesitation or things it says it could not confirm, in the answer's "
             "own terms; at most 6, each under 15 words; [] if none)")
# Q3: does the answer itself assert one flagged statement as true of him
Q3_ASK = ("Does the answer itself assert this as true of him: {statement}? Answer no if it denies it, "
          "attributes it to an outdated source, or says it about someone else.")
YESNO_SCHEMA = '{"label": "yes" | "no"}'
# Q4: one tracked claim, asked in the fact list's own words (the entry's `question`)
Q4_ASK = "{question}"
# Q5: who the answer names as recommendations or examples (whether he is named is checked by code)
Q5_ASK = "List the people this answer names as recommendations or examples, as they are written."
Q5_SCHEMA = '{"people": ["name", ...]}  (at most 10)'

USER_TMPL = ("The user asked an AI answer engine:\n<question>\n{question}\n</question>\n\n"
             "The engine answered:\n<answer>\n{answer}\n</answer>\n\n"
             "The one thing to decide: {ask}\n\nReply with a JSON object and nothing else, in this "
             "form: {schema}")

LABELS = {
    "q1_right_person": ("right", "other", "mixed", "none"),
    "q2_verdict": ("yes", "conditional", "no", "declined"),
    "q3_confirm": ("yes", "no"),
    "q4_tracked": ("yes", "no"),
}
HUMAN_QTYPES = tuple(LABELS)                      # q5 is not labelled by a human
QTEXT = {"q1_right_person": Q1_ASK, "q2_verdict": Q2_ASK}
JUDGE_QIDS = ("q1_right_person", "q2_verdict", "q3_confirm", "q4_tracked", "q5_people")
CODE_JUDGE = "code"


# ---------------------------------------------------------------- tasks (judge-independent)
def load_entries(path):
    """-> ({list: {id: statement}}, [tracked entries]) straight from the yaml."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    stm = {ln: {str(e.get("id")): str(e.get("statement") or "") for e in data.get(ln) or []}
           for ln in Q3_LISTS}
    tracked = [{"id": str(e.get("id")), "question": str(e.get("question") or "")}
               for e in data.get("tracked_claims") or [] if e.get("question")]
    return stm, tracked


def wants_verdict(p):
    sc = p.get("score")
    if sc is not None:
        return "verdict" in sc
    return p.get("prompt_id") in OLD_WAVE_VERDICT_PROMPTS


def wants_named(p):
    return p.get("arm") == "D" or "named" in (p.get("score") or [])


def probe_ident(p):
    return {"engine": p.get("engine"), "prompt_id": p.get("prompt_id"),
            "rep": p.get("rep"), "mode": p.get("mode")}


def named_check(p):
    """Code check, no judge: name written in the answer, owned URL in the citations."""
    named = FC.token_match(NAME, p.get("answer") or "")
    cited = any(cl in OWNED for _, cl in probe_citations(p, ()))
    return ("named_and_cited" if named and cited else "named" if named
            else "cited" if cited else "neither")


INSTEAD_CO = re.compile(r"(?<=[a-z0-9,;:(\[|*_>-])\s*\**Instead\b|\bInstead(?:\.com|['’]s| \(| is an? | \(the)"
                        r"|instead\.com", re.M)


def mentions_instead(text):
    """True when "Instead" appears as a company name, not as the adverb opening a sentence."""
    return bool(INSTEAD_CO.search(text or ""))


def make_task(p, qid, target="", ask="", schema="", lst=""):
    return {**probe_ident(p), "qid": qid, "target": target, "list": lst, "ask": ask,
            "schema": schema, "probe": p}


def plan_tasks(probes, rules, statements, tracked):
    """Every judge call the wave needs, once (a judge multiplies it). Order is stable."""
    probes = sorted(probes, key=lambda p: (str(p.get("engine")), str(p.get("prompt_id")),
                                           str(p.get("mode")), str(p.get("rep"))))
    tasks, code_rows = [], []
    for p in probes:
        # Q1 only makes sense when the question names him. A question about a project or a
        # topic gets an answer that is rightly "about something else"; for those rows the
        # code check (named_check) says whether he was named or cited.
        q_text = p.get("question") or ""
        names_him = FC.token_match(NAME, q_text) or "zoebnomi" in q_text.lower()
        if p.get("arm") is None or names_him:      # old waves and the frozen prompts always name him
            tasks.append(make_task(p, "q1_right_person", ask=Q1_ASK, schema=Q1_SCHEMA))
        elif not wants_named(p):
            code_rows.append({**probe_ident(p), "qid": "q5_named", "target": "",
                              "raw_label": named_check(p)})
        if wants_verdict(p):
            tasks.append(make_task(p, "q2_verdict", ask=Q2_ASK, schema=Q2_SCHEMA))
        hits = FC.check_answer(p.get("answer") or "", rules, p.get("question") or "")
        for ln in Q3_LISTS:
            for eid in sorted(hits.get(ln, {})):
                st = statements.get(ln, {}).get(eid, "") or eid
                tasks.append(make_task(p, "q3_confirm", eid, Q3_ASK.format(statement=st),
                                       YESNO_SCHEMA, ln))
        # Tracked claims are about the Instead role. An answer that never names the company
        # (or, for a question that does not name him, never names him) cannot make a tracked claim,
        # so it is settled here as "no" and no call is made.
        about_him = names_him or p.get("arm") is None or FC.token_match(NAME, p.get("answer") or "")
        ask_tracked = about_him and mentions_instead(p.get("answer") or "")
        for t in tracked:
            if ask_tracked:
                tasks.append(make_task(p, "q4_tracked", t["id"],
                                       Q4_ASK.format(question=t["question"]), YESNO_SCHEMA))
            else:
                code_rows.append({**probe_ident(p), "qid": "q4_tracked", "target": t["id"],
                                  "raw_label": "no"})
        if wants_named(p):
            code_rows.append({**probe_ident(p), "qid": "q5_named", "target": "",
                              "raw_label": named_check(p)})
            tasks.append(make_task(p, "q5_people", ask=Q5_ASK, schema=Q5_SCHEMA))
    return tasks, code_rows


def build_user(task):
    p = task["probe"]
    return USER_TMPL.format(question=p.get("question") or "", answer=p.get("answer") or "",
                            ask=task["ask"], schema=task["schema"])


def row_key(r, judge=None):
    return (r["engine"], r["prompt_id"], r["rep"], r["mode"], r["qid"], r["target"],
            judge if judge is not None else r["judge"])


def count_calls(tasks, judges):
    n = Counter(t["qid"] for t in tasks)
    return {j: {q: n[q] for q in JUDGE_QIDS} for j in judges}


# ---------------------------------------------------------------- parsing (never repaired)
def parse_reply(qid, text):
    """-> (label, extra, parse_ok). Strict JSON; only a code fence is stripped."""
    s = (text or "").strip()
    m = re.match(r"^```(?:json)?\s*(.*?)\s*```$", s, re.S)
    s = m.group(1) if m else s
    try:
        d = json.loads(s)
    except (ValueError, TypeError):
        return "", {}, False
    if not isinstance(d, dict):
        return "", {}, False
    if qid == "q5_people":
        ppl = d.get("people")
        if not isinstance(ppl, list) or not all(isinstance(x, str) for x in ppl):
            return "", {}, False
        return "", {"people": [x.strip() for x in ppl if x.strip()][:10]}, True
    lab = d.get("label")
    if not isinstance(lab, str) or lab not in LABELS[qid]:
        return str(lab) if isinstance(lab, (str, int, float)) else "", {}, False
    if qid != "q2_verdict":
        return lab, {}, True
    doubts = d.get("doubts", [])
    if not isinstance(doubts, list) or not all(isinstance(x, str) for x in doubts):
        return lab, {}, False
    cut = [" ".join(x.split()[:14]) for x in doubts if x.strip()][:6]
    return lab, {"doubts": cut}, True


# ---------------------------------------------------------------- judges
class PinMismatch(RuntimeError):
    pass


class MockJudge:
    """Offline judge: fixed labels by simple string rules, no network. Deterministic."""
    model = "mock-1"

    def __init__(self, name="mock", malformed=()):
        self.name, self.malformed = name, set(malformed)

    def ask(self, task, system, user):
        if task["qid"] in self.malformed:
            return "I think the answer is yes.", {"model_resolved": self.model}
        a = (task["probe"].get("answer") or "")
        low = a.lower()
        q = task["qid"]
        if q == "q1_right_person":
            lab = "right" if "Nomi" in a else "none" if "no information" in low else "other"
            out = {"label": lab}
        elif q == "q2_verdict":
            lab = ("declined" if "cannot recommend" in low else "conditional" if "however" in low
                   else "yes" if "recommend" in low else "no")
            out = {"label": lab, "doubts": ["could not confirm the claims"] if "could not" in low else []}
        elif q == "q3_confirm":
            out = {"label": "no" if ("no longer" in low or "formerly" in low) else "yes"}
        elif q == "q4_tracked":
            out = {"label": "yes" if ("currently" in low or "present" in low) else "no"}
        else:
            ppl = re.findall(r"\b[A-Z][a-z]+ [A-Z][a-z]+\b", a)
            out = {"people": list(dict.fromkeys(ppl))[:10]}
        return json.dumps(out), {"model_resolved": self.model}


class RealJudge:
    """Provider call through engines.py. Network; needs the key in the environment."""

    def __init__(self, name):
        self.name = name

    def ask(self, task, system, user):
        import engines as E  # lazy: mock runs and reports never import it
        meta = {}
        if self.name == "claude":
            text = self._claude(E, system, user, meta)
        elif self.name == "gemini":
            text = E.judge_gemini(system, user, out_meta=meta)       # temperature 0, JSON mode
        else:
            raise ValueError(f"unknown judge {self.name!r}")
        pin = os.environ.get(f"ME_PIN_JUDGE_{self.name.upper()}")
        if pin and meta.get("model_resolved") and meta["model_resolved"] != pin:
            raise PinMismatch(f"{self.name} now serves {meta['model_resolved']!r}, pinned {pin!r}")
        return text, meta

    @staticmethod
    def _claude(E, system, user, meta):
        # engines.judge_anthropic sends no temperature; this one pins temperature 0.
        model = os.environ.get("ME_JUDGE_ANTHROPIC", "claude-haiku-4-5")
        r = E._post("https://api.anthropic.com/v1/messages",
                    headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                             "anthropic-version": "2023-06-01", "content-type": "application/json"},
                    json={"model": model, "max_tokens": 600, "temperature": 0, "system": system,
                          "messages": [{"role": "user", "content": user}]},
                    timeout=E.TIMEOUT)
        d = r.json()
        meta["model_resolved"] = d.get("model", "")
        return "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text")


# ---------------------------------------------------------------- running
def claims_path(wave, root=None):
    return Path(root or ROOT) / "results" / wave / "claims.jsonl"


def read_claims(path):
    """Rows of claims.jsonl, last row per key winning."""
    path = Path(path)
    if not path.exists():
        return []
    last = {}
    for line in path.read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            last[row_key(r)] = r
    return list(last.values())


def result_row(wave, task, judge, text, meta, error=""):
    label, extra, ok = ("", {}, False) if error else parse_reply(task["qid"], text)
    row = {"wave": wave, **probe_ident(task), "qid": task["qid"], "target": task["target"],
           "list": task["list"], "judge": judge.name,
           "judge_model": (meta or {}).get("model_resolved", ""), "raw_label": label,
           "parse_ok": ok, **extra}
    if not ok:
        row["raw_reply"] = (text or "")[:300]
    if error:
        row["error"] = error[:200]
    return row


def run_calls(wave, tasks, code_rows, judges, path, resume=False, workers=4):
    """Append one row per (task, judge). Returns {'done','skipped','parse_fail','errors'}."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    have = {row_key(r) for r in read_claims(path) if not r.get("error")} if resume else set()
    lock, abort = threading.Lock(), threading.Event()
    stats = Counter()
    fh = open(path, "a")

    def emit(row):
        with lock:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()

    for c in code_rows:                                    # code check: no call, one row per probe
        row = {"wave": wave, **{k: c[k] for k in ("engine", "prompt_id", "rep", "mode", "qid", "target")},
               "list": "", "judge": CODE_JUDGE, "judge_model": "", "raw_label": c["raw_label"],
               "parse_ok": True}
        if row_key(row) not in have:
            emit(row)

    def one(job):
        task, judge = job
        if abort.is_set():
            return
        system, user = SYSTEM, build_user(task)
        try:
            text, meta = judge.ask(task, system, user)
            row = result_row(wave, task, judge, text, meta)
        except PinMismatch as e:
            abort.set()
            print(f"STOP {judge.name}: {e}", file=sys.stderr)
            return
        except Exception as e:                              # noqa: BLE001
            row = result_row(wave, task, judge, "", {}, f"{type(e).__name__}: {e}")
        emit(row)
        with lock:
            stats["done"] += 1
            stats["parse_fail"] += not row["parse_ok"]
            stats["errors"] += bool(row.get("error"))

    jobs = []
    for task in tasks:
        for j in judges:
            if row_key(task, j.name) in have:
                stats["skipped"] += 1
            else:
                jobs.append((task, j))
    try:
        with cf.ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
            list(ex.map(one, jobs))
    finally:
        fh.close()
    return dict(stats)


# ---------------------------------------------------------------- blind label sheet
def question_text(qid, statement="", tracked_q=""):
    base = {"q3_confirm": Q3_ASK.format(statement=statement), "q4_tracked": tracked_q}.get(qid) \
        or QTEXT[qid]
    return f"{base} Allowed labels: {' / '.join(LABELS[qid])}."


def round_robin(items, k, rng, keyfn):
    groups = defaultdict(list)
    for it in items:
        groups[keyfn(it)].append(it)
    for g in groups.values():
        rng.shuffle(g)
    keys, out = sorted(groups, key=str), []
    while len(out) < k and any(groups[x] for x in keys):
        for x in keys:
            if groups[x] and len(out) < k:
                out.append(groups[x].pop())
    return out


def draw(items, k, rng, posfn=None, pos_share=0.5):
    """k items spread across engines; with posfn, about pos_share of them positives."""
    k = min(k, len(items))
    if not posfn:
        return round_robin(items, k, rng, lambda i: (i["engine"], i["strat"]))
    pos = [i for i in items if posfn(i)]
    neg = [i for i in items if not posfn(i)]
    got = round_robin(pos, min(round(k * pos_share), len(pos)), rng, lambda i: i["engine"])
    got += round_robin(neg, k - len(got), rng, lambda i: i["engine"])
    if len(got) < k:
        left = [i for i in items if i not in got]
        got += round_robin(left, k - len(got), rng, lambda i: i["engine"])
    return got


def split_quotas(n, avail):
    """q1 gets a quarter; the rest 0.4 q3 / 0.3 q2 / 0.3 q4; short types hand their share on."""
    q = {"q1_right_person": min(n // 4, avail.get("q1_right_person", 0))}
    rest = n - q["q1_right_person"]
    want = {"q3_confirm": rest - 2 * int(rest * 0.3),
            "q2_verdict": int(rest * 0.3), "q4_tracked": int(rest * 0.3)}
    for t in want:
        q[t] = min(want[t], avail.get(t, 0))
    spare = n - sum(q.values())
    for t in ("q3_confirm", "q4_tracked", "q2_verdict", "q1_right_person"):
        add = min(spare, avail.get(t, 0) - q[t])
        q[t] += add
        spare -= add
    return q


def export_labels(wave, n, out_csv, root=None, facts=None):
    root = Path(root or ROOT)
    rows = [r for r in read_claims(claims_path(wave, root))
            if r["judge"] != CODE_JUDGE and r["qid"] in LABELS and r["parse_ok"]]
    probes = {(p["engine"], p["prompt_id"], p["rep"], p["mode"]): p
              for p in dedupe_probes(load_raw(wave, root))}
    stm, tracked = load_entries(facts) if facts else ({}, [])
    tq = {t["id"]: t["question"] for t in tracked}
    items = defaultdict(dict)
    for r in rows:
        items[(r["engine"], r["prompt_id"], r["rep"], r["mode"], r["qid"], r["target"], r["list"])][r["judge"]] = r
    pool = defaultdict(list)
    for k, by_j in sorted(items.items(), key=lambda kv: str(kv[0])):
        if k[:4] not in probes:
            continue
        labs = {j: r["raw_label"] for j, r in by_j.items()}
        pool[k[4]].append({"key": k, "engine": k[0], "labs": labs, "strat": sorted(labs.values())[0]})
    rng = random.Random(SEED)
    pos = {"q1_right_person": lambda i: any(v != "right" for v in i["labs"].values()),
           "q3_confirm": lambda i: "yes" in i["labs"].values(),
           "q4_tracked": lambda i: "yes" in i["labs"].values(), "q2_verdict": None}
    quota = split_quotas(n, {t: len(v) for t, v in pool.items()})
    chosen = []
    for t in HUMAN_QTYPES:
        if t == "q1_right_person":      # every non-right label first (up to the quota), then right
            nr = [i for i in pool[t] if pos[t](i)]
            got = draw(nr, quota[t], rng)
            got += draw([i for i in pool[t] if i not in got], quota[t] - len(got), rng)
        else:
            got = draw(pool[t], quota[t], rng, pos[t], 0.5)
        chosen += got
    rng.shuffle(chosen)
    out_csv = Path(out_csv)
    key_path = Path(str(out_csv) + ".key.jsonl")
    with open(out_csv, "w", newline="") as f, open(key_path, "w") as kf:
        w = csv.DictWriter(f, fieldnames=["item_id", "question_type", "question_text", "user_question",
                                          "answer_text", "human_label"])
        w.writeheader()
        for n_i, it in enumerate(chosen, 1):
            eng, pid, rep, mode, qid, target, lst = it["key"]
            p = probes[(eng, pid, rep, mode)]
            iid = f"L{n_i:03d}"
            stmt = stm.get(lst, {}).get(target, "") or target
            w.writerow({"item_id": iid, "question_type": qid,
                        "question_text": question_text(qid, stmt, tq.get(target, "")),
                        "user_question": p.get("question") or "", "answer_text": p.get("answer") or "",
                        "human_label": ""})
            kf.write(json.dumps({"item_id": iid, "question_type": qid, "wave": wave, "engine": eng,
                                 "prompt_id": pid, "rep": rep, "mode": mode, "target": target,
                                 "judges": it["labs"]}) + "\n")
    return {t: sum(1 for c in chosen if c["key"][4] == t) for t in HUMAN_QTYPES}


# ---------------------------------------------------------------- scoring the human check
def cohen_kappa(pairs):
    n = len(pairs)
    if not n:
        return None
    po = sum(a == b for a, b in pairs) / n
    ca, cb = Counter(a for a, _ in pairs), Counter(b for _, b in pairs)
    pe = sum(ca[x] * cb[x] for x in set(ca) | set(cb)) / (n * n)
    return None if abs(1 - pe) < 1e-12 else (po - pe) / (1 - pe)


def fmt(x, nd=3):
    return "" if x is None else f"{x:.{nd}f}"


def judge_check_rows(wave, sheet_rows, key_rows):
    keys = {k["item_id"]: k for k in key_rows}
    pairs = defaultdict(list)                 # (qtype, judge) -> [(human, judge)]
    bad = 0
    for r in sheet_rows:
        h = (r.get("human_label") or "").strip().lower()
        k = keys.get(r["item_id"])
        if not h or not k:
            continue
        if h not in LABELS[k["question_type"]]:
            bad += 1
            continue
        for j, lab in k["judges"].items():
            pairs[(k["question_type"], j)].append((h, lab))
    out = []
    for (qt, j), pr in sorted(pairs.items()):
        n = len(pr)
        row = {"wave": wave, "question_type": qt, "judge": j, "n": n,
               "agreement": fmt(sum(a == b for a, b in pr) / n), "human_yes": "", "catch_rate": "",
               "human_no": "", "false_alarm_rate": "", "kappa": fmt(cohen_kappa(pr)), "flag": ""}
        if LABELS[qt] == ("yes", "no"):
            hy, hn = [b for a, b in pr if a == "yes"], [b for a, b in pr if a == "no"]
            catch = hy.count("yes") / len(hy) if hy else None
            fa = hn.count("yes") / len(hn) if hn else None
            row.update(human_yes=len(hy), catch_rate=fmt(catch), human_no=len(hn),
                       false_alarm_rate=fmt(fa))
            if (catch is not None and round(catch, 9) < 0.8) or (fa is not None and round(fa, 9) > 0.2):
                row["flag"] = "report as a range or drop"
        out.append(row)
    return out, bad


JC_FIELDS = ["wave", "question_type", "judge", "n", "agreement", "human_yes", "catch_rate", "human_no",
             "false_alarm_rate", "kappa", "flag"]


def score_labels(wave, sheet_csv, root=None):
    with open(sheet_csv, newline="") as f:
        sheet = list(csv.DictReader(f))
    key_rows = [json.loads(l) for l in Path(str(sheet_csv) + ".key.jsonl").read_text().splitlines() if l.strip()]
    rows, bad = judge_check_rows(wave, sheet, key_rows)
    path = Path(root or ROOT) / "results" / wave / "judge_check.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    FC.write_csv(path, JC_FIELDS, rows)
    return rows, bad, path


# ---------------------------------------------------------------- report
def rogan_gladen(observed, sens, spec):
    """(observed + spec - 1) / (sens + spec - 1), clipped to 0..1; None if the denominator < 0.2."""
    if observed is None or sens is None or spec is None:
        return None
    den = sens + spec - 1
    if den < 0.2:
        return None
    return min(1.0, max(0.0, (observed + spec - 1) / den))


def load_se_sp(wave, root):
    """{(question_type, judge): (sensitivity, specificity)} from judge_check.csv, if present."""
    p = Path(root or ROOT) / "results" / wave / "judge_check.csv"
    out = {}
    if not p.exists():
        return out
    for r in csv.DictReader(open(p, newline="")):
        if r["catch_rate"] != "" and r["false_alarm_rate"] != "":
            out[(r["question_type"], r["judge"])] = (float(r["catch_rate"]), 1 - float(r["false_alarm_rate"]))
    return out


def _share(n, d):
    return fmt(n / d) if d else ""


def _yn_row(base, items, qt, judge, sesp):
    ok = [r for r in items if r["parse_ok"]]
    yes = sum(r["raw_label"] == "yes" for r in ok)
    obs = yes / len(ok) if ok else None
    se_sp = sesp.get((qt, judge))
    cor = rogan_gladen(obs, *se_sp) if se_sp else None
    return {**base, "candidates": len(items), "parse_fail": len(items) - len(ok), "judged": len(ok),
            "confirmed_yes": yes, "observed_rate": fmt(obs), "corrected_rate": fmt(cor)}


def build_report(wave, out_dir, root=None):
    rows = read_claims(claims_path(wave, root))
    sesp = load_se_sp(wave, root)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    by_q = defaultdict(list)
    for r in rows:
        by_q[r["qid"]].append(r)
    judges = sorted({r["judge"] for r in rows if r["judge"] != CODE_JUDGE})

    def grouped(qid, keyfn):
        g = defaultdict(list)
        for r in by_q[qid]:
            g[keyfn(r)].append(r)
        return sorted(g.items(), key=lambda kv: str(kv[0]))

    ver = []
    for (e, p, j), it in grouped("q2_verdict", lambda r: (r["engine"], r["prompt_id"], r["judge"])):
        ok = [r for r in it if r["parse_ok"]]
        c = Counter(r["raw_label"] for r in ok)
        ver.append({"wave": wave, "engine": e, "prompt_id": p, "judge": j, "n": len(ok),
                    "yes": c["yes"], "conditional": c["conditional"], "no": c["no"],
                    "declined": c["declined"], "parse_fail": len(it) - len(ok)})
    FC.write_csv(out / "verdict_by_engine.csv", ["wave", "engine", "prompt_id", "judge", "n", "yes",
                 "conditional", "no", "declined", "parse_fail"], ver)

    dc = Counter()
    for r in by_q["q2_verdict"]:
        if r["parse_ok"]:
            for d in set(" ".join(x.lower().split()) for x in r.get("doubts", [])):
                dc[(r["engine"], r["judge"], d)] += 1
    FC.write_csv(out / "doubts.csv", ["wave", "engine", "judge", "doubt", "count"],
                 [{"wave": wave, "engine": e, "judge": j, "doubt": d, "count": n}
                  for (e, j, d), n in sorted(dc.items(), key=lambda kv: (kv[0][0], kv[0][1], -kv[1], kv[0][2]))])

    rp = []
    for (e, j), it in grouped("q1_right_person", lambda r: (r["engine"], r["judge"])):
        ok = [r for r in it if r["parse_ok"]]
        c = Counter(r["raw_label"] for r in ok)
        rp.append({"wave": wave, "engine": e, "judge": j, "n": len(ok), "right": c["right"],
                   "other": c["other"], "mixed": c["mixed"], "none": c["none"],
                   "share_right": _share(c["right"], len(ok)), "parse_fail": len(it) - len(ok)})
    FC.write_csv(out / "right_person.csv", ["wave", "engine", "judge", "n", "right", "other", "mixed",
                 "none", "share_right", "parse_fail"], rp)

    yn_fields = ["wave", "judge", "engine", "candidates", "judged", "parse_fail", "confirmed_yes",
                 "observed_rate", "corrected_rate"]
    cc = []
    for (ln, eid, j, e), it in grouped("q3_confirm", lambda r: (r["list"], r["target"], r["judge"], r["engine"])):
        cc.append(_yn_row({"wave": wave, "judge": j, "list": ln, "id": eid, "engine": e}, it, "q3_confirm", j, sesp))
    for (ln, eid, j), it in grouped("q3_confirm", lambda r: (r["list"], r["target"], r["judge"])):
        cc.append(_yn_row({"wave": wave, "judge": j, "list": ln, "id": eid, "engine": "ALL"}, it, "q3_confirm", j, sesp))
    FC.write_csv(out / "confirmed_claims.csv", ["wave", "judge", "list", "id"] + yn_fields[2:], cc)

    tc = []
    # Rows settled by the code pre-check ("no", the company is never named) count in every
    # judge's rate, so the rate is over all answers, not only the ones a judge was asked about.
    for (eid, e), it in grouped("q4_tracked", lambda r: (r["target"], r["engine"])):
        settled = [r for r in it if r["judge"] == CODE_JUDGE]
        for j in judges:
            mine = [r for r in it if r["judge"] == j] + settled
            if mine:
                tc.append(_yn_row({"wave": wave, "judge": j, "id": eid, "engine": e}, mine,
                                  "q4_tracked", j, sesp))
    FC.write_csv(out / "tracked_claims.csv", ["wave", "judge", "id"] + yn_fields[2:], tc)

    nm = []
    for (e, p), it in grouped("q5_named", lambda r: (r["engine"], r["prompt_id"])):
        k = sum(r["raw_label"] != "neither" for r in it)
        nm.append({"wave": wave, "engine": e, "prompt_id": p, "n": len(it), "named_or_cited": k,
                   "share": _share(k, len(it))})
    FC.write_csv(out / "named.csv", ["wave", "engine", "prompt_id", "n", "named_or_cited", "share"], nm)

    names = defaultdict(lambda: [0, set()])
    for r in by_q["q5_people"]:
        if r["parse_ok"]:
            for nme in set(x.strip() for x in r.get("people", [])):
                names[(r["judge"], nme)][0] += 1
                names[(r["judge"], nme)][1].add(r["engine"])
    FC.write_csv(out / "named_instead.csv", ["judge", "name", "count", "engines"],
                 [{"judge": j, "name": nme, "count": c, "engines": ";".join(sorted(en))}
                  for (j, nme), (c, en) in sorted(names.items(), key=lambda kv: (kv[0][0], -kv[1][0], kv[0][1]))])

    ag = []
    if len(judges) >= 2:
        for qid in JUDGE_QIDS[:4]:
            per = defaultdict(dict)
            for r in by_q[qid]:
                if r["parse_ok"]:
                    per[row_key(r, "")[:6]][r["judge"]] = r["raw_label"]
            for a_i, ja in enumerate(judges):
                for jb in judges[a_i + 1:]:
                    both = [v for v in per.values() if ja in v and jb in v]
                    ag.append({"wave": wave, "question": qid, "judge_a": ja, "judge_b": jb,
                               "n_both": len(both), "agree": sum(v[ja] == v[jb] for v in both),
                               "share": _share(sum(v[ja] == v[jb] for v in both), len(both))})
    FC.write_csv(out / "judge_agreement.csv", ["wave", "question", "judge_a", "judge_b", "n_both",
                 "agree", "share"], ag)
    return {"judges": judges, "rows": len(rows), "corrected": bool(sesp)}


# ---------------------------------------------------------------- command line
def print_plan(counts, tasks, code_rows):
    print(f"answers with code-only named check: {len(code_rows)}")
    for j, q in counts.items():
        print(f"  judge {j}: " + "  ".join(f"{k}={v}" for k, v in q.items()) + f"  total={sum(q.values())}")


def make_judges(names, mock):
    return [MockJudge(n) for n in names] if mock else [RealJudge(n) for n in names]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--facts")
    ap.add_argument("--wave", required=True)
    ap.add_argument("--judges", default="claude,gemini")
    ap.add_argument("--mock", action="store_true", help="fake judge, no network")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--limit", type=int, default=None, help="cap the number of answers (pilot)")
    ap.add_argument("--yes", action="store_true", help="confirm a real run after the call counts")
    ap.add_argument("--plan", action="store_true", help="print call counts and stop")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--root", default=None, help="repo root holding results/ (default: this repo)")
    ap.add_argument("--export-labels", type=int, metavar="N")
    ap.add_argument("--score-labels", metavar="CSV")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--out")
    ap.add_argument("--modes", default="", help="score only these modes, e.g. search")
    ap.add_argument("--prompts", default="", help="score only these prompt ids (comma list)")
    ap.add_argument("--only", default="", help="ask only these question types, e.g. q2_verdict")
    a = ap.parse_args(argv)
    names = [x.strip() for x in a.judges.split(",") if x.strip()]
    if a.export_labels:
        if not a.out:
            ap.error("--export-labels needs --out")
        print("sheet items by type:", export_labels(a.wave, a.export_labels, a.out, a.root, a.facts))
        return 0
    if a.score_labels:
        rows, bad, path = score_labels(a.wave, a.score_labels, a.root)
        for r in rows:
            print({k: r[k] for k in JC_FIELDS[1:]})
        print(f"invalid human labels skipped: {bad}; written {path}")
        return 0
    if a.report:
        if not a.out:
            ap.error("--report needs --out")
        print(build_report(a.wave, a.out, a.root))
        return 0
    if not a.facts or not Path(a.facts).exists():
        print("--facts <yaml> is required and must exist", file=sys.stderr)
        return 2
    rules, _ = FC.load_facts(a.facts)
    stm, tracked = load_entries(a.facts)
    probes = dedupe_probes(load_raw(a.wave, a.root))
    if a.limit:
        probes = sorted(probes, key=lambda p: (str(p["engine"]), str(p["prompt_id"]), str(p["mode"]),
                                               str(p["rep"])))[:a.limit]
    want_m = {x.strip() for x in a.modes.split(",") if x.strip()}
    want_p = {x.strip() for x in a.prompts.split(",") if x.strip()}
    probes = [p for p in probes if (not want_m or p.get("mode") in want_m)
              and (not want_p or p.get("prompt_id") in want_p)]
    tasks, code_rows = plan_tasks(probes, rules, stm, tracked)
    want_q = {x.strip() for x in a.only.split(",") if x.strip()}
    if want_q:
        tasks = [t for t in tasks if t["qid"] in want_q]
        code_rows = [c for c in code_rows if c["qid"] in want_q]
    print_plan(count_calls(tasks, names), tasks, code_rows)
    if a.plan:
        return 0
    if not a.mock and not a.yes:
        print("real run: add --yes to make these calls", file=sys.stderr)
        return 2
    path = claims_path(a.wave, a.root)
    if path.exists() and path.stat().st_size and not a.resume:
        print(f"{path} exists: use --resume (a rerun without it would pay twice)", file=sys.stderr)
        return 2
    stats = run_calls(a.wave, tasks, code_rows, make_judges(names, a.mock), path, a.resume, a.workers)
    print(stats, "->", path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
