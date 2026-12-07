# Ashkelon collector changes — Agent B

The existing catalog, latest.json and national directory/backup formats remain
compatible. Direct Carrefour collection now precedes Over in all environments.
The fallback archive uses bounded immutable HTTP ranges through the explicit
Over resource URL; it does not download a whole archive. If direct directory
collection fails, archive recovery is attempted; a failed individual price file
retains its prior data. Alternative store numbers require unambiguous official
Carrefour Stores evidence. Subchain identity is checked as well as chain/store.

The national backup reads its previous quotes first. Over failure does not prevent
a separate PriceIL spot check. PriceIL is limited to three fixed public products,
eight store lookups and twelve requests total, with 3.2-second domain spacing.
Mapping requires a unique GLN/store/address match and explicit non-weighted product
semantics. Same-day legacy quotes cannot prove intraday order, so existing ones
are retained; exact timestamp ingestion is reserved for C's contract.

Additive `.observations.json` files record listing, download, decompression,
parsing and identity independently. `national-observations.json` records provider
failure boundaries and request totals. `sourceEffectiveAt`, `observedAt`,
`identityStatus` and `rawSha256` are additive branch fields. Old `verifiedAt` and
quote dates remain the freshness authority when data is retained.

The four `collector_*.py` utilities are identical standalone copies in
`mezol-retailer-prices`; keep them synchronized until a shared package exists.
Their budgets are shared within one Python process. Existing production workflows
are unchanged; coordination of request budgets across jobs belongs to E.
TLS validation remains enabled. Python's system trust store is used when certifi
is absent. Any certificate failure is reported rather than bypassed.

Run on Python 3.12:

```sh
python -m pip install pytest
python -m pytest -q
```

The 14 local tests include identity/binding rejection, direct-before-archive order,
invalid quotes, day-order preservation, DTD rejection and PriceIL recovery with
Over unavailable. Bounded live samples verified one Ashkelon Shufersal file
(6,107 rows) and one Carrefour file (5,666 rows), not all branches.

The full observation/discovery contract, source-license review and single shared
evidence set are in the companion `mezol-retailer-prices` branch:

- [Contract](https://github.com/MeniViner/mezol-retailer-prices/blob/codex/mezol-retailer-collectors/docs/collectors.md)
- [Evidence report](https://github.com/MeniViner/mezol-retailer-prices/blob/codex/mezol-retailer-collectors/docs/collector-evidence/README.md)

No OIS code or API integration was enabled: code licenses restrict commercial use
without written permission, and API credentials/redistribution permission are
unresolved. PriceIL supplier labels remain explicit. No deployment, billing,
account creation, production workflow change or main merge is included.
