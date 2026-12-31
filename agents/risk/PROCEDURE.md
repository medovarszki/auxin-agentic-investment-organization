# Risk – működési rend (determinisztikus, nem AI)

A Risk nem LLM: nincs skillje és promptja, a lenti lépéseket kód hajtja végre (`libs/auxin-runtime/src/auxin_runtime/risk.py`, a számítások: `libs/auxin-schemas/src/auxin_schemas/risk.py`). A limitek a `portfolio-rules.yaml` `risk` szekciójában vannak. Független a befektetési döntéstől: a CEO-nak (human) jelent, a PM nem írhatja felül. A brokert csak olvassa, megbízást nem ad le.

## Bemenet
- `risk_trigger`: a napi futás (munkanapokon 15:00, a 15:30-as review előtt; kézzel `make risk`).
- `pre_trade_check`: a PM minden vételi megbízása, a méretezés után, még a döntési naplóba írás előtt.

## Mérés (historical simulation)
1. Pozíciók és számla az IBKR-ből; minden pozícióra és a benchmarkra (SPY) 2 év napi záróár. Forgatókönyv = az utolsó 250 kereskedési nap egy-egy napi hozama; ha egy papírnak az adott napra nincs ára (friss tőzsdei bevezetés), a SPY hozama helyettesíti, és ez a pozíciónál látszik (`proxied_days`).
2. A forgatókönyvenkénti P&L = Σ pozíció piaci értéke × aznapi hozam; a cash kockázatmentes.
3. **VaR** 1 nap, 95%: a 13. legrosszabb veszteség (250-ből); tájékoztatásul 99% és √10-skálázott 10 napos. **ES** 1 nap, 97,5%: a 7 legrosszabb veszteség átlaga.
4. **Hozzájárulás**: pozíciónként az átlagos P&L a 7 legrosszabb napon (component ES; összegük az ES).
5. **Béta** a SPY-hoz (portfólió és pozíció), **effektív pozíciószám** (1 / Σ súly²), **korrelációs klaszterek** (a napi hozamok korrelációja > 0,8, láncszerűen összekötve) és súlyuk.
6. **Drawdown**: a portfólióé a Risk által valaha rögzített legmagasabb NAV-tól; a pozícióé az átlagos bekerülési ártól.

## Napi futás
1. Mérés, a megsértett limitek (soft / hard), az eredmény a `risk_snapshots` táblába.
2. Minden megsértett limit `risk_alert` a döntési naplóba. A pozíciót érintő riasztást a PM a 15:30-as review-kérésben átadja a Researchnek.
3. **Kemény sértésnél kényszerített csökkentés**, a Risk saját döntése (a Research HOLD javaslatát felülírja):
   - pozíció-drawdown ≥ 30%: **CLOSE**;
   - VaR, ES vagy korrelációs klaszter a kemény limit fölött: a legnagyobb hozzájárulású pozíció (klaszternél a legnagyobb tag) 1% NAV-os lépésekben csökken, újramérve, amíg a mutató a soft limit 90%-a alá nem kerül (a puffer miatt nem csökkent minden nap újra); nullára csökkentett pozíció CLOSE.
   - A döntés `review`-ként (Risk szereppel, indoklással) kerül a naplóba, majd `review_result`-ként a PM-hez, aki LLM nélkül, a szokásos módon méretezi az eladást (`size_sell`) és az Executionnek adja. 15:00-kor a piac zárva van: a megbízás a 15:30-as review elején megy ki.
   - Ha a papírra már van függő SELL, nem ad újabbat.
4. **Portfólió-drawdown ≥ 15%: risk-off** – nincs új vétel, amíg vissza nem jön (a vétó kényszeríti ki).

## Kiegészítő mérések (csak megjelenítés, nem limit)
A napi futás a limitek mellett ezeket is kiszámolja a dashboardnak (Risk és Portfólió fül); ha valamelyik elbukik, a limitellenőrzés akkor is lefut.
- **Stresszteszt:** hipotetikus S&P 500 −5 / −10 / −20% a pozíciók bétáján át, és múltbeli válságok (2008, 2018 Q4, 2020, 2022, 2025 április; `risk.stress.scenarios`) a mai portfólióra, 20 év heti adatból: minden papír a saját akkori hozamával, ha akkor még nem kereskedtek vele, béta × S&P-hozammal.
- **Likviditás:** 20 napos átlagos forgalom (a mai, félkész nap nélkül), a pozíció ennek hány százaléka, és hány nap alatt adható el a forgalom 20%-ával.
- **Volatilitás:** a napi hozamok évesített szórása pozíciónként.
- **Kovarianciamátrix:** a pozíciók napi hozamainak évesített kovarianciája és a SPY szórása, ugyanarra a 250 napra; ebből számolja a dashboard Portfólió füle az élő súlyokkal a portfólió szórását, a kockázati részesedéseket és a korrelációkat.
- **A PM bucket-besorolásának ellenőrzése:** minden papír, amit a PM az elmúlt 400 napban vett és besorolt (a lezártak is): bucketenként az átlagos volatilitás és béta; jelzi, ha egy magasabb bucket kevésbé kockázatos egy alacsonyabbnál.
- **VaR-backtest** (a dashboard számolja a mérésekből): a napi NAV-változás az előző napi VaR-hoz; 95%-on Kupiec-teszt, 99%-on Basel-zóna.

## Pre-trade vétó (minden BUY)
A Risk a teljesülés utáni állapotot méri (az új pozíció a megbízás értékén, cashből fizetve), a többi, még függő vételt is teljesültnek véve. Ha a VaR, az ES, a béta vagy egy korrelációs klaszter a soft limit fölé kerülne, vagy risk-off van, `risk_reject` kerül a döntési naplóba indoklással, és a megbízás nem jön létre. A vétó nem indít cooldownt (a tézissel nincs baj, csak most nem fér bele). Eladást nem vétóz: long-only portfólióban az eladás mindig kockázatcsökkentő. Ha a Risk nem válaszol, a PM nem vesz (fail closed).

## Amit nem csinál
- Nem ad le megbízást, nem méretez eladást (azt a PM kódja végzi), és nem dönt vételről.
- Limitet nem módosít: csak javasolhat, dönteni a CEO (human) dönt.
