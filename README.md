# Wormhole structure scanner (EVE Online)

Guesses whether a wormhole system has an Upwell structure (or a POS), using only
public data from [zKillboard](https://zkillboard.com) and EVE's [ESI](https://esi.evetech.net) API.

**Use it in your browser: https://aaronparkinson1.github.io/wh-structure-scanner/**
The full C1–C3 table is re-scanned daily by GitHub Actions. The "Check one system" tab
runs a live check on any J-code. To link straight to a check, use `…/#check=J123456`.

> **It can't prove a system is empty.** Private structures aren't in any public API.
> A quiet system with an unbothered citadel leaves no trace. Only being in the system is certain.

## Requirements

Python 3.9+. Standard library only, so there's nothing to install.

## Check one system

```
python wh_check.py J123456
python wh_check.py J123456 --days 180 --pages 10
```

`--days` is the look-back window (default 90). `--pages` is how many zKillboard pages of 200 kills to read (default 5).

## Scan every C1–C3 wormhole and browse the results

```
python scan_all.py
```

This takes about 30 minutes for all ~1,400 C1–C3 systems. It writes `report.html`, which you open
in any browser: a sortable, filterable table that refreshes itself while the scan runs.

You can stop and restart the scan: systems scanned in the last 24 hours are skipped.
Other options:

```
python scan_all.py --classes 1 2      # only C1 and C2
python scan_all.py --limit 20         # quick test on 20 systems
python scan_all.py --max-age 0        # re-scan everything
```

## What it looks for

| Signal | Points | Meaning |
|---|---|---|
| A structure appears as an attacker on a killmail | 100 | A live structure was there on that date |
| zKillboard places a kill next to a player structure | 60 | Same |
| Ship heavier than can jump into the class (~62M kg C1, ~375M kg C2–C4) | 40 | Probably built in system, so there's an industry structure |
| POS tower or POS guns on a killmail | 30 | An old-style starbase, not Upwell |
| Upwell structure destroyed | 10–25 | Higher if the owner kept operating afterwards (may have re-anchored) |
| A corp active on 4+ days across 2+ weeks | 25 | Probable residents (may also be evicting the residents) |
| NPC kills in the last hour (ESI) | 10 | Someone is running sites |
| Mobile depots / tractor units lost | 5 | People stage in the system |

Verdicts: **Very likely** at 100 or more, **Likely** at 50 or more, **Possible** at 25 or more, otherwise **No evidence**.

## Notes

- Requests to zKillboard are throttled to stay polite. Please don't crank `--workers` up.
- Wormhole class comes from the region name (A-R… = C1, B-R… = C2, C-R… = C3, and so on).
- Mass limits are approximate, and the heavy-ship check is skipped for C5 and C6.
