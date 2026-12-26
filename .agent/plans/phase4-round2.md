# Execution plane, round 2: how the findings of `reviews/phase4.md` are fixed

One idea per root cause; finding numbers in brackets.

1. **An order exists from its approval.** The evaluation's write transaction stores the approved order (NEW), the
   approval it came from and the records of both. There are no reservations. [05, 34C]
2. **Two steps to a broker.** `NEW -> SUBMITTED` is a claim one process wins; then a last look (order status, halt flag,
   age in LIVE) directly before the call. Nothing in between can wait. A close goes the same way. [04, 05, 15]
3. **Records are stored with what they record** (`outbox` in `execution.db`, `records.py`) and moved to the vault after,
   each once, also after a restart. Every wait for the vault is bounded. An order is sent only when the records before it
   are in the vault; a halt leaves them for later. `audit verify` compares the two. [02, 27, 31]
4. **A halt**: the file first (data directory only, whatever the configuration says), then every broker at the same time
   under one deadline: cancel ours, ask what else is open there, book, close the positions, ask what the account still
   holds. The report names the directory, the mode, orders, positions, and everything left. [02, 03, 08-14, 43]
5. **What nobody confirmed is not certain.** A market order makes room only once the broker has it (ACCEPTED). "No such
   order" counts only from the account it was sent to, asked by its id, after 60 s from sending, and never for an order
   the broker had acknowledged. [03, 06, 07, 13]
6. **Reports**: below what is booked, only a note; FILLED without a quantity stays open; increments are priced from the
   booked fills; overfills recorded; fees in coins are a sale of those coins; any report that an order lives reopens
   it. [15, 17, 18, 33]
7. **Brokers**: ccxt trades only exchanges listed with a way to ask by our id; spot only; time in force sent or refused;
   prices away from the market. Alpaca answers are read raw, so unknown words stay open. Every order keeps venue and
   account. [07, 13, 20, 32, 37, 40]
8. **Rules**: closes (never past flat) are exempt from per-order caps, duplicates, lockout and breaker; target weights
   refuse while an uncertain order rests on the symbol; refusals for asking too often are no rejects; lockouts per
   strategy; `as_shown` can never be accepted, other soft rules only as far as they were shown; one spelling per market;
   the capability carries the hash of the limits; resting entries are cancelled when the daily loss trips. [01, 19, 21,
   22, 30, 34B, 36, 38]
9. **The book an approval is checked on**: positions, equity from the account in PAPER and LIVE, differences accepted by
   name only, held positions need marks of at most `mark_max_age_s`, a snapshot says which fills it includes. [16, 26]
10. **Operator**: `trade flatten` (LIVE with the typed confirmation), `trade cancel --write-off`, approving asks for the
    terminal code and in LIVE for the confirmation, before the approval is used up; every field shown. [21, 25, 29, 35]
11. **LIVE admission** always (no switch), an override covers the verdict it was given for, no certificates from the
    future, none whose orders this plane does not place. [23, 28, 38]
12. **Agents**: proposals only for symbols whose class the operator set; prices by asset class. [24]
