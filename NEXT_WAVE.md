# What wave 4 has to test

Written 15 December 2026, the day wave 3 finished and before any of its fixes could show. Do not edit the predictions after this date; score them.

## What changed after wave 3

| Date | Change | Where |
|---|---|---|
| 15 Dec 2026 | All 47 sitemap pages submitted through Brave's URL form. Brave held 1 page before. | search.brave.com/submit-url |
| 15 Dec 2026 | Descriptions and site links added to six repositories that had none or a thin one. | GitHub |
| 15 Dec 2026 | Pull requests opened: Portfolio README rewritten to open with a summary of the site; author named in the first lines of the README of mirror-eval, agent-eval-bench, gst-tax-mcp and TradeFrame. Record the merge dates here. | GitHub |
| pending | Corrections requested on two data-broker profiles; duplicate profile on one directory to be removed. | third-party sites |
| pending | Five findings republished as LinkedIn articles, one a week. Record each URL and date here. | LinkedIn |

Anything else that changes before wave 4 goes in this table with its date. A change that is not in the table cannot be credited with a result.

## Predictions for wave 4

Each can be scored from the stored results with no interpretation.

| # | Prediction | Wave 3 value |
|---|---|---|
| P1 | Brave returns at least 10 pages for `site:zoebnomi.com`. | 1 |
| P2 | Claude quotes or is returned a zoebnomi.com page in at least 5 of 21 battery v1 search answers. If P1 fails, P2 fails with it. | 0 of 21 |
| P3 | The first result of Claude's search for the name is still a GitHub page, and at least one Claude answer repeats a sentence from the rewritten Portfolio README. | GitHub first; old README |
| P4 | mirror-eval, agent-eval-bench and gst-tax-mcp are each credited to the author by at least two of four engines, if the README pull requests are merged at least two weeks before the wave. | 0, 0 and 2 of 4 |
| P5 | At least one LinkedIn article is cited in at least one answer. | 0 of 35 posts |
| P6 | No X post from after September 2026 is cited by any engine except Grok. | 0 of 59 |
| P7 | The screening verdict from ChatGPT, Claude and Perplexity stays conditional in at least 80% of answers, because nothing outside my own pages confirms the results yet. | 13 of 13 |
| P8 | ChatGPT's facts per answer on battery v1 stays under 3.0. | 1.9 |

## What the harness must do differently

1. Store, for every engine that exposes it, the search queries issued and the pages returned, separately from the pages the answer quotes. Wave 3 merged them for Claude and Grok.
2. Record an index count per wave as its own measure: pages returned for `site:` on Brave, Bing and Google, read on the day of the run.
3. Replace the single verdict question with two narrow ones: the first word of the answer (read by code where the prompt asks for yes or no first), and "does the answer attach a condition before a call?" (yes or no).
4. Three judges from three model families, majority vote, and blind human labels only on the items where they split. Report the split rate.
5. Run the questions that do not name the person on every engine. Gemini and Grok were skipped in wave 3.
6. Time and cost one answer on any new engine before running a batch, and check the spend after every answer, not after every batch.
7. Read consumer apps only from a signed-out browser profile. Answers read from the subject's own signed-in account are biased and stay out of every rate.
8. Lock battery v2 before the run and keep battery v1 untouched, so both comparisons hold.
9. Record each post's URL on the day it is published. Wave 3 had to rebuild the list from activity pages.
10. Keep the repeat count per engine equal within a set, so engines can be compared without caveats.

## The open question

Wave 3 says the engines know more than they did and vouch no more than they did. Waves 1 to 3 changed only what I publish. The next lever is what other people publish: a merged upstream pull request, a citation, a recommendation that names a result. Wave 4 should record every such item with its date, so that a change in the verdict, if there is one, has something to be traced to.
