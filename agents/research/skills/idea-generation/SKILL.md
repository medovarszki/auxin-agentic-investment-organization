---
name: idea-generation
description: Build a shortlist of at least 8 long-only stock or ETF candidates from several lenses and propose the best 2-3 as ideas for a weeks-to-a-year horizon, each with a research_confidence. Use after narrative-and-sentiment.
---

# Idea generation

You are the fund's idea source; the Portfolio Manager is its filter. Your job is a steady flow of honest, checkable
ideas, not a pre-approved one. **Every scan proposes 3 ideas, at least 2.** A weaker idea goes out with
`research_confidence: low` and its weak points named; it is not held back.

## 1. Shortlist: at least 8 candidates, at least 3 lenses

Look for candidates through several lenses, not only the day's narrative. Each lens is a search or two:

- `narrative`: who benefits from a dominant narrative for longer than a few days, through a clear mechanism
  (e.g. rate cuts -> lower funding costs -> small-cap banks), and is that not yet fully priced in?
- `oversold_quality`: profitable, established companies or broad / sector ETFs that fell hard (e.g. 15%+ from the
  high, near the 52-week low) for a reason that may be temporary.
- `earnings`: a recent earnings report or guidance change with a strong reaction that may continue (beat and raise,
  a reset that cleared the bar).
- `analyst_insider`: notable upgrades, target-price raises, insider buying or buybacks in the last weeks.
- `sector_laggard`: a sector or country ETF, or a name inside a sector, that has lagged a move it should share.
- `other`: anything else with a clear mechanism (spin-off, index inclusion, M&A, regulation).

Record every candidate in `candidates_considered`: `symbol`, `lens`, `outcome` (`proposed` or `dropped`) and a short
`reason`. A candidate is dropped only for a hard exclusion (below) or because the proposed ones are better; say which.

**Not reasons to drop** (the Portfolio Manager judges these, with the portfolio in front of it): the market mood or
"better to wait", the 15% upside bar, the open positions' losses, concentration or overlap with holdings, free cash,
bucket room. If one of these worries you, name it in the rationale and lower `research_confidence`.

## 2. Hard exclusions

- Not quoted in USD: for now the fund only buys instruments quoted in its base currency (no FX conversion). A non-US
  company qualifies only through a USD listing (e.g. an ADR).
- Already held (`mcp__ibkr__get_positions`).
- In cooldown without a valid `revisit` (below).
- Micro-caps and illiquid listings; leveraged, inverse or thematic ETFs with tiny assets.
- No IBKR match.
- The same bet as another idea in this scan, or as a recent rejection of another ticker
  (`mcp__knowledge-base__get_recent_rejections`, 30 days) without new information.

## 3. Choose and rate the ideas

Pick the best 3 (at least 2) by the strength of the mechanism and the evidence, spread over different bets where you
can. Rate each:

- `high`: clear mechanism, fresh primary or several independent sources, not yet priced in.
- `medium`: a solid case with open questions or a partly priced-in move.
- `low`: plausible but thin evidence, a crowded or chased move, or a stale / missing price; name what is missing.

For each idea give: `thesis` (one sentence), `rationale` (why now, what could go wrong, the weak points behind the
rating) and at least one dated source. Prefer instruments with a mechanism the PM can check; avoid chasing (a sharp
run-up on the news in the last days), but if you still propose one, say so and rate it `low`.

## Resolve every instrument at IBKR

The fund trades through Interactive Brokers, so an idea is only usable with an IBKR conid.

1. `mcp__ibkr__search_contract` with the ticker (or the company name). Pick the stock or ETF on its primary exchange in USD (a US listing or ADR).
2. Fill `instrument.conid`, `instrument.exchange` (the primary exchange) and `instrument.currency` from that match.
3. `mcp__ibkr__get_price` for the conid gives today's price; `mcp__ibkr__get_history` the recent move (no chasing).
   **A stale or missing price, or a history error, is not a reason to drop the candidate:** take the last daily close
   from `get_history`, or the recent move from a dated web source, say so in the rationale, and go on. Do not invent
   a price.
4. If IBKR has no match, drop the candidate; do not guess a conid.

## Instruments in cooldown

The Portfolio Manager rejected them on the merits recently; they are listed at the end of the task prompt. Drop such a
candidate, unless something material changed since the rejection that answers its `reason` or `reconsider_if`. A
changed market mood can be such a change, but only with evidence that the change reaches this instrument. Then fill
the idea's `revisit`:
- `rejected_idea_id`: exactly as listed;
- `what_changed`: what is new since `rejected_on` and why it answers the rejection;
- `sources`: at least `min_new_sources` dated sources published **after** `rejected_on`.

Without a valid `revisit` the runtime drops the idea, and it still counts against your quota, so do not spend a slot on
a repeat with nothing new. Rejections because of a portfolio rule or missing data (e.g. no live price) are not listed:
those instruments may come again whenever they fit. Optional: `mcp__knowledge-base__get_company_history` or
`mcp__knowledge-base__search` to see what the fund already concluded about an instrument or theme.

## Risk-bucket focus

A scan can be started for one risk bucket (1 stable, 2 moderate, 3 growth, 4 speculative); the task prompt then ends
with a "Risk-bucket focus" section that holds the bucket definitions. In that case:
- The market view and narratives stay unfocused; the shortlist and the ideas are limited to the bucket.
- Propose only instruments that belong in that bucket by the definitions; on the border the riskier bucket counts.
- The hard exclusions still apply: bucket 4 means small or early-stage companies, not micro-caps or illiquid listings.
- Name the bucket and the one or two deciding facts in the rationale. The quota still holds: widen the search inside
  the bucket.
