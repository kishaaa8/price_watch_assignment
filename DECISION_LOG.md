---
# Machine-read by the autograder. Keep the keys; fill in the values.
name: "Kisha Agarwal"
median_basis: "daily_close"        # the median your below_median rule computes: "observations" or "daily_close"
levels_attempted: [1, 2, 3, 4, 5]    # e.g. [1, 2, 3, 4, 5]
llm_provider: "gemini"        # e.g. "openai", "anthropic", "gemini"
llm_model: "gemini-3.6-flash"
ai_tools_used: ["Claude Code"]       # e.g. ["Claude Code", "Cursor", "ChatGPT"]
hours_spent: 0
---

# Decision log

Keep this to one page. Bullet points are fine. We read this before we read your code.

## Stage 1 — the false alerts

- The ticket blamed the watcher's percentage formula. That was a real but minor bug (it divided by the *current* price: 100 -> 80 reported 25%, not 20%). The existing test asserted "25.0%", so the bug was baked into the test; I changed the test to 20.0% and added a threshold test that fails under the old formula.
- Main cause 1 (`normalizer.parse_money`): it deleted every character except digits and dots, so Maple's `720,92 €` became `72092` and was then multiplied by 100 (9,372,000 cents). It now infers the decimal separator from the number's shape (`1.393,62`, `1,299.00`, `2 926,00`, `₹99,398`) and uses `Decimal` instead of float.
- Main cause 2 (Maple adapter): `.price .price` selected the *first* price span, which is the struck-through compare-at price whenever it is rendered. Maple hides that span on random loads (I measured 3 of 6 fetches of the same page), so the stored price flipped between the compare-at and sale price between scans: the "intermittent" fake drops. The adapter now selects by role (`.price--sale`) and cross-checks the selected variant `<option>`.
- Verified against `/grader-truth` on three seeds (mytest, alpha, beta): 0 price/currency/availability mismatches across Corner and Maple; three consecutive scan/scan/watch rounds gave zero alerts. `compare_at_cents` cannot always be recovered: the page sometimes omits it, so it is best-effort.

## Stage 2 — the median

- `median_basis: daily_close`. The README says the median is over daily closing prices (last observation per UTC day) so a day with many scans does not outweigh a day with one; ISSUE-2's "all observations" wording contradicts it. I followed the README because it matches the stated intent and handles the grader's "days with several observations and days with none".
- "Fewer than 3 prior observations" (ISSUE-2) is applied to the median's inputs, i.e. 3 distinct priced days in the window. Counting raw scans would let three scans on one day produce a median of one data point, which is exactly what the README's daily-close rule exists to prevent; the README is the stated source of truth, so it wins over ISSUE-2's looser wording. Neither document says whether the window start is inclusive; I treat an observation exactly `window_days` old as inside the trailing window (only the current observation is excluded). Both are one-line changes (`MIN_PRIOR_DAYS`, the `<=` in `_below_median`) if the requirement turns out different. Window is `[t - window_days, t)`: start inclusive, current observation excluded. Null prices are ignored; a currency change inside the window suppresses the alert and adds a note to the observation.
- Even counts average the two middle closes (exact `Fraction` arithmetic, so a price exactly on the threshold fires); `previous_cents` is the median rounded half up.
- Rules are a registry (`RULES` + `@rule(name, priority)`); at most one alert per observation, lowest priority number wins (below_median beats drop_pct). A third rule is one function and one decorator; `test_a_third_rule_is_one_registration` demonstrates it.
- Timestamps are parsed (naive = UTC, `Z` accepted) before sorting/windowing; comparing raw strings misorders mixed formats. The fixture has one out-of-order row.

## Levels 3–5 — how you got in

- **Zon (L3).** It hides prices from a session after its third page unless the session has loaded the page's stylesheet, with no error, just "See price in cart". I found this by experiment (the same product shows a price in a fresh session and is hidden at request #4 of a session; fetching the CSS makes it go away), so the HTTP client now loads same-origin stylesheets and scripts once per client, like a browser. Class names and even the tags that draw a price change per seed, so prices are found by their parts (symbol, whole number, optional `.`, two-digit fraction), the pack price is preferred over the per-unit price, the "Other sellers" block and the struck-through list price are ignored, and a "Select a colour" page uses the first variant (its price equals the one on the index card). The hidden `offers-all` link is `robots.txt`-forbidden, so it is never fetched.
- **Shield (L4).** A 503 interstitial whose inline script computes the answer; the clearance cookie lasts 600 s and is tied to the User-Agent. The recipe differed between seeds (SHA-256 of `token|path`, first 16 hex chars; then SHA-1 of `path:token`, every second hex char), so imitating one variant was not enough. I run the page's own script in an embedded V8 (`py-mini-racer`) behind a tiny browser stub and capture the `fetch` it makes, then send it politely through the client after waiting out the script's delay and `Retry-After`. I chose this over a headless browser because the grader runs plain `pip install -e .`. The price is in `window.__STATE__`, not in the text.
- **Flux (L5).** The HTML has no price. The page script signs a request (hash of a secret + `/` + SKU) and calls a GraphQL API that is deliberately flaky. I read the recipe from the served script rather than hard-coding it, retry with `Retry-After`, and use the `unit` field: `"major"` amounts are dollars-as-strings, anything else is cents. Out-of-stock items keep their price and are marked out of stock.
- **What I chose not to do:** run a real browser, hard-code any seed's constants, or fetch the forbidden page. The weak spot: Flux's recipe is parsed from the script text, not executed, so a differently obfuscated script would give a null price with a note rather than a guess.

## Stage 3 — what the model got wrong

**Label audit (10 of 90 labels contradict their page).** I read all 90 pages against their labels by eye first, then wrote `pricewatch/label_audit.py` so the list is reproducible from the HTML alone (it does not use any model's answer, so it is the same whichever provider ran). Flagged: `nk-003` (labelled with the struck-through *Førpris* 7 878, page price 7 616), `nk-008` (labelled with the ex-VAT headline 9 800,80 while the page also shows 12 251,00 inkl. mva and the six sibling pages with that layout are all labelled VAT-inclusive; this is the one I missed by eye and the audit caught), `nk-014` (title says "pakke à 6", label pack_size 1), `nk-022` (page says *Utsolgt*, label in_stock), `nk-031` (label 12 670, page 12 760: transposed digits), `bz-047` (labelled with the M.R.P. 12 203, deal price is 3 540), `bz-052` (labelled with the EMI instalment 602/month, price is 18 062), `bz-058` (labelled with the per-kg price 17 550, price is 87 751), `bz-066` (labelled with the after-coupon price 21 149, the other four coupon pages are labelled with the listed price), `bz-073` (labelled with the per-unit price 36 316 but pack_size 3, the pack price is 108 947).
- Deliberately **not** flagged because they are arguable and the labels are at least consistent with each other: `nk-011` and `bz-055` ("From X" / "X – Y" listings labelled with the starting price), `nk-027` and `bz-070` (orderable back-orders labelled in_stock), `nk-019` (only an ex-VAT business price is shown), `nk-005` ("3 for 2" promo, not a pack). Listing arguable cases risks precision; I would rather miss one than pad the list.
- The extractor prompt follows the same conventions (listed price not coupon price, starting price for "From"/ranges, VAT-inclusive when both are shown, back-orders in stock), so what the model is scored against and what the audit calls correct agree.

**Harness decisions.** Errors count as wrong answers and are tallied by kind; every snapshot runs on a daemon thread under a hard deadline so a provider that ignores its timeout cannot stall the run (verified with a stub that sleeps 300 s on some URLs); only replies that parse are cached, so a transient failure is retried next run instead of being frozen; only rate-limit style errors are retried (timeouts and auth errors are not: a retry would just burn the time budget). Files are read as UTF-8 explicitly (on Windows the default codec garbled `Ø å ₹`).

**Dependency catch.** `anthropic` was only in the optional `[llm]` extra, but the grader runs plain `pip install -e .` and then `extract --provider anthropic`, so Part C would have failed at import. It is now a core dependency.

**What the model got wrong.** The real-key run is incomplete: the free Gemini tier capped at roughly 20 requests, so only 18 snapshots (all Nordkart) were answered before every call returned HTTP 429. Those 18 were all correct against the page; the model disagreed with the label on three (`nk-003`, `nk-008`, `nk-014`) and was right each time, which independently supports the label audit. The one real model miss was `nk-011` (a "From X, choose a model" page with no stock text): it answered `unknown` where the label says in stock, so the prompt now says a visible price with nothing contradicting it is in stock. I have no per-store failure patterns for Bazaario because none of it was answered. `eval/out/` is therefore not committed.

## Where AI helped and where it didn't

Claude Code did most of the typing; I treated its output as a draft to be run, not believed.

- **Helped:** reading the whole codebase quickly; spotting that the ticket's diagnosis was only part of the story (it ran the Maple adapter, saw `9372000`, and traced it to the comma); writing the rule registry, the harness and the tests; reading Flux's and Shield's scripts and turning them into working code.
- **Went wrong, and I caught it by running things:**
  - Its shell scripts turned `\b` into an **invisible backspace** inside three regexes, so Flux's recipe parser silently matched nothing. I only found it by comparing a regex that worked in isolation with the same code in the module and inspecting the compiled constants. It also broke a "from <seller>" check in the Zon adapter that I had thought was working. There is now a test that fails if a control character reaches the source.
  - Both the Zon and Shield solutions were **tuned to the first seed** and returned zero products on the second (different tag shapes; a different hash and input order). The fix was to test a fresh seed and make both generic. A single-seed pass would have scored badly.
  - Its first retry design stacked on the OpenAI SDK's own retries, multiplying waits (p50 latency 24 s on the first Gemini run) until I turned the SDK's off.
  - It called Stage 3 "done" before a complete real run existed; I had the README corrected to say the run is incomplete.
- **Didn't help:** nothing could tell me which labels were wrong except reading the pages. I read all 90 first, then built the audit; the audit found one (`nk-008`) that I missed.

## If I had another day

- Finish the real-model eval on a model whose free quota covers 90 requests, and write the per-store failure patterns.
- Add unit tests for the Zon, Shield and Flux adapters and for `jsrun.py` using captured pages from several seeds; today they are covered by scans against the live stores, not by tests.
- Run Flux's script in the embedded engine as well (as Shield's is) so its recipe is followed rather than parsed.
- Test the Anthropic path with a real key; it is only exercised against a fake client.

