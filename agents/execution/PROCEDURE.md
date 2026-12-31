# Execution – működési rend (determinisztikus, nem AI)

Az Execution nem LLM: nincs skillje és promptja, a lenti lépéseket kód hajtja végre (`libs/auxin-runtime/src/auxin_runtime/execution.py`). Az egyetlen Auxin-komponens, amely megbízást adhat le a brokernél (IBKR, ibkrfacade REST).

## Bemenet
- `order`: a Portfolio Manager vételi vagy eladási megbízása (BUY / SELL, mennyiség, conid).
- `execute_pending`: a zárt piac miatt függőben maradt megbízások leadása és a beküldöttek követése (napi ütemezés 15:30-kor, kézzel `make execute-pending`).

## Lépések egy megbízásra
1. **Idempotencia:** ha a döntési naplóban már van teljesülés (`fill`) vagy elutasítás (`order_reject`) ehhez a döntéshez, nem csinál semmit; ha már be van küldve, csak a státuszát kérdezi le. Ha a brokernél már ott van a megbízás, de a naplóból hiányzik (elveszett a leadás válasza), pótolja a naplót, és nem küldi újra.
2. **Ellenőrzés** – bármelyik hibánál `order_reject`, a megbízás nem megy ki:
   - **Paper számla:** a broker-számla `PAPER` módú és paper számlaszámú (`NOT_PAPER_ACCOUNT`).
   - **Egyezés a PM döntésével:** a döntési naplóban van a PM megbízás-bejegyzése ehhez a `decision_id`-hoz, és az azonosító, conid, irány és mennyiség pontosan egyezik (`MISMATCH`).
   - **Long only:** eladásnál a mennyiség nem nagyobb a tartottnál, levonva belőle a még folyamatban lévő eladások hátralévő részét (`MISMATCH`). Az ellenőrzés és a leadás egyszerre csak egy megbízásra fut.
3. **Kereskedési idő:** ha az instrumentum piaca zárva van, a megbízás függőben marad a naplóban; a következő `execute_pending` adja le.
4. **Leadás:** piaci megbízás (`MKT`, `DAY`), `client_order_id` = a PM döntésének azonosítója, így kétszer nem mehet ki. Ár nélkül a broker visszadobja (`NO_PRICE`), egyéb visszautasításnál (4xx) `BROKER_ERROR`.
5. **Követés:** legfeljebb 30 másodpercig 5 másodpercenként lekérdezi a státuszt. Teljesülésnél `fill` (mennyiség, átlagár, jutalék) kerül a döntési naplóba; ha a broker törölte, `order_reject` (`CANCELLED`).

**Brokerkiesés** (nincs kapcsolat, 5xx, még ismeretlen számlatípus): ez nem elutasítás. A megbízás függőben marad, a taszk `FAILED` lesz, és a következő `execute_pending` újra megpróbálja; ott egy kiesés nem állítja meg a többi megbízást.

## Amit nem csinál
- Nem dönt: sem a vételről, sem a mennyiségről. Azt a PM és a szabálykapu (kód) dönti el; az Execution csak ellenőriz és végrehajt.
- Nem ír át megbízást, és nem kereskedik élő számlán.
