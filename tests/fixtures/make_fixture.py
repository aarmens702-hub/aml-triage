"""Generate a tiny synthetic IBM-AML-format fixture (deterministic).

Writes tests/fixtures/mini_Trans.csv and tests/fixtures/mini_Patterns.txt in the same format as
HI-Small_Trans.csv / HI-Small_Patterns.txt: duplicate "Account" header, bank codes with leading
zeros, hex account ids, unsorted timestamps, CRLF patterns file with BEGIN/END blocks. Some
laundering rows belong to no pattern, as in the real data.

Run: uv run python tests/fixtures/make_fixture.py
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).parent
HEADER = (
    "Timestamp,From Bank,Account,To Bank,Account,Amount Received,Receiving Currency,"
    "Amount Paid,Payment Currency,Payment Format,Is Laundering"
)
RATES = {"US Dollar": 1.0, "Euro": 1.1, "Yuan": 0.14, "UK Pound": 1.3}
START = datetime(2022, 9, 1)


def make(seed: int = 7, n_days: int = 10, normal_per_day: int = 45):
    rng = random.Random(seed)
    banks = ["010", "001", "03208", "0211050", "020", "012"]
    accounts = []
    for _ in range(120):
        accounts.append((rng.choice(banks), f"80{rng.getrandbits(28):07X}"))
    accounts = list(dict.fromkeys(accounts))

    def tx(day, minute, a, b, amt, cur_paid="US Dollar", cur_recv=None, fmt="Cheque", lab=0):
        cur_recv = cur_recv or cur_paid
        recv = amt * RATES[cur_paid] / RATES[cur_recv]
        ts = START + timedelta(days=day, minutes=minute)
        return {
            "ts": ts,
            "row": [
                ts.strftime("%Y/%m/%d %H:%M"),
                a[0],
                a[1],
                b[0],
                b[1],
                f"{recv:.2f}",
                cur_recv,
                f"{amt:.2f}",
                cur_paid,
                fmt,
                str(lab),
            ],
        }

    rows, attempts = [], []
    normal_accts = accounts[:90]
    bad_accts = accounts[90:]
    for day in range(n_days):
        for _ in range(normal_per_day):
            a = rng.choice(normal_accts)
            kind = rng.random()
            minute = rng.randrange(0, 24 * 60)
            if kind < 0.25:  # reinvestment self-loop
                rows.append(tx(day, minute, a, a, rng.uniform(5, 2000), fmt="Reinvestment"))
            else:
                b = rng.choice(normal_accts)
                cur = rng.choice(["US Dollar", "US Dollar", "Euro"])
                cur_r = rng.choice([cur, cur, cur, "Yuan", "UK Pound", "US Dollar"])
                fmt = rng.choice(["Cheque", "Credit Card", "ACH", "Wire", "Cash"])
                # Some large legitimate ACH/Wire payments overlap laundering amounts.
                amt = rng.uniform(4000, 15000) if kind > 0.85 else rng.uniform(1, 3000)
                rows.append(tx(day, minute, a, b, amt, cur, cur_r, fmt))
        # Recurring same-amount payments (rent / salary style), legitimate.
        for k in range(3):
            rows.append(
                tx(day, 9 * 60 + k, normal_accts[k], normal_accts[k + 10], 1250.0 + k, fmt="ACH")
            )
        # One laundering attempt per day, rotating typologies.
        typ = ["FAN-OUT", "CYCLE", "FAN-IN", "SCATTER-GATHER"][day % 4]
        hub = bad_accts[day % len(bad_accts)]
        others = rng.sample([x for x in bad_accts + normal_accts[:20] if x != hub], 6)
        base = rng.randrange(0, 12 * 60)
        att = []
        if typ == "FAN-OUT":
            for k, o in enumerate(others[:5]):
                att.append(
                    tx(day, base + 40 * k, hub, o, rng.uniform(3000, 9900), fmt="ACH", lab=1)
                )
            detail = "Max 5-degree Fan-Out"
        elif typ == "FAN-IN":
            for k, o in enumerate(others[:5]):
                att.append(
                    tx(day, base + 40 * k, o, hub, rng.uniform(8000, 9900), fmt="ACH", lab=1)
                )
            detail = "Max 5-degree Fan-In"
        elif typ == "CYCLE":
            ring = [hub] + others[: 2 if day % 8 == 1 else 3]
            for k in range(len(ring)):
                att.append(
                    tx(
                        day,
                        base + 60 * k,
                        ring[k],
                        ring[(k + 1) % len(ring)],
                        rng.uniform(9000, 12000),
                        "Euro",
                        fmt="ACH",
                        lab=1,
                    )
                )
            detail = f"Max {len(ring)} hops"
        else:
            mids = others[:3]
            sink = others[3]
            for k, m in enumerate(mids):
                att.append(
                    tx(day, base + 30 * k, hub, m, rng.uniform(7000, 9000), fmt="Wire", lab=1)
                )
            for k, m in enumerate(mids):
                att.append(
                    tx(
                        day,
                        base + 200 + 30 * k,
                        m,
                        sink,
                        rng.uniform(6500, 8500),
                        fmt="Wire",
                        lab=1,
                    )
                )
            detail = None
        attempts.append((typ, detail, att))
        rows.extend(att)
        # Laundering that follows no listed pattern.
        a, b = rng.sample(bad_accts, 2)
        rows.append(
            tx(day, rng.randrange(0, 24 * 60), a, b, rng.uniform(5000, 20000), fmt="ACH", lab=1)
        )

    rng.shuffle(rows)  # the real file is not time-sorted
    return rows, attempts


def write(out_dir: Path = HERE) -> tuple[Path, Path]:
    rows, attempts = make()
    trans = out_dir / "mini_Trans.csv"
    pats = out_dir / "mini_Patterns.txt"
    trans.write_text(HEADER + "\n" + "\n".join(",".join(r["row"]) for r in rows) + "\n")
    lines = []
    for typ, detail, att in attempts:
        lines.append(f"BEGIN LAUNDERING ATTEMPT - {typ}" + (f":  {detail}" if detail else ""))
        lines += [",".join(r["row"]) for r in sorted(att, key=lambda r: r["ts"])]
        lines.append(f"END LAUNDERING ATTEMPT - {typ}")
        lines.append("")
    pats.write_bytes(("\r\n".join(lines) + "\r\n").encode())
    return trans, pats


if __name__ == "__main__":
    for p in write():
        print("wrote", p)
