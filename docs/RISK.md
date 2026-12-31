# Risk pozíció – terv

Állapot: döntések Mihálytól 2026-12-01 (vétójog, kényszerített REDUCE, limitértékek, SPY benchmark). **R1 és R2 implementálva** (2026-12-01), R3 (LLM-réteg) még nincs. A naprakész leírás a `README.md` „Szervezeti modell” fejezete és az [`agents/risk/PROCEDURE.md`](../agents/risk/PROCEDURE.md); ez a dokumentum a terv, az eltéréseket a „Megvalósítás” fejezet sorolja fel.

## Megvalósítás (R1 + R2)

Kód: `libs/auxin-schemas/src/auxin_schemas/risk.py` (számítás, tiszta Python, új függőség nélkül), `libs/auxin-runtime/src/auxin_runtime/risk.py` (napi futás, pre-trade), `agents/risk/` (leíró, működési rend, Dockerfile), `risk_snapshots` tábla (knowledge, `0003` migráció), dashboard „Risk” fül (`GET /api/risk`), scheduler `risk` job (15:00), `make risk`, `make risks`.

Eltérések a tervtől (a legegyszerűbb megoldás):
- **Nincs külön `risk_alert` A2A üzenet** a PM-nek: a riasztás a döntési naplóba kerül (`risk_alert`), és a PM a 15:30-as review-nál onnan teszi a `review_request` `risk_alerts` mezőjébe.
- **Nincs `risk_reduce` üzenettípus:** a kényszerített csökkentés `review_result`, ugyanaz az üzenet és út, mint a dashboard kézi döntése (PM `size_sell` LLM nélkül → Execution).
- **Helyettesítés:** a hiányzó napokon (friss tőzsdei bevezetés) a SPY hozama, nem az iparági ETF-é.
- **Hozzájárulás:** component ES (a tail-napok átlagos P&L-je pozíciónként), ez rangsorolja a kényszerített csökkentést VaR- és ES-sértésnél is.
- **Csökkentési cél:** a *soft* limit 90%-a (a kemény limit csak kivált).
- **Eseménykockázat (earnings) R3-ba került:** az IBKR MCP-ben nincs earnings-naptár, az egress csak a Claude API felé nyitott; LLM-mel, webkereséssel oldható meg.
- **Vétó:** a teljesülés utáni állapotra (a többi függő vétellel együtt, 2026-12-31) a soft limitek (VaR, ES, béta, klaszter) és a risk-off; akkor is vétóz, ha a limit már a vétel előtt sérült. A PM a vétót a megbízás naplózása *előtt* kéri (a naplózott megbízást az `execute_pending` leadná). Nincs válasz → nincs vétel (`proposal_reject`, `risk_check_failed`).
- **Dashboard-kiegészítések (2026-12-01):** idősor, stresszteszt (hipotetikus és történelmi), likviditás, VaR-backtest, bucket-validáció, vétó- és sértésstatisztika, adatminőség (a 3. fejezet 4., 7., 8., 10. és 11. pontjából a megjelenítés). A történelmi stressz 20 év heti adatból fut; a backtest a `risk_snapshots` napi NAV-jából, 60 nap után értelmes.
- **Benchmark-azonosító:** `risk.benchmark.conid: 756733`; a Risk minden futáskor ellenőrzi, hogy a conid valóban SPY, különben hibával áll le.

## 1. Szerep és függetlenség

- **Egység / pozíció:** `risk` egység (az `org.yaml`-ban most `planned`), pozíció: `risk-manager`, `agents/risk/`.
- **Jelentési vonal: a CEO-nak (human), nem a PM-nek.** A kockázatkezelés értéke a függetlenség: a PM nem írhatja felül, és nem ő méri a saját kockázatát.
- **Jogok:** IBKR csak olvasás; tudásbázis olvasás (írni a runtime ír); A2A a PM felé. Az Executionnel közvetlen kapcsolata nincs, megbízást nem méretez és nem ad le.
- **Számítás determinisztikus** (numpy a runtime-ban), mint a PM szabálykapuja. LLM csak az R3 fázisban (értelmezés, hipotetikus stressz-forgatókönyvek).

## 2. VaR és Expected Shortfall

Módszer: **historical simulation**: eloszlás-feltevés nélküli, a legegyszerűbb, és long-only részvényportfólióra jól működik.

| Paraméter | Érték | Megjegyzés |
|---|---|---|
| Adat | IBKR `get_history(conid, "1 Y", "1 day")` pozíciónként és a SPY-ra | létező MCP tool, nincs új adatforrás |
| Ablak | 250 kereskedési nap | |
| VaR | 1 napos, 95% (limit) és 99% (tájékoztató), % NAV és USD | 10 napos: √10-skálázás, csak tájékoztató |
| ES | 1 napos, 97,5% | Basel FRTB-szint |
| Felbontás | component VaR / ES pozíciónként, iparáganként, risk bucketenként | ebből látszik, honnan jön a kockázat |
| Cash | kockázatmentes (csak USD, nincs FX) | |

**Miért ES is:** historical simulationnél gyakorlatilag ingyen van (ugyanabból a P&L-vektorból a tail átlaga), és a VaR nem mondja meg, mekkora a veszteség a küszöb túlsó oldalán; egy spekulatív bucketet is tartó long-only portfólió kockázata épp ott van.

**Korlát:** 250 megfigyelésnél a 97,5%-os ES kb. 6, a 99%-os 2–3 ponton nyugszik, ezért 99%-os ES nincs. R3-ban jöhet stressed ES egy válságablakkal (2020 március, 2022).

Parametrikus és Monte Carlo VaR egyelőre nem kell.

**Kezelendő:**
- 250 napnál rövidebb history (friss IPO): helyettesítő az iparági ETF, jelölve a riportban.
- Implementáció előtt ellenőrizni: az IBKR historikus adat osztalékra és splitre korrigált-e.
- Backtest: naponta tárolt VaR és tényleges napi P&L; 60 nap után Kupiec POF-teszt a túllépésekre.

## 3. Feladatok és fázisok

| # | Feladat | Miért fontos az Auxinban | Fázis |
|---|---|---|---|
| 1 | Utólagos limitfelügyelet (post-trade): VaR, ES, koncentráció | ma csak a vételkor van kapu; az ármozgás utáni limit-túllépést senki nem figyeli | R1 |
| 2 | Drawdown-figyelés (portfólió és pozíció, csúcstól, illetve a vételi ártól) | nincs stop-loss, nincs veszteség-trigger | R1 |
| 3 | Koncentráció és korreláció: effektív pozíciószám (1/HHI), korreláló klaszterek (ρ > 0,8) | a szektor- és bucketlimit nem fogja meg, ha két iparágban lényegében ugyanaz a fogadás van | R1 |
| 4 | Béta a SPY-hoz | piaci kitettség; a döntés-kiértékelő benchmarkja is lehet | R1 |
| 5 | Eseménykockázat: a tartott papírok közelgő gyorsjelentései | a review előre tudjon az árfolyamrés-kockázatról | R3 (nincs adatforrás az IBKR MCP-ben) |
| 6 | Kényszerített REDUCE kemény limitsértésnél | a limit utólag is érvényesül | R1 |
| 7 | Pre-trade kapu vétójoggal: incremental VaR, limitek a teljesülés utáni állapotra | megelőzés, nem csak utólagos javítás | R2 |
| 8 | Stressztesztek: történelmi (2008, 2020, 2022) és hipotetikus (tech −20%, kamat +100 bp) | az LLM itt hasznos: forgatókönyv és kommentár | R3 |
| 9 | Modellvalidáció: a PM bucket-besorolása a realizált volatilitáshoz és bétához mérve; conviction → méret kalibráció | független ellenőrzés a PM ítéletein, ebből szabálymódosítási javaslat | R3 |
| 10 | Kockázattal korrigált teljesítmény: Sharpe, Sortino, max DD, a SPY-hoz képest | a kiértékelő ma nyers hozamot számol | R3 (átfed a reportinggal) |
| 11 | Likviditás: pozíció / ADV, likvidálási napok | ennél a méretnél kicsi, a spekulatív bucketnél figyelendő | később |
| 12 | Operatív és AI-kockázat: order_reject-ek, elavult ár, FAILED taszkok | inkább operations / compliance | később |

## 4. Döntési jogok (Mihály, 2026-12-01)

- **Vétójog (R2):** a Risk megállíthatja a **BUY** megbízást, ha a teljesülés utáni állapot sértene egy risk-limitet, vagy ha risk-off állapot van. SELL-t nem vétózhat: long-only portfólióban az eladás mindig kockázatcsökkentő.
- **Kényszerített REDUCE / CLOSE (R1):** kemény limitsértésnél a Risk maga dönt a csökkentésről. Ez felülírja a Research HOLD javaslatát. Az ember (kézi döntés) felette áll.
- A Risk limitmódosítást csak javasolhat (`risk_limit_proposal`); dönteni a CEO (human) dönt.

`org.yaml` `decision_rights`, új / módosított sorok:

```yaml
- {name: Kockázati limitek felügyelete, rights: {risk: checks}}
- {name: "Vétel kockázati jóváhagyása (pre-trade)", rights: {risk: checks}}        # vétó, R2
- {name: "Pozíció tartása, csökkentése, zárása", rights: {research: decides, risk: decides, human: decides}}
- {name: Kockázati limit módosítása, rights: {risk: proposes, human: decides}}
```

## 5. Folyamatok

### R1: napi risk-futás és kényszerített csökkentés (munkanapokon 15:00, az előző záróárakon)

```
scheduler ─risk_trigger─► Risk: pozíciók, számla, 1 év history (pozíciók + SPY)
   │   → VaR/ES, drawdown, koncentráció, béta, earnings
   ├─► KB: risk_report (napi snapshot → risk_snapshots)
   ├─ soft (figyelmeztetés) ─risk_alert─► PM → a 15:30-as review_request-ben a Research megkapja → HOLD/REDUCE/CLOSE
   └─ hard (kemény sértés)  ─risk_reduce─► PM runtime: size_sell (LLM nélkül) ─SELL order─► Execution
```

- A `risk_reduce` ugyanazt az utat járja, mint a dashboard **Kézi döntése** (`review_result` → `size_sell` → Execution): a PM LLM-je nem vesz részt benne, így nem blokkolhatja. Nincs duplikált méretezési logika, és az Execution egyetlen belépési pontja továbbra is a PM marad.
- A döntési naplóba `review`-ként kerül, `Risk` szereppel, a megsértett limit és a mért érték indoklásával.
- 15:00-kor a piac zárva van, ezért az order függő marad, és a 15:30-as review elején megy ki (meglévő `execute_pending`).

**Kényszerített csökkentés méretezése (determinisztikus, mohó algoritmus):**
- Portfólió-limitnél (VaR, ES, korrelációs klaszter): a legnagyobb component VaR-ú pozíciót csökkenti 1% NAV-os lépésekben, újraszámol, és addig folytatja, amíg a mutató a limit **90%-a** alá nem kerül. A 10% puffer (hiszterézis) megakadályozza, hogy minden nap újra csökkentsen.
- Pozíció-drawdownnál: CLOSE.
- Portfólió-drawdownnál: risk-off állapot (nincs új BUY, R2-től vétóval); R1-ben riasztás és teljes review.

### R2: pre-trade kapu

```
PM szabálykapu → order ─pre_trade_check─► Risk (incremental VaR/ES, béta, klaszter, risk-off) ─ok / risk_reject─► PM → Execution
```

- Csak BUY-ra fut; determinisztikus, kb. 1 s (a history cache-elhető a napi futásból).
- A `risk_reject` indoklással kerül a naplóba, és **nem indít cooldownt** (mint a szabálykapu): a tézissel nincs baj, csak most nem fér bele.

## 6. Szabályok (`risk:` szekció a `portfolio-rules.yaml`-ban)

A soft értékeket Mihály jóváhagyta (2026-12-01). A hard értékek a kényszerített REDUCE küszöbei; ezek a terv javaslatai, implementáció előtt jóváhagyandók.

```yaml
risk:
  benchmark: SPY
  var: {method: historical, window_days: 250, confidence: 0.95, horizon_days: 1, max_pct_nav: 2.0, hard_pct_nav: 2.5}
  es:  {confidence: 0.975, max_pct_nav: 3.0, hard_pct_nav: 3.75}
  beta: {max: 1.3}                       # csak soft: riasztás és vétó, kényszerített csökkentés nincs
  drawdown:
    portfolio_alert_pct: 10.0            # soft: riasztás és teljes review
    portfolio_risk_off_pct: 15.0         # hard: nincs új BUY (R2-től vétó)
    position_alert_pct: 20.0             # soft: a vételi ártól → review-kérés
    position_hard_pct: 30.0              # hard: CLOSE
  correlation_cluster: {rho: 0.8, max_weight_pct: 20.0, hard_weight_pct: 25.0}
  earnings_alert_days: 5
  reduce_target_ratio: 0.9               # kényszerített csökkentés: a limit 90%-áig
```

## 7. Leírók és tárolás

`agents/risk/agent.yaml` (vázlat):

```yaml
name: risk
unit: risk
role: Független kockázatkezelés: napi VaR/ES és limitfelügyelet, kényszerített csökkentés kemény sértésnél, pre-trade vétó (R2).
# R1–R2 determinisztikus (PROCEDURE.md, mint az Executionnél); LLM csak R3-tól: claude-sonnet-5-5
tools:
  allow: [mcp__ibkr__get_positions, mcp__ibkr__get_account_summary, mcp__ibkr__get_history, mcp__ibkr__get_contract, mcp__knowledge-base__*]
mcp_servers: [ibkr, knowledge-base]
messages:
  consumes: [risk_trigger, pre_trade_check]
  produces: [risk_report, risk_alert, risk_reduce, pre_trade_result, risk_reject, risk_limit_proposal]
permissions: {ibkr: read, knowledge_base: read}
egress: []
schedule:
  - {name: daily-risk, cron: "0 15 * * 1-5"}  # Europe/Budapest, a 15:30-as review előtt
```

- `org.yaml`: a `risk` egység `active`, pozíció: `{id: risk-manager, agent: agents/risk, reports_to: human}`.
- R3 skillek: `stress-scenarios`, `risk-commentary`, `bucket-validation`, `limit-proposal`.
- **Postgres:** új `risk_snapshots` tábla (dátum, NAV, VaR, ES, béta, drawdown, komponensek JSON-ban, napi P&L). Ez nem portfólió-tükör, hanem idősor: enélkül nincs drawdown és backtest. A gazdája a `knowledge` service (Alembic-migráció).
- **Dashboard:** új „Risk” fül (VaR/ES idősor túllépésekkel, hozzájárulás bucketenként és iparáganként, korrelációs mátrix, közelgő earnings, kényszerített csökkentések). A „Politika” nézetbe bekerül a risk-limitek kihasználtsága.
- Szervezeti ábra: a Risk a core egységen kívül, közvetlenül az ember alatt.

## 8. Sorrend

1. **R1:** determinisztikus Risk agent: VaR/ES, drawdown, koncentráció, béta, earnings, `risk_snapshots`, `risk_alert` és `risk_reduce` a meglévő `size_sell` úton, dashboard-fül.
2. **R2:** pre-trade vétó a BUY-okra, risk-off állapot.
3. **R3:** LLM-réteg (stressz, kommentár, bucket-validáció, limitjavaslat), Kupiec-backtest, stressed ES, kockázattal korrigált hozam a kiértékelőben (SPY).

## Nyitott pontok

- A hard küszöbök értékei (6. pont).
- Az IBKR history korrigált-e osztalékra és splitre.
- Ha a Risk kényszerített csökkentése után a Research ugyanarra a papírra új ötletet hoz: elég-e a vétó (R2), vagy kell külön cooldown. Javaslat: elég a vétó.
