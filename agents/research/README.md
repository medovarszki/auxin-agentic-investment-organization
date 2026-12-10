# Research agent

Időzítetten (09:00) figyeli a híreket, indexeket, indikátorokat; piaci összképet, domináns narratívát, legalább 8 jelöltből 2–3 befektetési ötletet (`research_confidence`-szel) állít elő a Portfolio Managernek; ő az ötletforrás, a szűrő a PM (2026-12-10) (a korábbi Market & Sentiment funkció, 2026-10-26 óta ebben az agentben). Az ötleteket nem ő challenge-eli, hanem a PM. A PM kérésére újraértékeli a nyitott pozíciókat, és tanulságot ír a lezárt pozíciókból a központi tudásbázisba (a runtime írja be).

Leíró: [`agent.yaml`](agent.yaml). Szerepleírás: [`README.md`](../../README.md#szervezeti-modell).
