"""Offline replay of exported morning features, without broker credentials or writes."""
import argparse
import csv
from datetime import datetime
from decimal import Decimal
from itertools import groupby
from io import TextIOWrapper
from pathlib import Path
from zipfile import ZipFile

from money_mintter.core.panel import Observation
from money_mintter.strategy.morning import NY, ranked_signals, reference_slots

# Historical exclusions only. These names remain in the archived breadth calculation.
EXCLUDED = frozenset("GLDM IAU PSQ QID QLD RWM SDS SH SLV SPXU SSO SQQQ UPRO TQQQ".split())


def exported(day, row):
    return Observation(row["stock"], datetime.strptime(day+row["ET"].zfill(4), "%Y-%m-%d%H%M").replace(tzinfo=NY),
                       int(row["direction"]), float(row["lead15"]), float(row["lead5"]),
                       float(row["range15"]), float(row["VWAPdist"]),
                       float(row["SPY15"]) if row["SPY15"] else None,
                       float(row["proxy15"]) if row["proxy15"] else None,
                       float(row["breadth"]), 1 <= int(row["price_band"]) <= 4)


def replay(directory):
    days, selected, count = set(), [], 0
    files = sorted(Path(directory).glob("MM-Dec26-*.zip"))
    if len(files) != 5:
        raise ValueError("Expected all five pilot archives")
    for path in files:
        with ZipFile(path) as archive:
            for name in archive.namelist():
                if not name.startswith("2026-12-") or not name.endswith(".csv"):
                    continue
                day = name[:-4]
                if day in days:
                    raise ValueError("Duplicate day")
                days.add(day)
                with TextIOWrapper(archive.open(name), encoding="utf-8-sig") as f:
                    rows = [r for r in csv.DictReader(f) if r["cohort"] == "core" and int(r["ET"]) < 1200]
                seen, busy = set(), {}
                for _, sample in groupby(sorted(rows, key=lambda r:int(r["ET"])), key=lambda r:r["ET"]):
                    data = list(sample)
                    signals = ranked_signals([exported(day, r) for r in data], seen,
                                             excluded=EXCLUDED, reference=True)
                    count += len(signals)
                    # Do not expose outcomes to selection, even for missing paths.
                    picked = list(reference_slots(signals, busy))
                    actual = {r["stock"]:r for r in data}
                    for item in picked:
                        outcome = actual[item.symbol][f"fwd{item.horizon}"]
                        result = Decimal(outcome)*item.sign if outcome else None
                        selected.append((item, result))
    if len(days) != 22:
        raise ValueError("Incomplete pilot")
    return count, selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    count, selected = replay(parser.parse_args().directory)
    marked = [r for s,r in selected if r is not None]
    print(f"Eligible {count}, selected {len(selected)}, observed {len(marked)}, unknown {len(selected)-len(marked)}")
    print(f"Correct at horizon {sum(r>0 for r in marked)}, above 10 bp {sum(r>10 for r in marked)}")


if __name__ == "__main__":
    main()
