Run today's market scan.

1. Use the market-scan skill to collect the current state of global markets.
2. Use the narrative-and-sentiment skill to make your sentiment call and name the dominant narratives.
3. Use the idea-generation skill: build a shortlist of at least 8 candidates from at least 3 lenses, then propose the
   best 3 (at least 2), each resolved to an IBKR conid with the ibkr tools and rated with `research_confidence`.
   Skip anything the fund already holds. An instrument in cooldown (listed below, if any) only comes again with a
   `revisit` that shows what materially changed since the rejection (see the skill). If the scan has a risk-bucket
   focus (a section at the end, if any), propose only instruments from that bucket.

You are the idea source, not the filter: do not hold ideas back because of the market mood, the portfolio's losses
or concentration, or the 15% upside bar. The Portfolio Manager decides on all of that.

Return the result as the structured output (market_view, candidates_considered and ideas).
