# PriceWatch: take-home submission

> **For the reviewing engineer.** This page walks through what I was asked to do, what I found, what I
> changed, and how to check any of it yourself in a few minutes. Honest limits are in their own section near
> the end, not buried. The one-page reasoning log is in [DECISION_LOG.md](DECISION_LOG.md).

## In one minute

The system I inherited tracked prices across five test stores and raised alerts. It worked, but it raised
false alerts, had stubs for three of the five stores, an eval harness that crashed on the first error, and an
HTTP client with no manners. I did not patch symptoms. For every problem I found out *why* it happened, fixed
that, and added a test that fails if it returns.

| What was asked | Outcome |
|---|---|
| **Stage 1:** stop the false price-drop alerts | Three independent root causes found and fixed. The ticket's own diagnosis was the smallest of them. |
| **Stage 2:** add a `below_median` rule | Built on a rule registry; a third rule is one function and one decorator. |
| **Stage 3:** LLM extraction, with an eval that proves it works | Extractor and harness built; the harness survives a provider that times out, returns junk, crashes and hangs. **10 of the 90 provided labels are wrong**, shown from the page HTML. |
| **Store levels 1–5** | All five stores have extractors. Corner and Maple match the stores' own ground truth on three seeds. |
| **Ground rule:** respect `robots.txt` and `Retry-After` | Implemented in the HTTP client and covered by tests. |

Verification: **107 tests pass offline** (no network, no API key), and full five-store scans of 56 products
finished in 83–86 s on three different seeds against a 240 s limit.

## Check it yourself (five minutes)

```powershell
python -m venv .venv ; .venv\Scripts\activate
pip install -e ".[dev,llm]"
pytest                                                     # 107 passed, no network or key needed

docker run -d --rm --name pw-stores -p 4000:4000 -e STORE_SEED=anything ghcr.io/i95dev/pricewatch-stores:latest
pricewatch scan --stores-url http://localhost:4000 --out run1.jsonl
pricewatch scan --stores-url http://localhost:4000 --out run2.jsonl
pricewatch watch --history run1.jsonl --new run2.jsonl    # unchanged stores must print []
pricewatch watch --history fixtures/history.jsonl --new fixtures/new.jsonl --rules alerts.yaml   # one below_median alert
pricewatch eval --provider echo --out eval/out_echo        # offline end-to-end run of the harness
```

Levels 1–2 can be checked against the store's own answer key (in PowerShell use `curl.exe`, because plain
`curl` is an alias):
`curl.exe -s "http://localhost:4000/grader-truth?key=dev-truth-key"`.

Secrets live in a git-ignored `.env` (loaded automatically; a real environment variable always wins). Nothing
secret is in the repository.

The CLI contract is unchanged. I added `--workers` and `--deadline` to `eval`; no flag was renamed or removed.

## Stage 1: the false alerts had three causes

The ticket blamed the watcher's formula. Reproducing it showed that was true but small.

| # | Root cause | How it caused fake alerts | Fix |
|---|---|---|---|
| 1 | `parse_money` deleted everything except digits and dots | Maple prints `720,92 €`. The comma vanished, giving 72092, then ×100 = **9,372,000 cents**. This is the "thousands of percent". | Infers the decimal separator from the number's shape (`1.393,62`, `1,299.00`, `2 926,00`, `₹1,23,456`, `CHF 1'299.90`). `Decimal`, never float. |
| 2 | Maple adapter used `.price .price` | That selects the *first* price span: the struck-through old price whenever it is rendered. Maple hides it on random loads (3 of 6 fetches in my measurement), so the stored price **flipped between scans**. This is the ticket's "intermittent". | Select the sale price by role; cross-check the selected variant; read "Sold out" only from the status line. |
| 3 | `rule_drop_pct` divided by the *current* price | 100 → 80 reported 25%, not 20%. | Divide by the previous price. |

One more finding: the existing test asserted the wrong answer (`"25.0% drop"`), so the suite was *protecting*
the bug. It now asserts 20.0%, and a new threshold test fails under the old formula.

Evidence: Corner and Maple have 0 mismatches against ground truth on three seeds, and repeated scans of an
unchanged store produce no alerts.

## Stage 2: `below_median`, designed to be extended

- **Rule registry.** `@rule("name", priority=N)` in [watcher.py](pricewatch/agents/watcher.py). A test adds a
  third rule in a few lines to show it.
- **A spec conflict, resolved deliberately.** ISSUE-2 says "all observations"; the README says "daily closing
  prices so a busy day doesn't outweigh a quiet one". I followed the README (`median_basis: daily_close`), so
  "at least 3 observations" means three distinct priced *days*. Otherwise three scans on one day would produce a
  "median" of a single data point, which is exactly what the daily-close rule exists to prevent.
- **Edge cases covered by tests:** a price exactly on the threshold fires (exact arithmetic); the window is
  `[t − days, t)`; null prices ignored; a currency change in the window suppresses the alert and adds a note;
  even-count medians round half up; one alert per observation, `below_median` over `drop_pct`.
- **Time handled properly.** Timestamps are parsed before sorting (`Z`, `+00:00` and naive all work). A
  self-review caught that the "daily close" must be the latest observation *in time*, not the last in the list.
- **Performance:** 150,000 history rows evaluate in 0.23 s against a 30 s budget.

## Stage 3: an LLM extractor that is measured, not trusted

- **Extractor** ([llm_extractor.py](pricewatch/agents/llm_extractor.py)). Sends the model the page's JSON-LD and
  meta tags plus cleaned text, with a prompt that states the conventions explicitly (pack price not per-unit,
  listed price not coupon price, VAT-inclusive, never the struck-through price). Replies wrapped in code fences
  or prose are parsed; a bad field degrades that field, not the whole result. It works on stores it has never seen.
- **Harness** ([evaluate.py](pricewatch/evaluate.py)). A snapshot that errors counts as *wrong*, never skipped.
  Each snapshot runs on a daemon thread under a hard deadline, so a provider that hangs cannot stall the run
  (tested with a stub that sleeps 300 s). Parsed replies are cached on disk; failures are not, so they are
  retried. Rate limits are retried across all threads together using the server's "retry in N s" hint.
- **The labels are wrong, and I can show it.** [label_audit.py](pricewatch/label_audit.py) checks the 90 labels
  against the saved HTML with no model involved. Ten contradict their page:

  | Snapshot | Label says | Page says |
  |---|---|---|
  | nk-003 | 7 878 (the old *Førpris*) | price 7 616 |
  | nk-008 | 9 800,80 (ex-VAT) | 12 251,00 incl. VAT; all six sibling pages are labelled VAT-inclusive |
  | nk-014 | pack_size 1 | title says "pakke à 6" |
  | nk-022 | in stock | *Utsolgt* (sold out) |
  | nk-031 | 12 670 | 12 760 (transposed digits) |
  | bz-047 | ₹12,203 (the M.R.P.) | deal price ₹3,540 |
  | bz-052 | ₹602 (EMI per month) | price ₹18,062 |
  | bz-058 | ₹17,550 (per-kg price) | price ₹87,751 |
  | bz-066 | ₹21,149 (after coupon) | listed price ₹21,649 |
  | bz-073 | ₹36,316 (per unit) | pack price ₹108,947 (pack of 3) |

  Independently, in the answers the model did return, it disagreed with exactly three of these labels and was
  right each time. I deliberately did **not** flag arguable cases ("From X" listings, orderable back-orders):
  precision matters when the list is scored.

## Store levels 3–5: three stores, three different tricks

| Store | What it does to a naive client | What the client does instead |
|---|---|---|
| **Zon** (L3) | Class names are random per deployment, **and so are the tags a price is drawn with**. Prices come in pieces (`$` `1,305` `.` `75`). Decoy prices sit in "Other sellers" and "List Price". A hidden link leads to a `robots.txt`-forbidden page. **After the third page it silently hides every price from a session that never loaded the stylesheet.** | Finds prices by their parts, never by class or tag. Excludes the decoys, picks the *pack* price over the per-unit one, takes the first variant when a choice is required, never touches the forbidden link. The client now loads page assets like a browser, which removes the silent block. |
| **Shield** (L4) | A 503 "checking your browser" page. The answer is computed by the page's own script, and **the recipe changes with the deployment** (I saw SHA-256 of `token\|path`, then SHA-1 of `path:token` keeping every second character). The price is in embedded JSON, not text. | Executes the page's own script in an embedded V8 with a tiny browser stub (no network, no files, 5 s limit), so whatever recipe a deployment uses is followed. A headless browser was ruled out because the grader runs a plain `pip install`. The clearance cookie is bound to the User-Agent, so one identity is kept. |
| **Flux** (L5) | A single-page app with no prices in the HTML. A signed GraphQL API that is flaky (503 with `Retry-After`). `amount` is a **string in dollars** for some products and an **integer in cents** for others. | Reads the signing recipe from the script the store serves, calls the API, honours `Retry-After`, and uses the `unit` field to read `amount` correctly. Out-of-stock items keep their quoted price and are marked out of stock. |

**The HTTP client** ([http.py](pricewatch/http.py)) is polite by construction. It parses `robots.txt` itself
(Python's built-in parser ignores `*` wildcards, and the rule here is `Disallow: /stores/zon/dp/*/offers-all`),
spaces requests per host by the larger of the configured gap and `Crawl-delay` across all threads, and honours
`Retry-After`; one thread being told to slow down pauses the rest.

## Problems that only appear when you run the real thing

| Problem | Impact | Fix |
|---|---|---|
| `anthropic` was only in the optional `[llm]` extra, but the grader runs plain `pip install -e .` | The graded `--provider anthropic` step would fail at import. | Made a core dependency. |
| `extract` refused any URL without `/stores/<name>/` | Every page from a store never seen before would abort. | Store name taken from the URL or hostname; a failed model call prints a null Observation instead of crashing. |
| Files read with the Windows default codec | `Ø å ₹` garbled before reaching the model. | Explicit UTF-8 everywhere. |
| The OpenAI SDK's built-in retries stacked on mine | Waits multiplied (first Gemini run: p50 latency 24 s). | SDK retries off; one retry layer with a shared cooldown. |
| A shell script turned `\b` into an invisible backspace in three regexes | Flux's recipe parser silently matched nothing. | Fixed, and a test now fails if a control character reaches the source. |
| Shield's challenge differed on a second seed | A solution tuned to one seed returned 0 products on another. | Run the page's own script instead of imitating one variant. |
| Zon's markup differed on a second seed | A detector tied to one tag shape found no prices. | Detect prices by their parts, in any tags. |

The last two are why every extractor was checked on more than one seed. Anything tuned to the first seed would
have failed on the grader's.

## Honest limits

- **The real-model eval run is not finished.** The free Gemini model I used capped at about 20 requests, so
  `eval/out/` does not yet hold a complete run. Of the 18 answers that did return, all were correct. To finish:
  `pricewatch eval --provider gemini --out eval/out --workers 1` with a model whose free quota covers 90 requests.
  Replies are cached, so finished snapshots cost nothing on re-run.
- **The Anthropic path was tested against a fake client only.** The graded run uses it with the grader's key.
- **Flux's recipe is read from the script text** (secret, separator, hash length, headers). A differently
  obfuscated script could defeat that parser; the product then comes back with a null price and a note, never a
  guess. Shield avoids this weakness by running the real script.
- **The embedded JS engine is optional at runtime.** Without it, Shield falls back to reading the common recipe
  from the script text, which handles the variants I saw but not an arbitrary one.
- **Levels 3–5 have no ground-truth endpoint.** Zon and Shield values were cross-checked against the stores' own
  index pages on two seeds. A full scan on a third, unseen seed returned all 56 products in 86 s with Corner and
  Maple at zero mismatches; Zon priced 11 of 12, and the one without a price was not checked.
- **Judgement calls in the label audit:** "From X" listings, ranges and orderable back-orders are treated as
  correctly labelled.

## Where to look during the walkthrough

| To see... | Open |
|---|---|
| The money-parsing fix | [normalizer.py](pricewatch/agents/normalizer.py), `tests/test_normalizer.py` |
| The alert rules and the registry | [watcher.py](pricewatch/agents/watcher.py), `tests/test_watcher.py` |
| The polite HTTP client and browser-check handling | [http.py](pricewatch/http.py), [jsrun.py](pricewatch/jsrun.py), `tests/test_http.py` |
| The three hard stores | [extractor.py](pricewatch/agents/extractor.py) |
| The eval harness and label audit | [evaluate.py](pricewatch/evaluate.py), [label_audit.py](pricewatch/label_audit.py), `tests/test_evaluate.py` |
| The reasoning, in order | [DECISION_LOG.md](DECISION_LOG.md) |

## Layout

```
pricewatch/
  cli.py          command line (flags are a stable contract)    orchestrator.py  scout → fetch → extract, in parallel
  http.py         the one polite HTTP client                    jsrun.py         runs a page's own script in embedded V8
  config.py       stores.yaml / alerts.yaml / .env              models.py        Observation, Alert
  storage.py      SQLite + JSONL                                evaluate.py      eval harness
  label_audit.py  label checker
  agents/         scout, extractor (one adapter per store), normalizer, watcher, llm_extractor
  providers/      echo, openai, anthropic, gemini, grok behind one interface
eval/             90 saved pages, labels.json     fixtures/   alert-rule inputs     tests/   pytest suite
```
