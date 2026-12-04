#!/usr/bin/env python3
"""Read the seven districts' food-licence registers and update data/licences.json.

    python3 nss_harvest.py              # read and update
    python3 nss_harvest.py --dry-run    # read and report, write nothing

Each licence is kept by its management number (MGTNO) from the day it is first
seen, with what the register said, why it is or is not listed, and where the
register itself places it (its X and Y, converted by register_point()). Kakao's
address search did that until 30 October 2026, when it was dropped because
Kakao forbids storing its results. A licence that later closes is marked closed with the
register's closing date; nothing is ever deleted.

Exit 0 all read, 1 a lookup or table gap worth a look, 2 a register NOT CHECKED.

⚠️ The API's paging is UNSTABLE: rows are unsorted and each full read repeats
some and skips others (three reads of Yongsan's restaurant list on 10 October
2026 gave 14,330, 14,212 and 13,876 distinct licences of 16,666). Reads are
unioned until the count reaches the list total, or three in a row add nothing.
Copied from ~/Scripts/seoul_weekly.py's licence_rows(), deliberately not
imported across repositories.

⚠️ A register that cannot be read, reads short of the last good count by more
than LIST_SHRINK, or names another district in its addresses is NOT CHECKED:
its licences are neither added nor marked closed. A failed read must never look
like a quiet day, and a short one must never close a licence it merely missed.
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

from nss_common import (API, DATA, DISTRICTS, KEYCHAIN, REGISTERS, STATE, TYPES,
                        english_name, exclusion, neighborhood, reexclude,
                        register_point, services, type_info)

SEOUL = ZoneInfo("Asia/Seoul")
FIRST_RUN_DAYS = 70   # how far back an empty state starts the archive
LATE_DAYS = 60        # a licence can enter the register late; look this far back
LIST_SHRINK = 0.98    # a list under 98% of its last good total is a bad read
OTHER_DISTRICT_MAX = 0.01


def keychain(service, account):
    return subprocess.run(["security", "find-generic-password", "-s", service,
                           "-a", account, "-w"], capture_output=True,
                          text=True).stdout.strip()


PAGE_TRIES = 3


def read_page(svc, key, a, tries=PAGE_TRIES, pause=5):
    """One 1,000-row page, retried on a reply that is not a good JSON page.

    ⚠️ Without this a single bad page among the hundreds a run requests made the
    whole register NOT CHECKED: runs from late November lost one to fourteen
    registers to "Expecting value: line 1 column 1", while thirty back-to-back
    requests on 5 December 2026 all came back fine, so the fault is
    intermittent. A page that still fails after `tries` raises, so the register
    is still NOT CHECKED, never read short.
    """
    for attempt in range(1, tries + 1):
        r = subprocess.run(["curl", "-s", "--max-time", "60",
                            API.format(key=key, svc=svc, a=a, b=a + 999)],
                           capture_output=True, text=True, timeout=90,
                           stdin=subprocess.DEVNULL)
        try:
            d = json.loads(r.stdout).get(svc)
        except (ValueError, AttributeError):
            d = None
        if d and d.get("RESULT", {}).get("CODE") == "INFO-000":
            return d
        if attempt < tries:
            time.sleep(pause * attempt)
    raise RuntimeError(f"{svc} rows {a}-{a + 999}, {tries} tries, last curl exit "
                       f"{r.returncode}: {r.stdout[:150]!r}")


def read_once(svc, key):
    rows, a = [], 1
    while True:
        d = read_page(svc, key, a)
        rows += d.get("row") or []
        total = d["list_total_count"]
        a += 1000
        if a > total:
            return rows, total


def read_all(svc, key, max_reads=12):
    seen, quiet = {}, 0
    for _ in range(max_reads):
        rows, total = read_once(svc, key)
        before = len(seen)
        for r in rows:
            seen.setdefault(r["MGTNO"], r)
        quiet = quiet + 1 if len(seen) == before else 0
        if len(seen) >= total or quiet >= 3:
            return list(seen.values()), total
    raise RuntimeError(f"{svc}: still incomplete after {max_reads} reads "
                       f"({len(seen)} of {total})")


def clean(v):
    return (v or "").strip() if isinstance(v, str) else v


def record(row, district, register, today):
    type_ko = clean(row.get("UPTAENM"))
    type_en, group = type_info(type_ko, register)
    road, lot = clean(row.get("RDNWHLADDR")), clean(row.get("SITEWHLADDR"))
    name = clean(row.get("BPLCNM"))
    return {
        "name": name, "name_en": english_name(name),
        "district": district, "register": register,
        "type_ko": type_ko, "type_en": type_en, "group": group,
        "licensed": clean(row.get("APVPERMYMD")),
        "road": road, "lot": lot, "dong": neighborhood(road, lot),
        "excluded": exclusion(row),
        "status": "licensed", "first_seen": today,
        **place(row),
    }


def place(row):
    """{"lat", "lon"} from the register's own X and Y, or {} when it has none."""
    pt = register_point(row.get("X", ""), row.get("Y", ""))
    return {"lat": pt[0], "lon": pt[1]} if pt else {}


def check_list(rows, last_total, gu):
    """Why a register's read cannot be trusted, or None. Pure, for tests."""
    if last_total and len(rows) < last_total * LIST_SHRINK:
        return f"read {len(rows)}, last good {last_total}"
    other = sum(gu not in (r.get("RDNWHLADDR") or "") + (r.get("SITEWHLADDR") or "")
                for r in rows)
    if other > len(rows) * OTHER_DISTRICT_MAX:
        return f"{other} of {len(rows)} rows are not in {gu}"
    return None


def merge(licences, rows, district, register, today, floor):
    """Add licences dated on or after `floor` not yet tracked, and close the
    tracked ones the register now shows closed. Returns (added, closed,
    unknown types). Only ever called on a read check_list() passed."""
    added = closed = 0
    unknown = set()
    for r in rows:
        mgt = r["MGTNO"]
        operating = r.get("TRDSTATEGBN") == "01"
        if mgt in licences:
            e = licences[mgt]
            # The register's position wins on every read, so a corrected X and Y
            # reaches the map, and no other source's pin survives.
            e.pop("lat", None), e.pop("lon", None)
            e.update(place(r))
            if not operating and e["status"] != "closed":
                e["status"], e["closed"] = "closed", clean(r.get("DCBYMD")) or today
                closed += 1
            continue
        day = clean(r.get("APVPERMYMD"))
        if not operating or not day or day < floor:
            continue
        e = record(r, district, register, today)
        if e["type_ko"] not in TYPES and not e["excluded"]:
            unknown.add(e["type_ko"])
        licences[mgt] = e
        added += 1
    return added, closed, unknown


def write_json(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True))
    os.replace(tmp, path)


def main(argv):
    dry = "--dry-run" in argv
    unknown = [a for a in argv if a != "--dry-run"]
    if unknown:
        sys.exit(f"unknown arguments: {unknown}")
    log = lambda m: print(m, flush=True)
    key = keychain(*KEYCHAIN)
    if not key:
        log("NOT CHECKED: no Keychain item seoul-open-data")
        return 2
    DATA.mkdir(exist_ok=True)
    try:
        state = json.loads(STATE.read_text())
    except FileNotFoundError:
        state = {"licences": {}, "totals": {}}
    licences, totals = state["licences"], state["totals"]
    today = dt.datetime.now(SEOUL).date()
    late = (today - dt.timedelta(days=LATE_DAYS)).isoformat()
    first = (today - dt.timedelta(days=FIRST_RUN_DAYS)).isoformat()
    not_checked, added, closed, unknown_types = [], 0, 0, set()

    for svc, district, register in services():
        t0 = time.time()
        try:
            rows, total = read_all(svc, key)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as ex:
            not_checked.append(f"{svc}: {ex}")
            continue
        bad = check_list(rows, totals.get(svc), DISTRICTS[district][1])
        if bad:
            not_checked.append(f"{svc}: {bad}")
            continue
        # A register never read before (a district just added) starts with
        # the first-run window, so its archive reaches as far back as the others'.
        floor = late if svc in totals else first
        totals[svc] = len(rows)
        new_here, closed_here, unknown_here = merge(licences, rows, district, register,
                                                    today.isoformat(), floor)
        added += new_here
        closed += closed_here
        unknown_types |= unknown_here
        log(f"{svc} {len(rows)} rows, {new_here} new, {time.time() - t0:.0f}s")

    for e in licences.values():
        e["excluded"] = reexclude(e)
    listed = [e for e in licences.values() if not e["excluded"]]
    log(f"tracked {len(licences)}, listed {len(listed)}; "
        f"this run added {added}, closed {closed}")
    rc = 0
    if unknown_types:
        log(f"types not in the table (kept in Korean): {sorted(unknown_types)}")
        rc = 1
    if dry:
        log("dry run: nothing written")
    else:
        unpinned = sum("lat" not in e for e in listed)
        log(f"pinned {len(listed) - unpinned} of {len(listed)} from the register's own X and Y")
        state["updated"] = dt.datetime.now(SEOUL).isoformat(timespec="minutes")
        state["newest_licence"] = max((e["licensed"] for e in licences.values()), default=None)
        write_json(STATE, state)
    for n in not_checked:
        log(f"NOT CHECKED {n}")
    return 2 if not_checked else rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
