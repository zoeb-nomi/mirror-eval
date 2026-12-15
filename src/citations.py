#!/usr/bin/env python3
"""Per-URL citation counts from stored Mirror Eval probe records.

No model calls, no network. Standard library only.

    python3 src/citations.py --waves 2026-08-06 2026-09-04 --out <dir>

Probe rule (same as report.judged_probes): drop rows with an error or an empty
answer, then de-duplicate on (engine, prompt_id, mode, rep), last row wins.
Headline tables use search-mode probes only.
"""
import argparse
import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

ROOT = Path(__file__).resolve().parent.parent
OWNED_SITE_HOST = "zoebnomi.com"
OWNED_GITHUB_USER = "zoeb-nomi"
OWNED_LINKEDIN_SLUG = "zoebnomi"
TRACKING_EXACT = {"ref", "ref_src", "source", "fbclid", "gclid", "msclkid", "dclid",
                  "mc_cid", "mc_eid", "igshid", "srsltid", "_hsenc", "_hsmi", "yclid"}
OWNED = ("owned_site", "owned_github", "owned_linkedin")
UNRESOLVED = "unresolved_redirect"


# ---------------------------------------------------------------- canon
def load_poisoned(path=None):
    """Poisoned domains from canon.yaml (stdlib-only mini parse of that one list).
    Prose entries (no dot, or starting 'any ') are skipped, as in judge.computed_tags."""
    path = Path(path) if path else ROOT / "canon.yaml"
    out, inside = [], False
    for line in path.read_text().splitlines():
        if re.match(r"^poisoned_sources\s*:", line):
            inside = True
            continue
        if inside:
            m = re.match(r"^\s*-\s*\"([^\"]*)\"|^\s*-\s*'([^']*)'|^\s*-\s*([^\s#]+)", line)
            if m:
                v = (m.group(1) or m.group(2) or m.group(3)).strip().lower()
                if "." in v and not v.startswith("any "):
                    out.append(v)
            elif line.strip() and not line.lstrip().startswith("#"):
                break
    return out


# ---------------------------------------------------------------- URLs
def unwrap_redirect(url):
    """Return (url, status): status 'ok' (no wrapper or unwrapped) or 'unresolved'."""
    for _ in range(3):
        p = urlsplit(url)
        host = (p.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        q = dict(parse_qsl(p.query))
        if host == "vertexaisearch.cloud.google.com" or "grounding-api-redirect" in p.path:
            return url, "unresolved"        # opaque token, needs a network hop
        if host in ("google.com", "google.co.in") and p.path == "/url":
            t = q.get("q") or q.get("url")
            if t and t.startswith("http"):
                url = unquote(t)
                continue
            return url, "unresolved"
        if host in ("l.facebook.com", "lm.facebook.com") and q.get("u"):
            url = unquote(q["u"])
            continue
        if host == "l.instagram.com" and q.get("u"):
            url = unquote(q["u"])
            continue
        break
    return url, "ok"


def is_tracking(key):
    k = key.lower()
    return k.startswith("utm_") or k in TRACKING_EXACT


def normalise_url(url):
    """Lower-case host, drop www., fragment, tracking params, trailing slash; http->https.
    Returns (normalised, status) where status is 'ok' or 'unresolved'."""
    url = (url or "").strip()
    url, status = unwrap_redirect(url)
    if status == "unresolved":
        return url, "unresolved"
    if "://" not in url:
        url = "https://" + url
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if p.port and p.port not in (80, 443):
        host = f"{host}:{p.port}"
    path = p.path.rstrip("/")
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not is_tracking(k)]
    out = f"https://{host}{path}"
    if q:
        out += "?" + urlencode(q)
    return out, "ok"


def host_of(norm):
    return (urlsplit(norm).hostname or "").lower()


def host_matches(host, dom):
    return host == dom or host.endswith("." + dom)


def classify(norm, poisoned=(), status="ok"):
    """Class of a normalised URL."""
    if status == "unresolved":
        return UNRESOLVED
    p = urlsplit(norm)
    host = (p.hostname or "").lower()
    segs = [s for s in p.path.split("/") if s]
    if host == OWNED_SITE_HOST:
        return "owned_site"
    if host in ("github.com", "raw.githubusercontent.com"):
        # raw file views of his repos are his pages too
        return "owned_github" if segs and segs[0].lower() == OWNED_GITHUB_USER else "other_github"
    if host_matches(host, "linkedin.com"):
        if len(segs) >= 2 and segs[0] == "in" and segs[1].lower() == OWNED_LINKEDIN_SLUG:
            return "owned_linkedin"
        if len(segs) >= 2 and segs[0] == "posts" and segs[1].lower().startswith(OWNED_LINKEDIN_SLUG + "_"):
            return "owned_linkedin"     # his own posts: linkedin.com/posts/<slug>_...
        return "other_linkedin"
    for d in poisoned:
        if "/" in d:
            if (host + p.path).startswith(d):
                return "poisoned"
        elif host_matches(host, d):
            return "poisoned"
    return "other"


# ---------------------------------------------------------------- probes
def load_raw(wave, root=None):
    path = Path(root or ROOT) / "results" / wave / "raw_results.jsonl"
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def dedupe_probes(rows):
    """Unique probes: no error, non-empty answer, last row per (engine, prompt_id, mode, rep)."""
    seen = {}
    for r in rows:
        if r.get("error") or not r.get("answer"):
            continue
        seen[(r.get("engine"), r.get("prompt_id"), r.get("mode"), r.get("rep"))] = r
    return list(seen.values())


def probe_citations(probe, poisoned):
    """List of (normalised_url, class) for each citation entry of a probe."""
    out = []
    for c in probe.get("citations") or []:
        u = c.get("url") if isinstance(c, dict) else c
        if not u:
            continue
        n, st = normalise_url(u)
        out.append((n, classify(n, poisoned, st)))
    return out


# ---------------------------------------------------------------- counting
def count_all(rows_by_wave, poisoned):
    """Build the four tables from {wave: raw rows}. Search-mode probes only."""
    head, owned, dom, prm = {}, {}, {}, {}
    unresolved = Counter()
    for wave, rows in rows_by_wave.items():
        for p in dedupe_probes(rows):
            if p.get("mode") != "search":
                continue
            eng, pid = p["engine"], p["prompt_id"]
            cits = probe_citations(p, poisoned)
            classes = {c for _, c in cits}
            h = head.setdefault((wave, eng), Counter())
            h["probes"] += 1
            for k, cl in (("probes_citing_owned_site", "owned_site"),
                          ("probes_citing_owned_github", "owned_github"),
                          ("probes_citing_owned_linkedin", "owned_linkedin"),
                          ("probes_citing_poisoned", "poisoned")):
                if cl in classes:
                    h[k] += 1
            if not cits:
                h["probes_with_no_citations"] += 1
            pr = prm.setdefault((wave, eng, pid), Counter())
            pr["probes"] += 1
            pr["probes_citing_owned_site"] += "owned_site" in classes
            pr["probes_citing_owned_github"] += "owned_github" in classes
            per_url = Counter(cits)
            hosts_seen = set()      # a probe citing three pages of one host counts once for that host
            for (n, cl), k in per_url.items():
                if cl == UNRESOLVED:
                    unresolved[(wave, eng)] += k
                if cl in OWNED:
                    o = owned.setdefault((wave, eng, n, cl), Counter())
                    o["probes_citing"] += 1
                    o["total_citations"] += k
                host = host_of(n) if cl != UNRESOLVED else (urlsplit(n).hostname or "").lower()
                d = dom.setdefault((wave, eng, host, cl), Counter())
                if (host, cl) not in hosts_seen:
                    hosts_seen.add((host, cl))
                    d["probes_citing"] += 1
                d["total_citations"] += k
    return head, owned, dom, prm, unresolved


def write_csv(path, header, rows):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def write_tables(out, tables):
    head, owned, dom, prm, _ = tables
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    hk = ["probes", "probes_citing_owned_site", "probes_citing_owned_github",
          "probes_citing_owned_linkedin", "probes_citing_poisoned", "probes_with_no_citations"]
    write_csv(out / "headline_counts.csv", ["wave", "engine"] + hk,
              [[w, e] + [c[k] for k in hk] for (w, e), c in sorted(head.items())])
    write_csv(out / "owned_url_pickup.csv",
              ["wave", "engine", "normalised_url", "class", "probes_citing", "total_citations"],
              [[w, e, u, cl, c["probes_citing"], c["total_citations"]]
               for (w, e, u, cl), c in sorted(owned.items(),
                                              key=lambda kv: (kv[0][0], kv[0][1], -kv[1]["probes_citing"], kv[0][2]))])
    write_csv(out / "domain_by_engine.csv",
              ["wave", "engine", "host", "class", "probes_citing", "total_citations"],
              [[w, e, h, cl, c["probes_citing"], c["total_citations"]]
               for (w, e, h, cl), c in sorted(dom.items(),
                                              key=lambda kv: (kv[0][0], kv[0][1], -kv[1]["probes_citing"], kv[0][2]))])
    pk = ["probes", "probes_citing_owned_site", "probes_citing_owned_github"]
    write_csv(out / "prompt_by_engine.csv", ["wave", "engine", "prompt_id"] + pk,
              [[w, e, p] + [c[k] for k in pk] for (w, e, p), c in sorted(prm.items())])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--waves", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--canon", default=None)
    a = ap.parse_args(argv)
    poisoned = load_poisoned(a.canon)
    rows = {w: load_raw(w) for w in a.waves}
    tables = count_all(rows, poisoned)
    write_tables(a.out, tables)
    print("poisoned sources used:", ", ".join(poisoned))
    for (w, e), c in sorted(tables[0].items()):
        print(w, e, dict(c))
    unres = tables[4]
    print("unresolved_redirect citations:",
          {f"{w}/{e}": n for (w, e), n in sorted(unres.items())} or "none")


if __name__ == "__main__":
    main()
