"""
Engines that exist only for v2 runs: Grok (xAI) and an offline mock.

Kept out of engines.py on purpose: adding a key-gated engine there would change
which engines a plain v1 run picks up by default.

Grok, confirmed against xAI's official docs (docs.grok.com, tools/search-tools and
developers/tools/citations, read 2026-12-14):
  * POST https://api.x.ai/v1/responses, body {"model", "input", "tools": [{"type": "web_search"}]}
  * inline citations: each `output_text` content block carries `annotations`, items
    {"type": "url_citation", "url", "start_index", "end_index", "title"}.
NOT confirmed (so not used): the raw REST key of the top-level citations list, the
output-item type that marks a search call, and where `user_location` sits in the
request. So search_performed means "at least one url_citation came back", and Grok
runs without asker location.
"""

from __future__ import annotations

import os
import time

from engines import Probe, TIMEOUT, _dedupe, _post  # noqa: E402

GROK_MODEL = os.environ.get("ME_MODEL_XAI", "grok-4.7")


def probe_grok(question: str, mode: str, model: str | None = None,
               location: dict | None = None) -> Probe:       # location unused: unconfirmed
    model = model or GROK_MODEL
    p = Probe(engine="grok", model=model, mode=mode, prompt_id="", question=question)
    body: dict = {"model": model, "input": question}
    if mode == "search":
        body["tools"] = [{"type": "web_search"}]
    t0 = time.time()
    try:
        r = _post("https://api.x.ai/v1/responses",
                  headers={"Authorization": f"Bearer {os.environ['XAI_API_KEY']}",
                           "Content-Type": "application/json"},
                  json=body, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        p.model_resolved = d.get("model", "")
        texts, cites = [], []
        for item in d.get("output", []) or []:
            if item.get("type") == "message":
                for block in item.get("content", []) or []:
                    if block.get("text"):
                        texts.append(block["text"])
                    for a in block.get("annotations", []) or []:
                        if a.get("type") == "url_citation":
                            cites.append({"url": a.get("url"), "title": a.get("title")})
        p.answer = "\n".join(texts).strip()
        p.citations = _dedupe(cites)
        p.search_performed = bool(p.citations)
        p.usage = d.get("usage", {})
    except Exception as e:                                    # noqa: BLE001
        p.error = f"{type(e).__name__}: {e}"
    p.latency_s = round(time.time() - t0, 2)
    return p


MOCK_ANSWER = "Mock answer. This text is fixed and comes from no provider."
MOCK_CITATIONS = [{"url": "https://example.test/one", "title": "Mock one"},
                  {"url": "https://example.test/two", "title": "Mock two"}]


def probe_mock(question: str, mode: str, model: str | None = None,
               location: dict | None = None) -> Probe:
    p = Probe(engine="mock", model="mock-1", mode=mode, prompt_id="", question=question,
              answer=MOCK_ANSWER, model_resolved="mock-1",
              citations=[dict(c) for c in MOCK_CITATIONS],
              search_performed=(mode == "search"),
              usage={"input_tokens": 1000, "output_tokens": 100}, latency_s=0.0)
    return p
