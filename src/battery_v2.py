"""
Battery v2 runner logic (arms C and D). run_eval.py calls run() only when --battery
is given; the v1 path never touches this module.

Pure functions (load, plan, estimate) are separate from run() so tests can call them
without any engine.
"""

from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import pathlib
import re
import subprocess
import threading

import yaml

from budget import Budget, estimate_cost, looks_like_out_of_credit

ARMS = ("C", "D")
MODE = "search"                       # v2 "quick": provider API, web search on
WAVE2_RAW = pathlib.Path("results") / "2026-09-04" / "raw_results.jsonl"

# --location value -> the provider's `user_location` object. Country only: no city is
# invented. Documented shape: type "approximate" + ISO 3166-1 alpha-2 country.
LOCATIONS = {
    "UK": {"type": "approximate", "country": "GB"},
    "US": {"type": "approximate", "country": "US"},
    "India": {"type": "approximate", "country": "IN"},
}
# Engines where the parameter was confirmed in the provider's official docs.
# Perplexity (documented only for its Agent API, not the Sonar chat endpoint this
# harness calls), Gemini (no location field documented for google_search) and Grok
# (placement in the request not shown) are deliberately absent.
LOCATION_SUPPORTED = {"chatgpt", "claude", "mock"}


class BatteryError(ValueError):
    pass


def sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def render(text: str, values: dict) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values.get(m.group(1), m.group(0))), text)


def load_battery(path, canon: dict, arms=ARMS) -> tuple[dict, list[dict]]:
    """Return (meta, prompts). Prompts carry arm, rendered text, and `per: builds` expanded."""
    doc = yaml.safe_load(pathlib.Path(path).read_text())
    arms = [a.strip().upper() for a in arms]
    bad = [a for a in arms if a not in ARMS]
    if bad:
        raise BatteryError(f"unknown arm(s) {bad}; choose from {list(ARMS)}")
    builds = doc.get("builds") or {}
    flat = {k: v for k, v in canon.items() if isinstance(v, str)}
    prompts: list[dict] = []
    for arm in arms:
        for pr in doc.get(f"arm_{arm}") or []:
            if pr.get("per") == "builds":
                variants = [(f"CP_{k}", {**flat, "build": phrase}) for k, phrase in builds.items()]
            elif pr.get("per"):
                raise BatteryError(f"{pr['id']}: unsupported per: {pr['per']!r}")
            else:
                variants = [(pr["id"], flat)]
            for pid, vals in variants:
                prompts.append({
                    "id": pid, "arm": arm,
                    "stage": pr.get("stage"), "provenance": pr.get("provenance"),
                    "score": list(pr.get("score") or []),
                    "deep": bool(pr.get("deep")), "location": bool(pr.get("location")),
                    "text": render(pr["text"], vals),
                })
    ids = [p["id"] for p in prompts]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        raise BatteryError(f"duplicate prompt ids: {sorted(dup)}")
    meta = {"version": doc.get("version"), "locked": bool(doc.get("locked")),
            "default_reps": doc.get("default_reps")}
    return meta, prompts


def require_reps(meta: dict, reps: int) -> int:
    if reps and reps > 0:
        return int(reps)
    raise BatteryError("--reps N is required with --battery: the v2 file's default_reps is "
                       f"{meta.get('default_reps')!r} on purpose (set from the pilot's measured "
                       "noise). Refusing to start.")


def plan(prompts, engines, reps: int, seen=frozenset(), location: str | None = None):
    """Jobs as (engine, mode, prompt, rep). `seen` holds already-stored keys."""
    return [(e, MODE, p, rep)
            for e in engines for p in prompts for rep in range(1, reps + 1)
            if job_key(e, p, rep, location) not in seen]


def _loc_for(engine: str, prompt: dict, location: str | None):
    """-> (location label stored on the row, location_supported flag, user_location object)."""
    if not (location and prompt["location"]):
        return None, None, None
    if engine in LOCATION_SUPPORTED:
        return location, True, LOCATIONS[location]
    return None, False, None


def job_key(engine: str, prompt: dict, rep: int, location: str | None) -> tuple:
    return (engine, prompt["id"], MODE, rep, _loc_for(engine, prompt, location)[0])


def done_keys(path: pathlib.Path) -> set[tuple]:
    if not path.exists():
        return set()
    out = set()
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not r.get("error"):
            out.add((r["engine"], r["prompt_id"], r["mode"], r["rep"], r.get("location")))
    return out


def plan_counts(jobs) -> dict:
    out: dict = {}
    for e, _m, p, _r in jobs:
        out.setdefault(p["arm"], {}).setdefault(e, 0)
        out[p["arm"]][e] += 1
    return out


def wave2_unit_costs(raw_path: pathlib.Path) -> dict:
    """engine -> {"n", "mean_usd", "mean_tokens"} over wave-2 search-mode rows without error,
    priced with budget.estimate_cost."""
    acc: dict = {}
    for line in raw_path.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("mode") != "search" or r.get("error"):
            continue
        u = r.get("usage") or {}
        cost = estimate_cost(r.get("model_resolved") or r.get("model") or "", u,
                             bool(r.get("search_performed")))
        tok = u.get("total_tokens") or u.get("totalTokenCount") or (
            (u.get("input_tokens") or u.get("prompt_tokens") or u.get("promptTokenCount") or 0)
            + (u.get("output_tokens") or u.get("completion_tokens")
               or u.get("candidatesTokenCount") or 0))
        a = acc.setdefault(r["engine"], [0, 0.0, 0.0])
        a[0] += 1; a[1] += cost; a[2] += tok
    return {e: {"n": n, "mean_usd": c / n, "mean_tokens": t / n} for e, (n, c, t) in acc.items()}


def dry_run_report(jobs, unit: dict, wave: str | None = None) -> tuple[str, float]:
    counts = plan_counts(jobs)
    lines = [f"DRY RUN{' ' + wave if wave else ''}: no provider call is made.", ""]
    total = 0.0
    engines = sorted({e for per in counts.values() for e in per})
    for arm in sorted(counts):
        n_prompts = len({p["id"] for _e, _m, p, _r in jobs if p["arm"] == arm})
        lines.append(f"arm {arm}: {n_prompts} prompts, {sum(counts[arm].values())} probes")
        for e in engines:
            lines.append(f"    {e:<11} {counts[arm].get(e, 0):>5} probes")
    lines += ["", "estimated cost (USD):"]
    for e in engines:
        n = sum(counts[a].get(e, 0) for a in counts)
        u = unit.get(e)
        if not u:
            lines.append(f"    {e:<11} {n:>5} probes  no wave-2 data, not estimated")
            continue
        c = n * u["mean_usd"]
        total += c
        lines.append(f"    {e:<11} {n:>5} probes x ${u['mean_usd']:.4f} (mean of {u['n']} wave-2 "
                     f"search probes, ~{u['mean_tokens']:.0f} tokens) = ${c:,.2f}")
    lines.append(f"    {'TOTAL':<11} ${total:,.2f}  (engines without wave-2 data excluded)")
    lines += ["", "This is an ESTIMATE from wave 2 (results/2026-09-04): same engines and prices "
              "from src/budget.py, old prompts. Wave-3 prompts and answers differ in length, so "
              "treat it as indicative only."]
    return "\n".join(lines), total


def _sha_or_empty(p: pathlib.Path) -> str:
    return sha256_file(p) if p.exists() else ""


def build_manifest(root, wave, battery_path, meta, arms, reps, engines, location) -> dict:
    root = pathlib.Path(root)
    frozen = ["canon.yaml", "taxonomy.yaml", "rubric.md", "prompts/battery.yaml",
              "src/engines.py", "src/judge.py"]
    m = {"wave": wave, "reps": reps, "engines": engines,
         "battery_version": meta["version"], "battery_locked": meta["locked"],
         "battery_file": str(battery_path), "battery_sha256": sha256_file(battery_path),
         "arms": list(arms), "location": location,
         "sha256": {f: _sha_or_empty(root / f) for f in frozen}}
    try:
        m["git_commit"] = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True,
                                         text=True, timeout=5).stdout.strip()
        m["git_dirty"] = bool(subprocess.run(["git", "status", "--porcelain"], cwd=root,
                                             capture_output=True, text=True, timeout=5).stdout.strip())
    except Exception:                                         # noqa: BLE001
        m["git_commit"], m["git_dirty"] = "", None
    return m


def run(a, root, canon, engines_registry: dict, available: list[str], results_dir=None) -> int:
    """`a` is the argparse namespace. engines_registry: name -> (fn, key_name)."""
    import sys
    root = pathlib.Path(root)
    battery_path = pathlib.Path(a.battery)
    arms = [x for x in a.arms.split(",") if x.strip()]
    try:
        meta, prompts = load_battery(battery_path, canon, arms)
        reps = require_reps(meta, a.reps)
    except BatteryError as e:
        print(f"REFUSING to run: {e}", file=sys.stderr)
        return 1
    if a.location and a.location not in LOCATIONS:
        print(f"REFUSING to run: --location must be one of {list(LOCATIONS)}", file=sys.stderr)
        return 1
    want = {p.strip() for p in a.prompts.split(",") if p.strip()}
    prompts = [p for p in prompts if not want or p["id"] in want]

    if a.mock:
        engines = ["mock"]
    else:
        asked = [e.strip() for e in a.engines.split(",") if e.strip()]
        if a.dry_run:
            # A dry run needs no keys: default to the engines with wave-2 cost data.
            engines = asked or [e for e in engines_registry if e != "mock" and e != "grok"]
        else:
            engines = [e for e in (asked or available) if e in available]
    if not engines:
        print("no engines available — set at least one API key (see .env.example)", file=sys.stderr)
        return 1

    resdir = pathlib.Path(results_dir) if results_dir else root / "results"
    raw = resdir / a.wave / "raw_results.jsonl"
    seen = done_keys(raw) if (a.resume and not a.dry_run) else set()
    jobs = plan(prompts, engines, reps, seen, a.location)

    if a.dry_run:
        wave2 = root / WAVE2_RAW
        unit = wave2_unit_costs(wave2) if wave2.exists() else {}
        text, _ = dry_run_report(jobs, unit, a.wave)
        print(text)
        return 0

    outdir = resdir / a.wave
    outdir.mkdir(parents=True, exist_ok=True)
    if not a.resume and raw.exists():
        print(f"!! {raw} exists. Use --resume to continue it, or move it aside.", file=sys.stderr)
        return 1
    (outdir / "manifest.json").write_text(json.dumps(
        build_manifest(root, a.wave, battery_path, meta, arms, reps, engines, a.location),
        indent=2) + "\n")
    if not jobs:
        print("nothing to do — wave already complete")
        return 0

    counts = plan_counts(jobs)
    print(f"wave={a.wave}  {len(jobs)} probes  battery={meta['version']}  reps={reps}  "
          + "  ".join(f"arm {k}: {sum(v.values())}" for k, v in sorted(counts.items()))
          + (f"  [{len(seen)} already done]" if seen else ""))
    caps = {}
    for part in a.budget.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            caps[k.strip()] = float(v)
    bud = Budget(caps)
    lock = threading.Lock()
    fh = raw.open("a")

    def one(job):
        eng, mode, pr, rep = job
        if bud.is_stopped(eng):
            return None
        fn, _ = engines_registry[eng]
        loc_label, loc_ok, loc_obj = _loc_for(eng, pr, a.location)
        p = fn(pr["text"], mode, location=loc_obj) if loc_obj else fn(pr["text"], mode)
        p.prompt_id = pr["id"]
        rec = p.to_dict() | {
            "wave": a.wave, "rep": rep, "arm": pr["arm"], "stage": pr["stage"],
            "provenance": pr["provenance"], "battery_version": meta["version"],
            "score": pr["score"], "deep": pr["deep"],
            "location": loc_label, "location_supported": loc_ok}
        with lock:
            if looks_like_out_of_credit(p.error):
                bud.halt(eng, f"out of credit / quota — {(p.error or '')[:110]}")
                print(f"  STOP {eng:<11} out of credit. Remaining probes deferred to --resume.")
                return None
            bud.add(eng, estimate_cost(p.model, p.usage, p.search_performed))
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            print(f"  {'ERR ' if p.error else '    '} {eng:<11} {pr['id']:<26} r{rep} "
                  f"{len(p.answer):>5}ch {len(p.citations):>2}cite"
                  + (f"  {p.error[:80]}" if p.error else ""))
        return p

    with cf.ThreadPoolExecutor(max_workers=a.workers) as ex:
        results = [r for r in ex.map(one, jobs) if r is not None]
    fh.close()
    print(bud.report())
    errs = [r for r in results if r.error]
    print(f"\n{len(results) - len(errs)} ok, {len(errs)} errored -> {raw}")
    if bud.stopped:
        print(f"\nWave INCOMPLETE. Top up, then re-run the same command with --resume")
        return 2
    return 0
