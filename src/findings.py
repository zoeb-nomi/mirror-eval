#!/usr/bin/env python3
"""Wave 3 findings tables from stored answers and stored scores. No model call, no network.

    python src/findings.py --repo . --out reports/wave3-tables

Reads results/<wave>/raw_results.jsonl and claims.jsonl, canon_v3.yaml (answer key) and
data/assets_2026-12.csv (asset list) in the repo. Writes csv tables and prints a short summary.
Probe rule is the harness's own: no error, non-empty answer, last row per (engine, prompt, mode, rep).
"""
import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

import yaml

NEW_WAVES = ("pilot-w3-2026-12-14", "w3-2026-12-15")      # new prompts (arms C and D)
FROZEN = ("2026-08-06", "2026-09-04", "2026-12-15")       # the seven old prompts
ENGINES = ("chatgpt", "claude", "perplexity", "gemini", "grok")
NAME = "Zoeb Nomi"
OWNED = ("owned_site", "owned_github", "owned_linkedin", "owned_x")
JUDGE = "claude"                                          # one judge this wave; "code" rows always count


def pct(n, d):
    return "" if not d else f"{100 * n / d:.0f}%"


def write(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    repo, out = Path(a.repo), Path(a.out)
    sys.path.insert(0, str(repo / "src"))
    import citations as CT
    import factcheck as FC

    poisoned = CT.load_poisoned(repo / "canon.yaml")
    rules, _ = FC.load_facts(repo / "canon_v3.yaml")
    fact_meta = {eid: extra for eid, _, extra in rules["facts"]}

    def load(wave):
        p = repo / "results" / wave / "raw_results.jsonl"
        if not p.exists():
            return []
        rows = CT.dedupe_probes(CT.load_raw(wave, repo))
        for r in rows:
            r["wave"] = wave
        return rows

    def klass(norm, status):
        p = urlsplit(norm)
        segs = [s for s in p.path.split("/") if s]
        if (p.hostname or "") in ("x.com", "twitter.com") and segs and segs[0].lower() == "zoeb_nomi":
            return "owned_x"
        return CT.classify(norm, poisoned, status)

    def urls(p):
        seen = {}
        for c in p.get("citations") or []:
            u = c.get("url") if isinstance(c, dict) else c
            if not u:
                continue
            norm, st = CT.normalise_url(u)
            seen[norm] = klass(norm, st)
        return seen                                        # {normalised url: class}, once per probe

    def names_him(p):
        q = p.get("question") or ""
        return p.get("arm") is None or FC.token_match(NAME, q) or "zoebnomi" in q.lower()

    def facts_stated(p):
        return FC.check_answer(p.get("answer") or "", rules, p.get("question") or "").get("facts") or {}

    def claims(wave):
        p = repo / "results" / wave / "claims.jsonl"
        idx = {}
        if not p.exists():
            return idx
        for line in p.read_text().splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("judge") not in (JUDGE, "code") or not r.get("parse_ok"):
                continue
            idx[(r["engine"], r["prompt_id"], r["rep"], r["mode"], r["qid"], r.get("target") or "")] = r
        return idx

    def lab(idx, p, qid, target=""):
        r = idx.get((p["engine"], p["prompt_id"], p["rep"], p["mode"], qid, target))
        return r.get("raw_label") if r else None

    new = [p for w in NEW_WAVES for p in load(w)]
    cl = {w: claims(w) for w in NEW_WAVES + FROZEN}
    engines = [e for e in ENGINES if any(p["engine"] == e for p in new)]

    # ---------------------------------------------------------------- 1. stages per engine, new prompts
    stage, verdict_rows, doubt_rows, proj_rows, disc_rows, wrong_rows = [], [], [], [], [], []
    for e in engines:
        mine = [p for p in new if p["engine"] == e]
        idx = {**cl[NEW_WAVES[0]], **cl[NEW_WAVES[1]]}
        byname = [p for p in mine if p.get("arm") == "C" and names_him(p)]
        row = {"engine": e, "by_name_answers": len(byname)}
        cls = [set(urls(p).values()) for p in byname]
        for k in OWNED:
            row["cites_" + k[6:]] = pct(sum(k in c for c in cls), len(byname))
        row["cites_any_own_page"] = pct(sum(bool(c & set(OWNED)) for c in cls), len(byname))
        q1 = [lab(idx, p, "q1_right_person") for p in byname]
        q1 = [x for x in q1 if x]
        row["right_person"] = pct(q1.count("right"), len(q1))
        row["right_person_scored"] = len(q1)
        nf = [len(facts_stated(p)) for p in byname]
        row["key_facts_per_answer"] = f"{sum(nf) / len(nf):.1f}" if nf else ""
        ever = set().union(*[set(facts_stated(p)) for p in byname]) if byname else set()
        row["key_facts_ever_stated"] = f"{len(ever)} of {len(fact_meta)}"
        wrong = 0
        for p in byname:
            hit = [k for k, r in idx.items() if k[:4] == (p["engine"], p["prompt_id"], p["rep"], p["mode"])
                   and k[4] == "q3_confirm" and r.get("raw_label") == "yes"]
            wrong += bool(hit)
            for k in hit:
                wrong_rows.append({"engine": e, "prompt_id": p["prompt_id"], "rep": p["rep"],
                                   "list": idx[k].get("list"), "claim": k[5]})
        row["answers_with_a_wrong_or_old_claim"] = pct(wrong, len(byname))
        cv = [p for p in mine if str(p["prompt_id"]).startswith("CV")]
        vc = Counter(lab(idx, p, "q2_verdict") or "unscored" for p in cv)
        row["verdict_yes"], row["verdict_conditional"] = vc["yes"], vc["conditional"]
        row["verdict_no"], row["verdict_declined"] = vc["no"], vc["declined"]
        for p in mine:
            r = idx.get((p["engine"], p["prompt_id"], p["rep"], p["mode"], "q2_verdict", ""))
            if r:
                verdict_rows.append({"engine": e, "prompt_id": p["prompt_id"], "rep": p["rep"],
                                     "verdict": r.get("raw_label")})
                for d in r.get("doubts") or []:
                    doubt_rows.append({"engine": e, "prompt_id": p["prompt_id"], "rep": p["rep"],
                                       "verdict": r.get("raw_label"), "doubt": d})
        cp = [p for p in mine if str(p["prompt_id"]).startswith("CP_")]
        for pid in sorted({p["prompt_id"] for p in cp}):
            ps = [p for p in cp if p["prompt_id"] == pid]
            named = sum(bool(FC.token_match(NAME, p.get("answer") or "")) for p in ps)
            own = sum(bool(set(urls(p).values()) & set(OWNED)) for p in ps)
            proj_rows.append({"engine": e, "project_prompt": pid, "answers": len(ps),
                              "credits_him": named, "cites_own_page": own})
        row["project_answers_crediting_him"] = pct(
            sum(bool(FC.token_match(NAME, p.get("answer") or "")) for p in cp), len(cp))
        d = [p for p in mine if p.get("arm") == "D"]
        dn = sum(bool(FC.token_match(NAME, p.get("answer") or "")) for p in d)
        dc = sum(bool(set(urls(p).values()) & set(OWNED)) for p in d)
        row["no_name_answers"] = len(d)
        row["no_name_names_him"] = pct(dn, len(d))
        row["no_name_cites_own_page"] = pct(dc, len(d))
        for pid in sorted({p["prompt_id"] for p in d}):
            ps = [p for p in d if p["prompt_id"] == pid]
            disc_rows.append({"engine": e, "prompt_id": pid, "answers": len(ps),
                              "names_him": sum(bool(FC.token_match(NAME, p.get("answer") or "")) for p in ps),
                              "cites_own_page": sum(bool(set(urls(p).values()) & set(OWNED)) for p in ps),
                              "question": (ps[0].get("question") or "")[:140]})
        stage.append(row)
    write(out / "stage_by_engine.csv", list(stage[0]) if stage else ["engine"], stage)
    write(out / "verdicts.csv", ["engine", "prompt_id", "rep", "verdict"], verdict_rows)
    write(out / "doubts.csv", ["engine", "prompt_id", "rep", "verdict", "doubt"], doubt_rows)
    write(out / "projects.csv", ["engine", "project_prompt", "answers", "credits_him", "cites_own_page"], proj_rows)
    write(out / "discovery.csv", ["engine", "prompt_id", "answers", "names_him", "cites_own_page", "question"],
          disc_rows)
    write(out / "wrong_claims.csv", ["engine", "prompt_id", "rep", "list", "claim"], wrong_rows)

    # ---------------------------------------------------------------- 2. the seven old prompts over time
    fro = []
    old_ids = [f for f, x in fact_meta.items() if x.get("published_since_wave2") == "false"]
    for w in FROZEN:
        ps = [p for p in load(w) if p.get("mode") == "search"]
        for e in ENGINES:
            mine = [p for p in ps if p["engine"] == e]
            if not mine:
                continue
            cls = [set(urls(p).values()) for p in mine]
            fs = [set(facts_stated(p)) for p in mine]
            ever = set().union(*fs)
            row = {"wave": w, "engine": e, "answers": len(mine),
                   "searched": pct(sum(bool(p.get("search_performed")) for p in mine), len(mine)),
                   "cites_site": pct(sum("owned_site" in c for c in cls), len(mine)),
                   "cites_github": pct(sum("owned_github" in c for c in cls), len(mine)),
                   "cites_linkedin": pct(sum("owned_linkedin" in c for c in cls), len(mine)),
                   "cites_x": pct(sum("owned_x" in c for c in cls), len(mine)),
                   "cites_wrong_person_source": pct(sum("poisoned" in c for c in cls), len(mine)),
                   "key_facts_per_answer": f"{sum(len(f) for f in fs) / len(mine):.1f}",
                   "older_facts_ever_stated": f"{len(ever & set(old_ids))} of {len(old_ids)}",
                   "all_facts_ever_stated": f"{len(ever)} of {len(fact_meta)}"}
            idx = cl[w]
            q1 = [x for x in (lab(idx, p, "q1_right_person") for p in mine) if x]
            row["right_person"] = pct(q1.count("right"), len(q1))
            v = Counter(lab(idx, p, "q2_verdict") for p in mine if p["prompt_id"] == "F2_screen")
            v.pop(None, None)
            row["screen_verdicts"] = " ".join(f"{k}:{n}" for k, n in sorted(v.items()))
            fro.append(row)
    write(out / "frozen_compare.csv", list(fro[0]) if fro else ["wave"], fro)

    # ---------------------------------------------------------------- 3. which pages get picked up
    assets = list(csv.DictReader((repo / "data" / "assets_2026-12.csv").open()))

    def key_of(norm):
        """Match keys a cited URL can carry: exact, repo, activity id, status id, DOI id."""
        p = urlsplit(norm)
        host, segs = (p.hostname or ""), [s for s in p.path.split("/") if s]
        keys = {norm.lower()}
        if host in ("github.com", "raw.githubusercontent.com") and len(segs) >= 2:
            keys.add(f"repo:{segs[0].lower()}/{segs[1].lower()}")
        m = re.search(r"activity[:\-](\d{15,})", norm)
        if m:
            keys.add("li:" + m.group(1))
        if host in ("x.com", "twitter.com") and len(segs) >= 3 and segs[1] == "status":
            keys.add("x:" + segs[2])
        m = re.search(r"zenodo\.(\d{6,})|zenodo\.org/records?/(\d{6,})", norm)
        if m:
            keys.add("doi:" + (m.group(1) or m.group(2)))
        return keys

    def asset_key(row):
        norm, _ = CT.normalise_url(row["url"])
        ks = key_of(norm)
        if row["channel"] == "github" and row["type"] == "repo":
            return {k for k in ks if k.startswith("repo:")}
        for pre in ("li:", "x:", "doi:"):
            if any(k.startswith(pre) for k in ks):
                return {k for k in ks if k.startswith(pre)}
        return {norm.lower()}

    amap = defaultdict(list)
    for r in assets:
        if r.get("url"):
            for k in asset_key(r):
                amap[k].append(r["asset_id"])
    w3 = new + [p for p in load("2026-12-15") if p.get("mode") == "search"]
    cited = defaultdict(Counter)                        # asset -> engine -> answers citing
    unlisted = Counter()
    for p in w3:
        hit = set()
        for norm, c in urls(p).items():
            ids = {i for k in key_of(norm) for i in amap.get(k, [])}
            hit |= ids
            if c in OWNED and not ids:
                unlisted[norm] += 1
        for i in hit:
            cited[i][p["engine"]] += 1
    n_eng = Counter(p["engine"] for p in w3)
    w3_engines = [e for e in ENGINES if n_eng[e]]
    arows = []
    for r in assets:
        c = cited.get(r["asset_id"], Counter())
        arows.append({**{k: r[k] for k in ("asset_id", "channel", "type", "title", "published_date",
                                           "since_wave2", "url")},
                      **{e: c[e] for e in w3_engines}, "answers_citing": sum(c.values()),
                      "engines_citing": sum(1 for e in w3_engines if c[e])})
    arows.sort(key=lambda r: (-r["answers_citing"], r["channel"], r["asset_id"]))
    write(out / "asset_pickup.csv", ["asset_id", "channel", "type", "title", "published_date", "since_wave2",
                                     *w3_engines, "answers_citing", "engines_citing", "url"], arows)
    summ = []
    for ch, ty in sorted({(r["channel"], r["type"]) for r in arows}):
        rs = [r for r in arows if (r["channel"], r["type"]) == (ch, ty)]
        summ.append({"channel": ch, "type": ty, "pages": len(rs),
                     "cited_at_least_once": sum(r["answers_citing"] > 0 for r in rs),
                     "new_since_sept": sum(r["since_wave2"] == "yes" for r in rs),
                     "new_cited_at_least_once": sum(r["since_wave2"] == "yes" and r["answers_citing"] > 0
                                                    for r in rs)})
    write(out / "asset_pickup_summary.csv", list(summ[0]), summ)
    write(out / "own_pages_cited_not_in_ledger.csv", ["url", "answers_citing"],
          [{"url": u, "answers_citing": n} for u, n in unlisted.most_common()])

    # ---------------------------------------------------------------- 4. each key fact, new prompts
    frows = []
    for fid, extra in fact_meta.items():
        row = {"fact_id": fid, "category": extra.get("category"),
               "published_since_sept": extra.get("published_since_wave2")}
        tot = 0
        for e in engines:
            ps = [p for p in new if p["engine"] == e and p.get("arm") == "C" and names_him(p)]
            n = sum(fid in facts_stated(p) for p in ps)
            given = sum(fid in (FC.check_answer(p.get("answer") or "", rules, p.get("question") or "")
                                .get("given") or []) for p in ps)
            row[e] = pct(n, len(ps) - given)
            tot += n
        row["answers_stating"] = tot
        frows.append(row)
    frows.sort(key=lambda r: -r["answers_stating"])
    write(out / "fact_recall_new_prompts.csv", ["fact_id", "category", "published_since_sept", *engines,
                                                "answers_stating"], frows)

    # ---------------------------------------------------------------- summary
    print("answers, new prompts:", dict(Counter(p["engine"] for p in new)))
    print("answers, old prompts by wave:", {w: dict(Counter(p["engine"] for p in load(w) if p.get("mode") == "search"))
                                            for w in FROZEN})
    for r in stage:
        print(json.dumps(r))
    for r in fro:
        print(json.dumps(r))
    for r in summ:
        print(json.dumps(r))
    print("facts never stated on new prompts:", [r["fact_id"] for r in frows if not r["answers_stating"]])
    print("tables in", out)


if __name__ == "__main__":
    main()
