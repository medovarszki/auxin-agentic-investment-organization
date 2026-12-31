Az Auxin egy **virtuális portfoliokezelő szetvezet, amelyben minden munkatársat egy agent reprezentál**. A projekt célja, nem egy automatizált kereskedési rendszer, hanem egy virtuális szervezet létrehozása volt: pozíciók munkaköri leírással (skillek), írott szabályok, ellenőrzési pontok és közös emlékezet, ahogy egy valódi cégnél.

A kérdés, amire gyakorlati választ keres: **hogyan modellezhetők a szervezeti funkciók AI-ágensekkel?** Egy szervezet értékét a szakértők együttműködése adja; ha a folyamatai végponttól végpontig le vannak írva, ágensekkel gyorsan újraépíthető. A befektetési terület jó próbapálya: szigorúan szabályozott, a döntések mérhetők, és világos, ki mit hagyhat jóvá.

A hagyományos szervezetek belső súrlódásai (hatásköri viták, elveszett tudás, hosszú jóváhagyási láncok) technikai kérdéssé egyszerűsödnek: az átadás egy üzenet, a hatáskör le van írva, a szabály kódban fut, a tudás a naplóban marad. Az ágensek is hibáznak, de a hibáik láthatók és javíthatók.

**[Vezetői összefoglaló](https://claude.ai/artifact/Y4VsYs6N4nfZ2NCP38nKbY)**

> **Fontos:** Ez egy MVP (minimális funkcionalitással, de valóban működő verzió). Csak kísérleti célokat szolgál, anyagi profitszerzés semmilyen formában nem célja.

## Portfolio

Egy portfóliót jelenleg **egyetlen értékpapírszámla reprezentál**: amit a szervezet kezel, az pontosan annak az egy számlának a tartalma (pozíciók, szabad cash, NAV). A portfóliónak nincs külön, a rendszerben vezetett másolata. A számla az igazságforrás, a pozíciókat és a számlaadatokat a rendszer mindig élőben kérdezi le a brokertől.

A rendszer jelenleg az **Interactive Brokers (IBKR)** értékpapírszámláival köthető össze, az `ibkrfacade` szolgáltatáson keresztül. Az ibkrfacade egy külön projekt, amely REST felületet ad az IB Gateway fölé, és ott van a paper/live védelem és az idempotens megbízás-leadás is. Az AI-ágensek csak olvasni tudják a számlát (instrumentumkeresés, árfolyam, pozíciók, számlaadatok). Megbízást kizárólag az Execution adhat le. Alapértelmezés szerint a rendszer IBKR paper (demo, `DU…`) számlán fut.

**Saját számla bekötése.** Számlaazonosítót sehol nem kell megadni: azt a számlát kezeli a rendszer, amelyikre az IB Gateway bejelentkezik. A beállítás az ibkrfacade checkoutjának `.env` fájljában van (minta: az ibkrfacade `.env.example`-je), az Auxin `.env`-jébe nem kerül broker-adat:

- `TWS_USERID`, `TWS_PASSWORD`: a saját IBKR **paper** felhasználód belépési adatai (a paper usernek saját felhasználóneve van, ezt az IBKR Client Portalon találod).
- `TRADING_MODE=paper`: maradjon így. Élő számlán az ibkrfacade (`IBKR_ALLOW_LIVE=false`) és az Execution (`DU…` ellenőrzés) is visszautasítja a megbízást.
- `IBKR_SECURITY_ENABLED=false`: az Auxin egyelőre token nélkül hívja az ibkrfacade-et, ezért ezt ki kell kapcsolni (a facade csak a belső `ibkr-backend` hálózaton érhető el).
- `REDIS_PASSWORD`: tetszőleges, hosszú véletlen érték.
- `IBKR_MARKET_DATA_TYPE`: `1` élő árfolyam, `3` késleltetett, ha a paper számlán nincs piaci adat előfizetés.

Ha az ibkrfacade checkout nem a repó mellett (`../ibkrfacade`) van, az útvonalat az `IBKRFACADE_DIR` adja meg: `make IBKRFACADE_DIR=<útvonal> up`. A bekötést a `make ibkr-check` ellenőrzi: megmutatja a számla összesítőjét és egy árfolyamot, megbízást nem ad le.

## Szervezeti áttekintés

```mermaid
flowchart LR
    R["🔎 Research<br/>ötletet keres"] -- "befektetési ötlet" --> PM["⚖️ Portfolio Manager<br/>megtámadja és dönt"]
    PM -- "vételi / eladási megbízás" --> E["🧾 Execution<br/>végrehajtja"]
    E -- "megbízás" --> B(["Broker (IBKR)<br/>demo számla"])
    E -. "teljesülés" .-> N[("Közös napló<br/>és tudásbázis")]
    RK["🛡️ Risk<br/>méri és megvétózza"] -. "vételi vétó, kényszerített csökkentés" .-> PM
    R & PM & RK -. "minden döntés" .-> N
    N -. "tanulságok" .-> R
    H(["🧑 CEO (human)"]) -. "visszajelzés egy lépésre:<br/>a következő azonos feladattól kötelező" .-> R & PM
```

| Agent | Kicsoda | Mit csinál |
|---|---|---|
| **Research** | AI-ágens (Claude Sonnet 5.6) | Minden futtatáskor (`scan`) átnézi a piacot: híreket, jegybanki döntéseket, makroadatokat, gyorsjelentéseket, a piaci hangulatot és a domináns narratívákat. Minden scanben legalább 8 jelöltet néz meg több szempontból (narratíva, túladott minőségi papír, gyorsjelentés, elemzői és bennfentes lépések, lemaradó szektor), és ezekből 2–3 befektetési ötletet küld a PM-nek, datált, ellenőrzött forrásokkal és saját megbízhatósági jelzéssel (alacsony / közepes / magas). Ő az ötletforrás, a szűrő a PM: a piaci hangulat, a 15%-os küszöb vagy a portfólió állapota miatt nem tart vissza ötletet. Délután, a napi felülvizsgálatkor egyenként újraértékeli az összes nyitott pozíciót (tartás, csökkentés vagy zárás); csökkentés vagy zárás esetén eladási megbízás születik. A kiértékeléskor a lezárt pozíciók tényleges hozamából (ezt a rendszer számolja ki) tanulságot ír, amelyet a következő döntéseinél figyelembe vesz. |
| **Portfolio Manager** | AI-ágens (Claude Opus 5.6) + kódba írt szabálykapu | Minden ötletet a portfólió ismeretében megtámad: belefér-e (van-e szabad pénz, nem duplázza-e meg ugyanazt a fogadást, van-e hely az adott kockázati kategóriában), és csak utána kutat. Dönt: **vétel** saját javaslattal (célár, időtáv, kockázatok, források, meggyőződés 1–5) vagy **elutasítás** indoklással. Amit elfogad, abból a kód megbízást méretez. |
| **Execution** | Determinisztikus program, nem AI | Ellenőrzi a megbízást (demo számla-e, egyezik-e a PM döntésével, van-e friss ár), és leadja a brokernél, csak kereskedési időben: zárt piacnál vagy brokerkiesésnél a megbízás függőben marad, és a napi felülvizsgálat elején megy ki. Eladásnál a folyamatban lévő eladásokat is levonja a tartott mennyiségből. |
| **Risk** | Determinisztikus program, nem AI; független, a CEO-nak (human) jelent | Naponta (alapértelmezés: 15:00) méri a portfólió kockázatát: VaR és Expected Shortfall (historical simulation, 250 nap), béta a SPY-hoz, korreláló pozíciók, drawdown. Minden limitsértésről riasztást ír, a pozíciót érintőt a délutáni review is megkapja. Kemény sértésnél maga dönt csökkentésről vagy zárásról. Minden vétel előtt megnézi, hogyan változna a kockázat, és ha limitet sértene, megvétózza. |

Szándékosan **két különböző AI-modell** dolgozik a két ágensben: így az ötletet más „gondolkodásmód” vizsgálja felül, mint amelyik kitalálta. A kockázatkezelés pedig nem a befektetési döntéshozónak jelent: a Risk független, a PM nem írhatja felül.

### Hogyan tanul a szervezet

Egy döntés hibája gyakran csak később, egy másik ágens munkájában vagy a pozíció eredményében látszik meg. Ezért két tanulási kör működik:

| | Gépi tanulság | Emberi visszajelzés |
|---|---|---|
| **Ki írja** | a Research | a CEO (human), a dashboardon |
| **Miből** | egy lezárt pozíció tényleges hozamából | a folyamat bármelyik Research- vagy PM-lépéséből, akár a pozíció lezárása előtt |
| **Kinek szól** | a Researchnek és a PM-nek | annak az ágensnek, amelyik a lépést végezte |
| **Hogyan jut vissza** | az ágens maga keresi ki az adott papír előzményei közül | a rendszer minden érintett feladat elején átadja, az ágensnek követnie kell |
| **Kikapcsolható** | nem | igen |

Például: egy pozíció veszteséggel zárul, mert kiesett a cég legnagyobb ügyfele. Az ember visszakeresi az ötlet ábráján a PM javaslatát, és odaírja: „30% feletti egyetlen ügyfélnél a meggyőződés legfeljebb 2 legyen”. A PM ezt a következő ötlet bírálatától minden alkalommal megkapja. Az ábrán a tanulság a javaslat alatt jelenik meg, a későbbi döntéseknél pedig egy szám jelzi, hány visszajelzést kapott meg hozzájuk.

### Szabályok ("befektetési politika")

- Univerzum: globális részvények és ETF-ek, csak vétel és eladás (long only), horizont: hetektől kb. egy évig. MVP-korlát: csak a számla bázisdevizájában (USD) jegyzett instrumentum (US listing, ADR, US-ETF); nem-US cégnél ADR, nincs FX-átváltás.
- Belépés: új pozíció csak akkor, ha legalább **15% hozampotenciál** van a célárig.
- Méret a meggyőződés (conviction) szerint: 1–5 → 2 / 4 / 6 / 8 / 10% NAV (`position.conviction_weight_pct` a szabályfájlban); új pozíció ≤ 10% NAV; meglévő pozíció nem növelhető (MVP-korlát).
- Szektor (iparág) ≤ 25% NAV (IBKR `industry`, csak részvények; az ETF-ekre szektorlimit nincs).
- Kockázati bucket ≤ 25% NAV bucketenként (részvény és ETF): 1 stabil, 2 mérsékelt, 3 növekedési, 4 spekulatív; a besorolás a PM ítélete, a vételi orderrel a naplóba kerül; a szabály előtt vett pozíció nem számít bele. A kézi scan egy bucketre fókuszálhat (`scan_trigger` payload `risk_bucket`, `make scan bucket=N`, dashboard-választó): a Research ilyenkor csak az abba illő jelöltet javasol, ugyanazzal a definícióval, mint a PM (`risk-bucket` skill `## Buckets` része, a Research image-be másolva); a piaci összkép nem szűkül, és a végleges besorolást továbbra is a PM adja.
- Megbízás: csak szabad cash, nincs tőkeáttétel; csak egész darab (törtrészvény tiltva); market order, DAY; csak paper (`DU…`) számla. Megbízás előtt nincs emberi jóváhagyás (tech demo, paper számla); élő számlánál újra kötelező.
- Függő vétel (2026-12-31): a még nem teljesült BUY a megbízás értékén foglalja a cash-t és a limiteket, a PM méretezésében és a Risk vétójában is; ugyanarra a papírra nem jöhet második vétel, amíg az első függ.
- Review: minden nyitott pozíció minden nap; CLOSE = a teljes pozíció, REDUCE = lefelé kerekítve (jelenlegi súly − cél-súly) × NAV / ár, legalább 1 db. Stop-loss nincs: a Research nem ad el pusztán árfolyamesés miatt; a kemény veszteségkorlát a Risk-é (lent).
- Kockázati limitek (`risk`, 2026-12-01; [`docs/RISK.md`](docs/RISK.md)), % NAV, historical simulation, 250 nap, a cash kockázatmentes:

  | Mutató | Soft: riasztás és vételi vétó | Kemény: a Risk maga cselekszik |
  |---|---|---|
  | VaR 95%, 1 nap | 2,0% | 2,5%: csökkentés a 2,0% 90%-áig |
  | ES 97,5%, 1 nap | 3,0% | 3,75%: csökkentés a 3,0% 90%-áig |
  | Béta (SPY) | 1,3 | – |
  | Korreláló pozíciók (ρ > 0,8) együttes súlya | 20% | 25%: a legnagyobb tag csökken a 20% 90%-áig |
  | Portfólió-drawdown a csúcstól | 10% | 15%: risk-off, nincs új vétel |
  | Pozíció-drawdown a bekerülési ártól | 20% (a review-ba kerül) | 30%: CLOSE |

  A kényszerített csökkentés a legnagyobb kockázati hozzájárulású pozícióból vesz el 1% NAV-onként, újramérve. A Risk vétója nem indít cooldownt; eladást nem vétóz. Ha a Risk nem válaszol, nincs vétel (fail closed).
- Újrajavaslás (`rejections.revisit`): nincs visszadobási kör, a PM elutasítása végleges, a papír csak új ötletként jöhet újra. Az érdemi elutasítás (`reject_basis: thesis`) 30 napos cooldownt indít az instrumentumra; 60 napon belüli második elutasítás után 60 nap. Cooldownban a Research csak `revisit` blokkal javasolhatja újra (a legutóbbi elutasított ötlet id-ja, mi változott, legalább 1, ismételtnél 2 forrás az elutasítás napja utánról); ennek hiányában a runtime a PM előtt kiszűri (a scan artifactjában `skipped`). Így egy hirtelen fordulat után másnap is visszajöhet, de változatlan piacon nem ismétlődik naponta ugyanaz az ötlet. A PM megkapja az előző elutasítást (`prior_rejection`: ok, `reconsider_if`). Nem indít cooldownt: a determinisztikus előszűrés és a csak adathiány miatti elutasítás (`reject_basis: data`, pl. nincs élő ár). A kézi ötletre a szűrő nem vonatkozik, de a PM azt is az előző elutasításhoz méri.
- Feedback: lezárt egy pozíció, ha az eladások kiadják a vett mennyiséget; hozam = (bevétel − költség − jutalék) / költség, benchmark nélkül.
- Napló és változtatás: minden döntés indoklással együtt a közös naplóba kerül; szabályt, eljárást, skillt vagy ágens-utasítást (promptot) egyelőre csak ember módosíthat, a CEO (human) jóváhagyásával.
- Visszajelzés (2026-12-30): a CEO (human) a Research és a PM bármelyik lépéséhez tanulságot, javítást írhat. Mentéskor azonnal él: az ágens a következő azonos típusú feladatától (ötletgenerálás, ötletbírálat, pozíció-review, tanulságírás) minden alkalommal megkapja a promptjában, és követnie kell. Hatóköre minden ilyen feladat, vagy csak az adott papír. Kikapcsolható, de a szövege nem módosítható, így visszakereshető, melyik feladat mit kapott meg. A kódban futó szabályokat nem írja felül. Az Executionnek és a Risknek nem írható (nem AI: ott a változtatás kódmódosítás). Mindenki csak a saját visszajelzéseit látja, hogy a PM ítélete független maradjon a Researchétől.

Ezeket a szabályokat nem az AI-ra bízzuk, hanem **kód kényszeríti ki**: ha egy döntés sértené valamelyiket, nem lesz belőle megbízás.

### Felületek

A böngészőben futó irányítópulton bárki követheti a szervezet működését:

- **Státuszsáv (minden fülön):** a fejléc alatt feltűnő sáv mutatja, melyik agent dolgozik éppen, min és mióta.
- **Szervezet:** szervezeti ábra (felül a CEO (human), alatta egy szinten, egymás mellett a négy pozíció: Research, Portfolio Manager, Execution, Risk); egy pozíciót kiválasztva „Mi alapján dolgozik” panel (szerep-prompt, a skillek leírása és teljes szövege a használat sorrendjében, feladat-promptok; az Executionnél és a Risknél a kódban futó működési rend, `PROCEDURE.md`; a CEO-nál a jóváhagyási és döntési jogai, a neki jelentő pozíciók és a dashboardos beavatkozások); pozíciónként munkaköri leírás (szerep, eszközök, üzenetek, jogosultságok), a döntési jogok mátrixa és a hozzáférések.
- **Politika:** a befektetési szabályok olvasható formában, az élő portfólió limit-kihasználtságával (pozíció, iparág, kockázati kategória, cash), és azzal, melyik ellenőrzési pont kényszeríti ki őket.
- **Risk:** a legutóbbi kockázatmérés (VaR, ES, béta, drawdown, effektív pozíciószám) a soft és kemény limitekhez mérve; idősor-grafikonok (VaR / ES, drawdown, NAV a limitvonalakkal); stressztesztek (S&P −5 / −10 / −20% a bétán át, és öt múltbeli válság a mai portfólióra: 2008, 2018 Q4, 2020, 2022, 2025 április); pozíciónként volatilitás, kockázati hozzájárulás és likviditás (a napi forgalom hányada, likvidálási napok); VaR-backtest (túllépések, Kupiec-teszt, Basel-zóna); a PM kockázati besorolásának ellenőrzése a tényleges volatilitással; vétó- és sértésstatisztika, a sértések kora; adatminőség és a futások állapota; a Risk döntései és a korábbi mérések.
- **Portfólió élőben:** vagyon, szabad pénz, pozíciók, súlyok, nyereség/veszteség; portfólió-statisztika (béta, szórás, a piaci kockázat aránya, diverzifikáció); melyik papír mennyi kockázatot és mennyi hozamot ad, és mennyire koncentrált a nyereség; összetétel iparág és kockázati bucket szerint, a bucketlimithez mérve; korrelációs mátrix; pozíciónként az a döntés, amellyel bekerült, az ötletére mutató linkkel. Ezek csak megjelenítések, új limit vagy riasztás nem tartozik hozzájuk.
- **Élő nézet:** felül egy futószalag-sáv mutatja, ki dolgozik éppen (Research → PM → Risk → Execution), ki adta át a munkát és vár, ki végzett; alatta ágensenként látszik, mit csinál és mit „gondol” éppen az AI (keresések, olvasott források, köztes következtetések).
- **Ötletmenedzser:** minden ötlet, elfogadott és elutasított, kattintható folyamatábrával; egy ötlet teljes története visszajátszható. Az ábra alján a „Tanulságok” sáv mutatja, melyik döntésből mit vonunk le (a CEO visszajelzései és a Research tanulsága a lezárt pozícióból), a lépések melletti szám pedig azt, hány korábbi visszajelzést kapott meg hozzá az ágens.
- **Tanulságok:** az összes visszajelzés (miből született, kinek szól, hány feladat kapta meg, él-e), a Research tanulságai és a lezárt pozíciók.
- **Agentek nézet:** munkatársanként az elmúlt 7 / 14 / 30 nap: hány feladatot végzett és milyen eredménnyel, milyen döntéseket hozott, mennyi AI-erőforrást használt, mely eszközöket használta a leggyakrabban.
- **Döntési napló** szűrhető listában.
- **Ütemezés:** melyik szakasz (ötletgenerálás, kockázatmérés, pozíció-review, kiértékelés) mikor induljon magától: időpont, napok, ki/be. Alapértelmezés munkanapokon 9:00, 15:00, 15:30 és 21:00.

Az emberi beavatkozás lehetőségei (a folyamatot indítók csak a demo számlán):

| Gomb | Mit csinál |
|---|---|
| **▶ Ötletgenerálás** | azonnal elindít egy reggeli piacátnézést, nem kell az ütemezett időpontig várni; mellette választható, melyik kockázati kategóriából (stabil, mérsékelt, növekedési, spekulatív) keressen ötletet |
| **＋ Saját ötlet** | ember is beadhat ötletet; a PM ugyanazzal a szigorral vizsgálja, mint a Research ötleteit |
| **🔍 Minden pozíció review** / pozíciónként **🔍 Review** | azonnal újraértékelteti az összes vagy egy kiválasztott pozíciót |
| **Kézi döntés** | ember dönthet egy pozíció csökkentéséről vagy zárásáról, indoklással; a méretezést és a végrehajtást ugyanúgy a szervezet végzi |
| **Ütemezés → Mentés** | ember átállítja, melyik szakasz mikor fusson, vagy kikapcsolja. Azonnal nem indít semmit |
| **✎ Visszajelzés** | ember tanulságot vagy javítást ír egy ágens adott lépéséhez; az ágens a következő azonos feladatától megkapja és követi. Folyamatot nem indít |

---

# Technikai leírás

- A szerepeket Claude-alapú LLM-agentek (Research: Sonnet 5.6, Portfolio Manager: Opus 5.6) és determinisztikus szolgáltatások (Execution, Risk) töltik be.
- Minden szerep külön Docker containerben fut.
- Az agentek A2A 1.0 protokollon kommunikálnak.
- Minden feladat egy közös Postgres task store-ba kerül, így a működés auditált.
- A döntések közös tudásbázisba íródnak, a tanulási ciklusokhoz.
- Az ember visszajelzését a runtime teszi az érintett LLM-taszkok promptjába; a tudásbázis taszkonként rögzíti, ki mit kapott meg.
- A portfóliót jelenleg egyetlen Interactive Brokers **paper** számla reprezentálja.

## Struktúra

| Könyvtár | Mi van benne |
|---|---|
| `org/` | A szervezet deklaratív leírása (`org.yaml`), a befektetési szabályok és az agent-leírók sémája |
| `agents/` | 1 könyvtár = 1 szerep = 1 container: `agent.yaml`, `CLAUDE.md`, saját `skills/`, `Dockerfile` (az Execution determinisztikus, ugyanazzal a runtime-mal) |
| `libs/` | Importált Python kód: sémák és szabályok (`auxin-schemas`), A2A-réteg és tracing (`auxin-a2a`), agent runtime (`auxin-runtime`) |
| `mcp-servers/` | Saját MCP szerverek (IBKR) |
| `services/` | Futó, nem-agent containerek (tudásbázis, scheduler a döntés-kiértékelővel, dashboard) |
| `infra/` | Compose (Jaeger is), egress proxy és allowlist |
| `docs/` | szervezeti terv, feladatmodell |

## Futtatás

Előfeltétel: Docker CE, `make`, `uv`, a repó mellett az `ibkrfacade` checkoutja a saját `.env`-jével (`IBKRFACADE_DIR`, alapérték `../ibkrfacade`), és a gyökérben kitöltött `.env` (lásd `.env.example`: `CLAUDE_CODE_OAUTH_TOKEN`, `POSTGRES_PASSWORD`; `ANTHROPIC_API_KEY` ne legyen beállítva).

```
make build && make up      # broker stack, Postgres, tudásbázis, agentek, scheduler, Jaeger, dashboard
make ui                    # dashboard: http://localhost:8080, Jaeger: http://localhost:16686
make down                  # az Auxin leállítása (a broker stacké: make ibkr-down)
make ibkr-restart          # csak az IB Gateway újraindítása, friss IBKR-belépéssel (a make ibkr-down előtt make down kell)
```

Kézi indítás és ellenőrzés:

```
make scan                  # egy napi scan (vételi hurok); ugyanez a dashboardon: ▶ Ötletgenerálás, élő nézettel
make scan bucket=3         # scan egy kockázati bucketre fókuszálva (1 stabil … 4 spekulatív): csak onnan jön ötlet
make review                # napi review (függő megbízások, pozíciónkénti újraértékelés, eladás)
make risk                  # kockázatmérés most (VaR, ES, béta, drawdown), riasztás, kemény sértésnél csökkentés
make risks                 # a Risk mérései
make run-job job=evaluate  # egy scheduler-job most (scan | risk | review | evaluate)
make execute-pending       # zárt piac miatt függő megbízások leadása
make tasks                 # a közös task tábla
make decisions             # a döntési napló
make logs                  # JSON-naplók
make ibkr-check            # broker: health, paper számla, egy ár (megbízás nélkül)
make mcp-check             # IBKR MCP toolok (megbízás nélkül)
make kb-check              # tudásbázis: REST, MCP, keresés
make egress-test           # example.com tiltva, api.anthropic.com átmegy
```

## Felületek

### Dashboard (<http://localhost:8080>)

**Szervezet.** A szervezet a leíróiból rajzolva (`GET /api/org`: `org/org.yaml`, `agents/<név>/agent.yaml`, `SKILL.md`, `CLAUDE.md`, `prompts/`, `PROCEDURE.md`; a dashboard image-be másolva, `AUXIN_ORG_ROOT`): szervezeti ábra (felül a CEO (human) az `org.yaml` `human` részéből, alatta az aktív pozíciók), a kiválasztott pozíció működési alapja (`#org/<agent>`, a CEO-é `#org/human`), pozíció-kártyák (elöl a CEO-é: jóváhagyások, döntési jogok, közvetlen beosztottak) (a skillek és promptok teljes szövege kattintásra), döntési jogok (`org.yaml` `decision_rights`), hozzáférések, átadások. Az LLM-pozícióknál a működési alap része a CEO visszajelzéseinek listája is, kapcsolóval.

**Politika.** A `portfolio-rules.yaml` szabályonként (`GET /api/policy`): érték, az élő portfólió kihasználtsága a limitekhez képest (a szektor és a kockázati bucket ugyanúgy számolva, mint a PM-kapuban), a kikényszerítő ellenőrzési pont és az általa okozott elutasítások száma.

**Portfólió.** A portfólió élőben, az IBKR-ből (`GET /api/portfolio`): NAV, cash, pozíciók, súly, P&L és az utolsó review. A pozíciótábla három nézete: *Alap* (a műveletekkel), *Statisztika* és *Bekerülés* (ötletgazda, tézis, conviction, vételkori upside, a méretet kötő limit). Az ötletlink az ötlet oldalát a PM javaslatánál nyitja meg (`#idea/<id>?step=proposal`).

A statisztika forrásai (számítás: `libs/auxin-schemas/src/auxin_schemas/portfolio.py`, csak megjelenítés):
- **Béta, szórás, kockázati részesedés, korreláció:** a Risk utolsó mérésének bétái és kovarianciamátrixa (`risk_snapshots.measures.covariance`) az élő súlyokkal átszámolva, árfolyam-letöltés nélkül. A mérés óta vett papír „nincs mérés” jelzést kap, és kimarad a portfóliószintű értékekből a következő Risk-futásig.
- **Hozam-hozzájárulás:** a bekerülés óta elért nem realizált P&L és a részeladások eredménye, a lezárt pozíciók külön sorban; átlagáras, jutalékkal, osztalék és kamat nélkül. A realizált P&L a döntési napló `fill` soraiból jön.
- **Bucket, célár, horizont, tézis:** a döntési naplóból.

Pozíciónként két művelet érhető el. A **🔍 Review** egyetlen pozíciót értékeltet újra (`review_trigger` `conid`-dal, függő megbízások nélkül). A **Kézi döntés** REDUCE (célsúllyal) vagy CLOSE döntést rögzít indoklással: `review`-ként, `Kézi` szereppel kerül a döntési naplóba, majd `review_result`-ként megy a PM-nek, aki LLM nélkül, a szokásos determinisztikus méretezéssel ad `SELL` megbízást az Executionnek. A lezárás után a `make run-job job=evaluate` csinál belőle tanulságot.

**Indítás.** A **▶ Ötletgenerálás** egy `scan_trigger`-t küld a Researchnek; a tőle jobbra lévő választóval (`POST /api/scan?risk_bucket=N`) a scan egy kockázati bucketre fókuszál. A **🔍 Minden pozíció review** egy `review_trigger`-t küld a PM-nek: ez a napi review azonnal, vagyis a függő megbízások, majd minden nyitott pozícióra Research-review, és REDUCE / CLOSE esetén SELL. A **＋ Saját ötlet** kézi ötletet ad be (ticker és tézis, opcionálisan háttér): a dashboard feloldja IBKR conidra, `Kézi` szereppel a döntési naplóba írja, majd `idea`-ként a PM-nek küldi, aki ugyanúgy challenge-eli, mint a Research ötleteit. Minden indítás csak PAPER számlán működik, és egyszerre csak egy folyamat futhat.

**Státuszsáv.** Amíg egy agent dolgozik, a fejléc alatt minden fülön színes sáv mutatja, ki dolgozik, min és mióta, és ki adta már tovább a munkát és vár; kattintásra az élő folyamat nyílik meg. A böngészőfül címe is jelzi (`● Research dolgozik – Auxin`); munka nélkül a fejlécben „● nyugalom” áll. Forrása a `GET /api/active` (nyitott taszkok az `a2a_tasks` táblából, 3 másodpercenként): az ütemezett és a `make`-kel indított folyamatok is látszanak. A taszk-timeoutnál régebben nyitva maradt taszkot (leállt container) nem mutatja.

**Élő nézet.** Felül a pipeline-sáv (Research → PM → Risk → Execution; a Risk ott áll, ahol a vétója: a PM és az Execution között) mutatja, ki dolgozik, ki adta át a munkát és vár, ki végzett; az éleken az átadott ötletek, a pre-trade ellenőrzések és a megbízások látszanak (a PM → Execution megbízás a Risk utáni élen, a Risk kényszerített csökkentése visszafelé a PM felé), aktív átadásnál animálva. Alatta agentenként követhető, mit csinál éppen az LLM: keresések, tool-hívások és eredményeik, köztes szöveg és összefoglalt gondolatmenet (az `agent_activity` táblából). Mellette a döntések szerepkör-sávos gráfon jelennek meg, ahogy születnek.

**Ötletek és folyamatok.** Az ötletmenedzser minden generált ötletet listáz (elfogadott / elutasított / folyamatban szűrővel), kattintható folyam-diagrammal; ötletenként a teljes history lejátszható gráfon és szerepkörök szerint is. Külön nézet mutatja a folyamatokat trace szerint, a döntési naplót szűrővel és a taszkokat.

**Tanulságok és visszajelzés.** A Research és a PM minden LLM-lépésénél (ötlet, javaslat, elutasítás, BUY-döntés, review, tanulság; a folyamat nézetben a teljes scan is) ott a **✎ Visszajelzés** gomb (`POST /api/feedback`). A célágenst és a feladattípust a szerver állapítja meg a lépésből; determinisztikus vagy kézi lépésre nincs gomb. Az ötlet ábráján a „Tanulságok” sáv a lépés alatt, szaggatott nyíllal mutatja a hozzá írt visszajelzéseket és a Research tanulságát; a lépésen lévő szám az ott megkapott korábbi visszajelzések száma (`feedback_uses`). A Tanulságok fül (`#outcomes`) az összeset listázza, a felhasználásukkal és kapcsolóval (`POST /api/feedback/{id}/active`), alatta a lezárt pozíciók és a Research tanulságai.

**Ütemezés.** A scheduler négy jobja (`scan`, `risk`, `review`, `evaluate`): időpont (Europe/Budapest), napok, be/ki (`GET /api/schedule`, `PUT /api/schedule/{job}`). Az alapértelmezés a kódban van (`auxin_schemas/schedule.py`); a `job_schedules` tábla (knowledge, `0005` migráció) csak a módosított jobokat tárolja. A scheduler 15 másodpercenként olvassa a knowledge service-ből, újraindítás nem kell; amíg az első olvasás nem sikerül, semmit nem ütemez, később hiba esetén az utolsó ismert ütemezés marad. A nézet figyelmeztet, ha a review előtt nincs aznapi kockázatmérés.

**Risk.** A `risk_snapshots` tábla legutóbbi mérése teljes részletességgel, és az összes mérés idősorként (`GET /api/risk`): VaR / ES / béta / drawdown a soft és kemény limithez mérve; idősor-grafikonok (kis többszörösök, egy tengely, limitvonalak, hover); megsértett limitek a fennállásuk kezdetével, kényszerített csökkentések, vétó- és sértésstatisztika (90 nap, vétóarány a pre-trade ellenőrzésekhez képest); stressztesztek (hipotetikus S&P-sokk bétán át; történelmi ablakok heti adatból, 20 év, a saját akkori hozammal, ha akkor nem kereskedtek vele: béta × S&P); pozíciónként súly, béta, évesített volatilitás, ES-hozzájárulás, drawdown a bekerüléstől, ADV, likvidálási napok (a forgalom 20%-ával); VaR-backtest (napi NAV-változás az előző napi VaR-hoz, 95%: Kupiec, 99%: Basel-zóna, 60 nap felett értelmes); a PM bucket-besorolása a tényleges volatilitáshoz és bétához (400 nap vételei, a lezártak is; jelzi a fordított sorrendet); adatminőség (hozam-napok, helyettesített napok, elavult ár) és az utolsó 10 futás állapota; a Risk döntési napló-bejegyzései (`risk_alert`, `risk_reject`, Risk `review`) és a korábbi mérések. A stressz és a bucket-ellenőrzés csak megjelenítés: ha elbukik, a limitellenőrzés akkor is lefut, a hiba a fülön látszik. A Politika nézet a risk-limiteket és a Risk vétóinak számát is mutatja.

**Agentek.** Agentenként, 7 / 14 / 30 napra: taszkok naponta kimenet szerint, taszk-típusok, döntésinapló-események, LLM-token naponta, a leggyakoribb tool-hívások és az utolsó taszkok (`GET /api/agents`).

A dashboard a DB-t csak olvassa. Öt írási művelete van: a scan, a napi review, a kézi ötlet és a kézi review indítása, valamint a visszajelzés (ez nem indít folyamatot); a döntési naplóba és a visszajelzések közé a knowledge REST-en át ír.

### Jaeger (<http://localhost:16686>)

Trace-ek: A2A-hívások, `invoke_agent` (modell, tokenek, turnök), `execute_tool` (WebSearch, MCP), HTTP. A dashboard minden folyamatnál Jaeger-linket ad (ugyanaz a `trace_id`). Tárolás: Badger a `jaeger-data` volume-on (`infra/compose/jaeger/config.yaml`), 30 napig, a restartot túléli.

### CLI

A `make tasks`, `make decisions` és `make logs` a terminálban mutatja a task táblát, a döntési naplót és a JSON-naplókat.

### Belső végpontok

Mindkét webes felület csak a `127.0.0.1`-re publikál, authentikáció nincs. A többi szolgáltatás kívülről nem érhető el:

| Belső végpont | Hálózat | Ki hívja |
|---|---|---|
| `http://<agent>:8000` (A2A JSON-RPC + SSE, Agent Card) | `agents` | agentek, scheduler, operator |
| `http://knowledge:8000` (REST írás, `/mcp` olvasás) | `agents` | runtime, Execution, Risk, scheduler, dashboard (kézi ötlet, kézi review, visszajelzés, ütemezés) / LLM-agentek |
| `http://mcp-ibkr:8000/mcp` (csak olvasó IBKR-toolok) | `agents`, `ibkr-backend` | LLM-agentek, PM-kapu, Risk, dashboard |
| `http://ibkrfacade:8082/ibkr` (REST, írás is) | `ibkr-backend` | csak az MCP szerver és az Execution |
| `postgres:5432` | `agents` | A2A task store, tudásbázis, dashboard (read-only session) |
| `egress-proxy:3128` (Squid) | `agents`, `egress` | LLM-agentek; allowlist: `api.anthropic.com` |

## Architektúra

```mermaid
flowchart LR
    subgraph host["Host (localhost)"]
        user(["böngésző / make"])
    end

    subgraph ui["ui hálózat (127.0.0.1)"]
        dashboard["dashboard<br/>:8080"]
        jaeger["Jaeger<br/>:16686"]
    end

    subgraph agents["agents hálózat (internal, nincs internet)"]
        scheduler["scheduler<br/>APScheduler"]
        operator["operator<br/>(make scan [bucket=N] / review)"]
        research["Research<br/>LLM"]
        pm["Portfolio Manager<br/>LLM + szabálykapu"]
        exec["Execution<br/>determinisztikus"]
        risk["Risk<br/>determinisztikus"]
        knowledge["knowledge<br/>REST + MCP"]
        postgres[("Postgres<br/>a2a_tasks, decisions,<br/>company_notes, lessons,<br/>feedback, risk_snapshots,<br/>job_schedules")]
        proxy["egress-proxy<br/>Squid"]
    end

    subgraph ibkr["ibkr-backend hálózat (ibkrfacade)"]
        mcp["mcp-ibkr<br/>csak olvasás"]
        facade["ibkrfacade<br/>REST"]
        gateway["IB Gateway"]
    end

    anthropic(["api.anthropic.com"])
    ib(["IBKR paper számla"])

    user --> dashboard & jaeger
    dashboard -- "A2A idea / review_result (kézi)" --> pm
    dashboard -- "REST (kézi ötlet, kézi review, visszajelzés)" --> knowledge
    user -. make .-> operator
    scheduler -- A2A --> research & pm & risk
    operator -- A2A --> research & pm & risk
    pm -- "A2A pre_trade_check" --> risk
    risk -- "A2A review_result (kényszerített)" --> pm
    risk -- MCP --> mcp
    research -- "A2A idea" --> pm
    pm -- "A2A review_request" --> research
    pm -- "A2A order" --> exec
    scheduler -- "A2A decision_outcome" --> research
    research & pm --> proxy --> anthropic
    research & pm -- MCP --> mcp
    research & pm -- "MCP (olvasás)" --> knowledge
    research & pm & exec & risk & scheduler -- "REST (írás, a runtime)" --> knowledge
    knowledge --> postgres
    research & pm & exec & risk --> postgres
    exec -- "REST: order" --> facade
    mcp --> facade --> gateway --> ib
    dashboard --> postgres
    dashboard --> mcp
    research & pm & exec & risk & scheduler -. OTLP .-> jaeger
```

Fő elvek:
- **Egy szerep = egy container.** Közös, hardenelt base image (non-root, read-only root FS, `cap_drop: ALL`, CPU- és memórialimit), a skillek build-időben az image-be sütve.
- **A broker az igazságforrás.** Pozíció és számla élőben az IBKR-ből jön, tükör-tábla nincs. Írási joga (`ibkr-backend` + ibkrfacade `POST /order`) csak az Executionnek van.
- **Az LLM-ek nem írnak.** A tudásbázisba a runtime ír az agentek strukturált (JSON Schema) kimenetéből; az LLM-ek MCP-n át csak olvasnak.
- **Az emberi visszajelzés nem az LLM keresésén múlik.** A runtime fűzi a prompthoz, image build nélkül, a következő taszktól; a prompt- és skillfájlokat nem módosítja.
- **Internet csak a Claude API felé**, a Squid proxyn át, naplózva. A WebSearch szerver-oldali (az Anthropic futtatja).
- **Minden állapot Postgresben.** A2A task store (`a2a_tasks`) és tudásbázis (Alembic-migrációk, full-text keresés).

## Folyamatok

Minden folyamatnak egy `trace_id`-ja van: ez köti össze a task store sorait, a döntési napló bejegyzéseit és a Jaeger-trace-t. Az A2A-ban a címzett nyit új taszkot; a hívás szinkron (a küldő megvárja az eredményt). Timeout: minden taszkra 10 perc. Hiba esetén a taszk `FAILED`, újrapróbálás nincs; a következő ütemezett futás újra előveszi.

### Vétel (ütemezve; alapértelmezés: munkanapokon 09:00)

```mermaid
sequenceDiagram
    autonumber
    participant S as scheduler
    participant R as Research
    participant PM as Portfolio Manager
    participant RK as Risk
    participant E as Execution
    participant KB as knowledge
    participant IB as IBKR (facade)

    S->>R: scan_trigger (kézi indításnál opcionálisan risk_bucket 1–4)
    opt bucket-fókusz
        R->>R: a runtime a promptba teszi a bucket definícióját (a PM risk-bucket skilljéből): csak abból a bucketből jöhet ötlet
    end
    R->>KB: a CEO élő visszajelzései az ötletgeneráláshoz (a runtime a promptba teszi)
    R->>R: hírek, indexek, narratíva (WebSearch, IBKR MCP)
    R->>IB: pozíciók, árak, hírek (IBKR MCP)
    R->>KB: cooldownban lévő papírok (a runtime a promptba teszi), cégtörténet (MCP)
    R->>R: legalább 8 jelölt több szempontból, ebből 2–3 ötlet research_confidence-szel
    loop 2–3 ötlet
        R->>R: cooldown-szűrő (runtime): revisit nélkül vagy új forrás nélkül kihagyja
        R->>KB: idea (a runtime írja)
        R->>PM: idea
        PM->>PM: előszűrés (eszközosztály, deviza, már tartott)
        alt előszűrés elutasítja
            PM-->>KB: idea_reject
        else tovább
            PM->>IB: számla, pozíciók, contract, ár (MCP)
            PM->>KB: a CEO élő visszajelzései az ötletbírálathoz (a runtime a promptba teszi)
            PM->>PM: challenge: portfólió-illeszkedés, majd teljes kutatás (web, IBKR, tudásbázis)
            alt REJECT (gyenge tézis, < 15% upside, nincs hely)
                PM-->>KB: idea_reject (reject_basis, reconsider_if)
            else BUY saját javaslattal + kockázati bucket
                PM-->>KB: proposal
                PM->>PM: szabálykapu és méretezés (conviction → % NAV, a függő vételek levonva)
                alt szabálysértés
                    PM-->>KB: proposal_reject
                else rendben
                    PM->>RK: pre_trade_check (a méretezett BUY)
                    RK->>IB: pozíciók, 2 év napi ár (MCP)
                    alt a teljesülés utáni állapot limitet sért, vagy risk-off
                        RK-->>KB: risk_reject (vétó, nincs cooldown)
                    else jóváhagyva
                    PM-->>KB: order (pillanatkép)
                    PM->>E: order
                    E->>E: ellenőrzés (paper, egyezés, ár)
                    alt piac zárva
                        E-->>KB: függő (15:30-kor megy ki)
                    else piac nyitva
                        E->>IB: POST /order (MKT, DAY)
                        IB-->>E: fill
                        E-->>KB: fill / order_reject
                    end
                    end
                end
            end
        end
    end
```

### Kockázatmérés (ütemezve; alapértelmezés: munkanapokon 15:00)

```mermaid
sequenceDiagram
    autonumber
    participant S as scheduler
    participant RK as Risk
    participant IB as IBKR (MCP)
    participant KB as knowledge
    participant PM as Portfolio Manager
    participant E as Execution

    S->>RK: risk_trigger
    RK->>IB: számla, pozíciók, 2 év napi ár (pozíciók + SPY)
    RK->>KB: legmagasabb rögzített NAV (drawdown)
    RK->>RK: VaR 95%, ES 97,5%, béta, klaszterek, drawdown → limitek
    RK-->>KB: risk_snapshots, minden sértésre risk_alert
    loop minden kemény sértés (pozíció, amelyre nincs függő SELL)
        RK-->>KB: review (Risk: REDUCE célsúllyal / CLOSE, indoklással)
        RK->>PM: review_result
        PM->>PM: size_sell (LLM nélkül)
        PM-->>KB: SELL order
        PM->>E: order (zárt piac: függő, a 15:30-as review elején megy ki)
    end
    Note over RK,PM: a pozíciót érintő riasztásokat a PM a 15:30-as<br/>review_request-ben (risk_alerts) adja a Researchnek
```

### Felülvizsgálat és eladás

```mermaid
sequenceDiagram
    autonumber
    participant S as scheduler
    participant PM as Portfolio Manager
    participant E as Execution
    participant R as Research
    participant KB as knowledge
    participant IB as IBKR (facade)

    S->>PM: review_trigger
    PM->>E: execute_pending
    E->>IB: a reggel függőben maradt megbízások
    PM->>IB: számla, pozíciók (MCP)
    loop minden nyitott pozíció, egymás után
        PM->>R: review_request (pozíció + vételi javaslat a naplóból + a Risk mai riasztásai)
        R->>KB: a CEO élő visszajelzései a review-hoz (a runtime a promptba teszi)
        R->>R: újraértékelés (hírek, ár, exit-triggerek, tanulságok)
        R-->>KB: review (HOLD / REDUCE / CLOSE)
        R-->>PM: eredmény
        alt REDUCE vagy CLOSE
            PM->>PM: size_sell (LLM nélkül)
            PM-->>KB: SELL order
            PM->>E: order
            E->>IB: POST /order (SELL ≤ tartott − folyamatban lévő eladás)
            E-->>KB: fill / order_reject
        end
    end
```

### Kézi review (dashboard, bármikor)

```mermaid
sequenceDiagram
    autonumber
    actor U as user
    participant D as dashboard
    participant IB as IBKR (MCP / facade)
    participant KB as knowledge
    participant PM as Portfolio Manager
    participant E as Execution

    U->>D: Kézi review: REDUCE (célsúly) vagy CLOSE + indoklás
    D->>IB: PAPER számla és nyitott pozíció ellenőrzése
    D-->>KB: review (agent: dashboard, szerep: Kézi)
    D->>PM: review_result
    PM->>IB: számla, pozíciók (MCP)
    PM->>PM: size_sell (LLM nélkül)
    alt van eladandó mennyiség
        PM-->>KB: SELL order
        PM->>E: order
        E->>IB: POST /order (SELL ≤ tartott − folyamatban lévő eladás)
        E-->>KB: fill / order_reject
    end
    Note over PM,E: a lezárás után a 21:00-s (vagy kézi) evaluate<br/>decision_outcome-ot és tanulságot csinál
```

### Feedback loop

```mermaid
sequenceDiagram
    autonumber
    participant S as scheduler (evaluate)
    participant KB as knowledge
    participant R as Research

    S->>KB: fill-ek a döntési naplóból
    S->>S: lezárt pozíciók: bevétel − költség − jutalék
    loop minden új lezárt pozíció
        S-->>KB: decision_outcome
        S->>R: decision_outcome
        R->>KB: a CEO élő visszajelzései a tanulságíráshoz (a runtime a promptba teszi)
        R->>R: lesson skill
        R-->>KB: tanulság (lessons)
    end
    Note over R,KB: a tanulságot az agentek maguk olvassák vissza (knowledge MCP):<br/>a Research review-nál, a PM ötletbírálatnál, a papír előzményeivel
```

### Emberi visszajelzés

A gépi tanulsággal szemben ez nem az agent keresésén múlik: a runtime minden LLM-taszk előtt lekéri az élő visszajelzéseket, és a prompt végére fűzi (`## Feedback from the CEO (human)`).

```mermaid
sequenceDiagram
    autonumber
    participant H as CEO (human)
    participant D as dashboard
    participant KB as knowledge
    participant A as Research / PM (runtime)

    H->>D: ✎ Visszajelzés egy lépésre (szöveg, hatókör)
    D->>KB: POST /feedback (agent, feladattípus, forráslépés)
    Note over A: később: azonos típusú taszk érkezik
    A->>KB: POST /feedback/apply (agent, feladattípus, conid, task_id)
    KB->>KB: feedback_uses: melyik taszk mit kapott meg
    KB-->>A: élő visszajelzések (minden feladatra + erre a papírra)
    A->>A: LLM: prompt + visszajelzések, az indoklásban jelzi, ha változtattak
    D-->>H: az ábrán: tanulság a lépés alatt, szám az új lépésen
```

Ha a knowledge nem válaszol, a taszk FAILED: visszajelzés nélkül nem dolgozik tovább. A scan minden papírhoz kötött visszajelzést is megkap, mert bármelyik papírt javasolhatja.

## Szervezeti modell

Ez a fejezet a szervezet naprakész leírása. Gépileg olvasható megfelelői: [`org/org.yaml`](org/org.yaml) (egységek, pozíciók, jelentési vonalak, döntési jogok), [`org/rules/portfolio-rules.yaml`](org/rules/portfolio-rules.yaml) (befektetési szabályok), `agents/<név>/agent.yaml` (szerepenkénti leíró). Az eredeti, 1. fázisbeli terv: [`docs/ORG.md`](docs/ORG.md).

### Szervezeti ábra

```mermaid
flowchart TB
    human(["CEO (human)<br/>jóváhagyó: szabály-, skill- és promptmódosítás<br/>visszajelzés: Research, PM"])

    subgraph core["Core befektetési egység · működik"]
        direction TB
        pm["Portfolio Manager<br/>LLM-agent + determinisztikus kapuk"]
        research["Research<br/>LLM-agent"]
        exec["Execution<br/>determinisztikus"]
    end

    subgraph riskunit["Risk egység · működik"]
        risk["Risk<br/>determinisztikus, független"]
    end

    subgraph planned["Tervezett egységek · még nincs pozíciójuk"]
        direction LR
        compliance["Compliance"]
        operations["Operations"]
        reporting["Reporting"]
    end

    subgraph support["Támogató szolgáltatások · nem szerepek"]
        direction LR
        knowledge[("knowledge<br/>döntési napló, cégjegyzetek,<br/>tanulságok, visszajelzések, agent_activity")]
        scheduler["scheduler · alapértelmezés<br/>09:00 scan · 15:00 risk<br/>15:30 review · 21:00 evaluate"]
        dashboard["dashboard<br/>:8080"]
        mcp["mcp-ibkr<br/>csak olvasó IBKR-toolok"]
        facade["ibkrfacade<br/>REST az IB Gateway fölött"]
        jaeger["Jaeger<br/>trace, Badger, 30 nap"]
    end

    pm -- "jelent" --> human
    research -- "jelent" --> pm
    exec -- "jelent" --> pm
    risk -- "jelent" --> human
    risk -. "vételi vétó, kényszerített csökkentés" .-> pm
    core & riskunit -. "használja" .-> support

    classDef plannedUnit stroke-dasharray: 6 4,color:#888
    class compliance,operations,reporting plannedUnit
```

Jelentési vonal: a Research és az Execution a Portfolio Managernek, a PM és a Risk a CEO-nak (human) jelent, aki a szervezet tetején áll (`org.yaml` `human`; ember, nem agent). A Risk szándékosan nem a PM alá tartozik: a kockázatot nem az méri, aki vállalja, és a PM nem írhatja felül a vétóját vagy a kényszerített csökkentést. Döntési jogai (`org.yaml`): ellenőrzi a kockázati limiteket, vétózhat minden vételt, kemény sértésnél dönthet egy pozíció csökkentéséről vagy zárásáról (ez felülírja a Research HOLD-ját), limitmódosítást csak javasolhat. Az időzítést (melyik szakasz mikor fusson, vagy egyáltalán fusson-e) a CEO állítja a dashboard „Ütemezés” fülén. Az ember nem hagy jóvá egyenként megbízást (tech demo, paper számla), csak a szabályok, skillek és promptok módosítását; a Research és a PM munkáját visszajelzéssel javíthatja, amely a következő azonos feladatuktól kötelező. A tervezett egységek (compliance, operations, reporting) az `org.yaml`-ban már szerepelnek, de még nincs pozíciójuk.

A támogató szolgáltatások nem szerepek, hanem infrastruktúra. A `knowledge` a tudásbázis egyetlen gazdája (a Risk méréseit is ő tárolja, `risk_snapshots`): REST-en ír, az agenteknek MCP-n csak olvasást ad; az `agent_activity` az élő nézetet szolgálja, best-effort, nem memória. A scheduler az időzítéseit a `knowledge`-ből olvassa (`job_schedules`). A scheduler `evaluate` jobja a döntés-kiértékelő: a lezárt pozíciók realizált hozamát a fill-ekből számolja (benchmark nélkül), és `decision_outcome`-ként a naplóba és a Researchnek küldi. Az ibkrfacade külön repó, paper/live védelemmel és idempotens orderrel. A Jaeger a trace-eket 30 napig őrzi (Badger, `jaeger-data` volume); az audit forrása a Postgres.

### Pozíciók (UML)

```mermaid
classDiagram
    direction TB

    class Agent {
        <<abstract>>
        +name
        +A2A server :8000
        +Agent Card (agent.yaml)
        +task store: Postgres
        +trace: OTel
    }

    class Research {
        <<LLM: Claude Sonnet 5.6>>
        felelős: napi piaci összkép, sentiment, narratíva
        felelős: legalább 8 jelöltből 2–3 ötlet IBKR conidra oldva, research_confidence-szel
        nem szűr: piaci hangulat, 15% upside, portfólió-illeszkedés (az a PM-é)
        felelős: napi pozíció-újraértékelés HOLD / REDUCE / CLOSE
        felelős: tanulság a lezárt pozíciókból
        kihagyja: már tartott; cooldownban lévőt csak revisit-tel javasol
        fókusz: opcionális risk_bucket a scan_trigger-ben, csak abból a bucketből javasol
        nem: challenge, célár, méretezés, megbízás
        skill: market-scan
        skill: narrative-and-sentiment
        skill: idea-generation
        skill: position-review
        skill: lesson
        tool: WebSearch, WebFetch, IBKR MCP, knowledge MCP
        követi: a CEO (human) visszajelzései, a promptban
        fogad: scan_trigger, review_request, decision_outcome
        küld: idea, review_result, lesson
    }

    class PortfolioManager {
        <<LLM: Claude Opus 5.6 + determinisztikus kapuk>>
        előszűrés LLM előtt: eszközosztály, bázisdeviza, már tartott
        challenge: előbb portfólió-illeszkedés, utána teljes kutatás
        döntés: BUY saját javaslattal vagy REJECT indoklással (reject_basis, reconsider_if)
        javaslat: célár, horizont, legalább 3 kockázat és 3 datált forrás, conviction 1-5
        skill: idea-challenge
        skill: risk-bucket
        kapu: size_buy (portfolio-rules.yaml)
        review: size_sell, LLM nélkül (napi és kézi review)
        tool: WebSearch, WebFetch, IBKR MCP, knowledge MCP
        követi: a CEO (human) visszajelzései, a promptban
        fogad: idea (Research vagy kézi), review_trigger, review_result (kézi vagy Risk)
        küld: order, idea_reject, proposal_reject, review_request, execute_pending, pre_trade_check
    }

    class Execution {
        <<determinisztikus>>
        ellenőrzés: paper számla, egyezés a PM döntésével
        ellenőrzés: SELL legfeljebb a tartott mennyiség, friss ár
        megbízás: market, DAY, csak kereskedési időben
        zárt piacnál: függő, a 15:30-as review adja le
        idempotens: client_order_id = decision_id
        egyedüli IBKR írási jog
        fogad: order, execute_pending
        küld: fill, order_reject
    }

    class Risk {
        <<determinisztikus, független>>
        jelent: az embernek, nem a PM-nek
        mér: VaR 95%, ES 97,5% historical simulation, 250 nap
        mér: béta a SPY-hoz, korreláló klaszterek, drawdown
        riaszt: risk_alert minden limitsértésre
        dönt: kemény sértésnél REDUCE / CLOSE
        vétó: minden BUY előtt, a teljesülés utáni állapotra
        nem: megbízás, méretezés, IBKR írás
        fogad: risk_trigger, pre_trade_check
        küld: risk_alert, risk_reject, review_result
    }

    class Scheduler {
        <<service>>
        alapértelmezett idők, a CEO állíthatja
        09:00 scan
        15:00 risk
        15:30 review
        21:00 evaluate
    }

    class Dashboard {
        <<service>>
        kézi ötlet → idea
        kézi review → review_result
        visszajelzés egy lépésre → feedback
        scan (opcionálisan egy bucketre) és review indítása
        Risk nézet: mérések, limitek, döntések
        ütemezés módosítása → job_schedules
    }

    class Knowledge {
        <<service>>
        decisions (döntési napló)
        company_notes
        lessons
        feedback, feedback_uses (CEO visszajelzései)
        agent_activity
        risk_snapshots
        job_schedules
    }

    Agent <|-- Research
    Agent <|-- PortfolioManager
    Agent <|-- Execution
    Agent <|-- Risk

    Scheduler ..> Research : scan_trigger, decision_outcome
    Scheduler ..> PortfolioManager : review_trigger
    Scheduler ..> Risk : risk_trigger
    PortfolioManager --> Risk : pre_trade_check
    Risk --> PortfolioManager : review_result (kényszerített)
    Risk ..> Knowledge : ír (risk_snapshots, risk_alert, risk_reject)
    Dashboard ..> Research : scan_trigger (risk_bucket?)
    Dashboard ..> PortfolioManager : idea, review_trigger, review_result
    Dashboard ..> Knowledge : ír (kézi ötlet, kézi review, feedback)
    Research --> PortfolioManager : idea, review_result
    PortfolioManager --> Research : review_request
    PortfolioManager --> Execution : order, execute_pending
    Research ..> Knowledge : olvas (a runtime ír)
    PortfolioManager ..> Knowledge : olvas (a runtime ír)
    Execution ..> Knowledge : ír (order, fill)
```

### Ellenőrzési pontok

```mermaid
flowchart LR
    idea(["ötlet<br/>Research (scan, opcionálisan bucket-fókusszal) vagy kézi"])
    review(["review: REDUCE / CLOSE<br/>Research vagy kézi"])
    g0{"cooldown-szűrő<br/>Research runtime, determinisztikus"}
    skip["kihagyva (skipped)"]
    g1{"PM előszűrés<br/>determinisztikus, LLM előtt"}
    g2{"PM challenge<br/>LLM"}
    g3{"PM szabálykapu<br/>determinisztikus"}
    gr{"Risk pre-trade vétó<br/>determinisztikus"}
    riskrun(["Risk napi mérés<br/>kemény limitsértés"])
    sell["size_sell<br/>LLM nélkül"]
    g4{"Execution ellenőrzés<br/>determinisztikus"}
    ib(["IBKR paper számla<br/>fill"])
    r1["idea_reject"]
    r2["proposal_reject"]
    rr["risk_reject"]
    r3["order_reject"]

    idea --> g0 -- tovább --> g1 -- tovább --> g2 -- BUY --> g3 -- méretezve --> gr -- order --> g4 -- rendben --> ib
    review --> sell -- SELL order --> g4
    riskrun -- "REDUCE / CLOSE (Risk döntése)" --> sell
    g0 -- "érdemben elutasított papír cooldownban,<br/>revisit vagy új forrás nélkül" --> skip
    g1 -- "eszközosztály, nem bázisdeviza,<br/>már tartott pozíció" --> r1
    g2 -- "portfólió-illeszkedés (cash, ugyanaz a fogadás,<br/>bucket helye), gyenge tézis, hiányzó adat,<br/>15%-nál kisebb hozampotenciál" --> r1
    g3 -- "portfolio-rules.yaml: upside, pozíció-,<br/>szektor-, bucketlimit, szabad cash" --> r2
    gr -- "a teljesülés után VaR, ES, béta vagy<br/>klaszter a limit fölött, risk-off; nincs válasz" --> rr
    g4 -- "nem paper számla, eltér a PM döntésétől,<br/>SELL több a tartottnál, nincs friss ár" --> r3
```

Minden elutasítás indoklással kerül a döntési naplóba, és végleges (nincs visszadobási kör). A Risk vétója a megbízás naplózása előtt történik, így vétózott megbízás nem kerülhet a függő megbízások közé; cooldownt nem indít. A PM érdemi elutasítása cooldownt indít: ezalatt a Research csak azzal javasolhatja újra a papírt, hogy mi változott, az elutasítás utáni forrással; a kihagyott ötlet nem kerül a naplóba, csak a scan taszk eredményébe. A kézi ötlet a cooldown-szűrő kivételével ugyanazokon a kapukon megy át, ugyanazzal a mércével, mint a Research ötletei. A Research nem kapu: scanenként 2–3 ötletet kötelező adnia (a `MarketScanResult` séma kikényszeríti, legalább 8 vizsgált jelölttel a `candidates_considered`-ben), a gyengébbet `research_confidence: low` jelöléssel; a szűrés a PM-é (2026-12-10). Ha az adatok hiánya miatt (pl. elérhetetlen broker) nem tud ennyit adni, a scan taszk FAILED, ami látható. Elavult (`stale`) ár miatt sem a Research, sem a PM nem ejt el ötletet: az utolsó napi záróárral dolgoznak (a PM-kapu is erre méretez), a megbízáshoz az Executionnek úgyis friss ár kell.
