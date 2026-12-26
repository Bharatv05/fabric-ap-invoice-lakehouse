"""
generate.py - fake Accounts Payable data for the Fabric AP Invoice Lakehouse.

Each run writes one dated folder:
    data/sample/2026-12-23/vendors.csv          full vendor snapshot (for SCD2)
    data/sample/2026-12-23/purchase_orders.csv  new POs
    data/sample/2026-12-23/grn.csv              new goods receipts
    data/sample/2026-12-23/invoices.csv         new invoices + status updates of older ones
    data/sample/2026-12-23/_manifest.json       counts, vendor changes, planted bad rows

The clean "truth" is kept in data_generator/state.json, so bad rows planted
in today's files never leak into tomorrow's data.

Usage:
    python generate.py                      # run for today
    python generate.py --date 2026-12-24    # run for a later day
    python generate.py --reset              # forget state and start over
"""
import argparse
import csv
import json
import random
from datetime import date, timedelta
from pathlib import Path

from faker import Faker

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
OUT_ROOT = HERE.parent / "data" / "sample"

PAYMENT_TERMS = [15, 30, 45, 60]                          # net days
STATE_CODES = ["27", "29", "33", "07", "24", "36", "09"]  # GST state codes
VENDOR_KINDS = ["Traders", "Supplies", "Industries", "Enterprises", "Technologies"]
ITEMS = [("Laptop", 55000), ("Office chair", 7500), ("Printer toner", 3200),
         ("Network switch", 18000), ("A4 paper ream", 280), ("Monitor", 12500),
         ("Server rack", 95000), ("Safety gloves", 150)]
OPEN_STATUSES = ("PENDING_APPROVAL", "APPROVED")

VENDOR_FIELDS = ["vendor_id", "vendor_name", "gstin", "city",
                 "payment_terms_days", "email", "updated_at"]
PO_FIELDS = ["po_number", "vendor_id", "po_date", "item", "quantity",
             "unit_price", "po_amount", "currency", "cost_centre"]
GRN_FIELDS = ["grn_id", "po_number", "grn_date", "qty_received"]
INVOICE_FIELDS = ["invoice_id", "po_number", "vendor_id", "invoice_date", "due_date",
                  "qty_billed", "amount", "currency", "status", "payment_date", "updated_at"]
COST_CENTRE = ["CC-IT", "CC-OPS", "CC-FIN", "CC-HR"]


# ---------------------------------------------------------------- state
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"last_run_date": None, "next_vendor_no": 1, "vendors": {}, "open_invoices": {}}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- vendors
def fake_gstin(rng, state_code):
    """15 chars: state code + PAN + '1Z' + check char. PAN starts with ZZX = obviously fake."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    pan = "ZZXC" + rng.choice(letters) + f"{rng.randint(0, 9999):04d}" + rng.choice(letters)
    return f"{state_code}{pan}1Z{rng.choice(letters + '0123456789')}"


def add_vendor(state, rng, fake, today):
    no = state["next_vendor_no"]
    state["next_vendor_no"] += 1
    surname, kind = fake.last_name(), rng.choice(VENDOR_KINDS)
    slug = "".join(c for c in surname + kind if c.isalnum()).lower()
    vendor = {
        "vendor_id": f"V{no:04d}",
        "vendor_name": f"{surname} {kind} Pvt Ltd",
        "gstin": fake_gstin(rng, rng.choice(STATE_CODES)),
        "city": fake.city(),
        "payment_terms_days": rng.choice(PAYMENT_TERMS),
        "email": f"accounts@{slug}.example",
        "updated_at": today,
    }
    state["vendors"][vendor["vendor_id"]] = vendor
    return vendor


def update_vendors(state, rng, fake, run_date, first_run, n_first):
    """First run: create vendors. Later runs: change ~5% of vendors (drives SCD2) + add a few."""
    today = run_date.isoformat()
    changes = []
    if first_run:
        for _ in range(n_first):
            add_vendor(state, rng, fake, today)
        return changes

    vendors = list(state["vendors"].values())
    for v in rng.sample(vendors, max(1, round(len(vendors) * 0.05))):
        field = rng.choice(["city", "payment_terms_days", "email"])
        old = v[field]
        if field == "city":
            new = old
            while new == old:
                new = fake.city()
        elif field == "payment_terms_days":
            new = rng.choice([t for t in PAYMENT_TERMS if t != old])
        else:
            prefix, domain = old.split("@")
            new = rng.choice([p for p in ["accounts", "ap", "finance", "billing"] if p != prefix]) + "@" + domain
        v[field] = new
        v["updated_at"] = today
        changes.append({"vendor_id": v["vendor_id"], "field": field, "old": old, "new": new})

    for _ in range(rng.randint(0, 2)):
        v = add_vendor(state, rng, fake, today)
        changes.append({"vendor_id": v["vendor_id"], "field": "NEW_VENDOR", "old": None, "new": v["vendor_name"]})
    return changes


# ---------------------------------------------------------------- invoices: status
def initial_status(rng, age_days):
    """Older invoices are more likely to be paid."""
    if age_days < 3:
        return "PENDING_APPROVAL"
    if age_days < 20:
        weights = [45, 40, 8, 7]
    elif age_days < 60:
        weights = [10, 35, 10, 45]
    else:
        weights = [5, 20, 10, 65]
    return rng.choices(["PENDING_APPROVAL", "APPROVED", "REJECTED", "PAID"], weights)[0]


def progress_open_invoices(state, rng, run_date):
    """Move open invoices from earlier runs forward. Changed rows are re-sent (drives MERGE)."""
    today = run_date.isoformat()
    updates = []
    for inv_id, inv in list(state["open_invoices"].items()):
        r = rng.random()
        new_status = None
        if inv["status"] == "PENDING_APPROVAL":
            if r < 0.08:
                new_status = "REJECTED"
            elif r < 0.50:
                new_status = "APPROVED"
        elif inv["status"] == "APPROVED" and r < 0.35:
            new_status = "PAID"

        if new_status:
            inv = dict(inv, status=new_status, updated_at=today)
            if new_status == "PAID":
                inv["payment_date"] = today
            updates.append(inv)
            if new_status in OPEN_STATUSES:
                state["open_invoices"][inv_id] = inv
            else:
                del state["open_invoices"][inv_id]
    return updates


# ---------------------------------------------------------------- POs, GRNs, invoices
def make_transactions(state, rng, run_date, n_pos, window, exceptions):
    """PO -> (maybe) GRN -> (maybe) invoice. Plants real 3-way-match business exceptions."""
    today, stamp = run_date.isoformat(), run_date.strftime("%Y%m%d")
    vendors = list(state["vendors"].values())
    pos, grns, invoices = [], [], []

    for i in range(1, n_pos + 1):
        vendor = rng.choice(vendors)
        item, base_price = rng.choice(ITEMS)
        qty = rng.randint(1, 50)
        price = round(base_price * rng.uniform(0.9, 1.1), 2)
        po_date = run_date - timedelta(days=rng.randint(*window))
        po = {"po_number": f"PO-{stamp}-{i:04d}", "vendor_id": vendor["vendor_id"],
              "po_date": po_date.isoformat(), "item": item, "quantity": qty,
              "unit_price": price, "po_amount": round(qty * price, 2), "currency": "INR", "cost_centre":rng.choice(COST_CENTRE)}
        pos.append(po)

        grn_date = po_date + timedelta(days=rng.randint(2, 10))
        if grn_date > run_date:
            continue                                   # goods not delivered yet
        invoice_date = grn_date + timedelta(days=rng.randint(0, 7))
        invoiced = invoice_date <= run_date

        # --- GRN (sometimes missing on purpose, sometimes short)
        if invoiced and rng.random() < 0.05:
            exceptions.append({"type": "invoice_without_grn", "po_number": po["po_number"]})
        else:
            received = qty
            if qty >= 2 and rng.random() < 0.08:
                received = qty - rng.randint(1, max(1, qty // 3))
                exceptions.append({"type": "short_delivery", "po_number": po["po_number"],
                                   "ordered": qty, "received": received})
            grns.append({"grn_id": f"GRN-{stamp}-{i:04d}", "po_number": po["po_number"],
                         "grn_date": grn_date.isoformat(), "qty_received": received})

        if not invoiced:
            continue                                   # vendor hasn't billed yet

        # --- invoice (sometimes over-billed)
        amount = po["po_amount"]
        if rng.random() < 0.07:
            amount = round(amount * rng.uniform(1.05, 1.25), 2)
            exceptions.append({"type": "price_variance", "po_number": po["po_number"],
                               "po_amount": po["po_amount"], "invoice_amount": amount})

        terms = vendor["payment_terms_days"]
        status = initial_status(rng, (run_date - invoice_date).days)
        payment_date = None
        if status == "PAID":
            paid_on = invoice_date + timedelta(days=rng.randint(5, terms + 25))
            payment_date = min(paid_on, run_date).isoformat()

        inv = {"invoice_id": f"INV-{stamp}-{i:04d}", "po_number": po["po_number"],
               "vendor_id": vendor["vendor_id"], "invoice_date": invoice_date.isoformat(),
               "due_date": (invoice_date + timedelta(days=terms)).isoformat(),
               "qty_billed": qty, "amount": amount, "currency": "INR",
               "status": status, "payment_date": payment_date, "updated_at": today}
        invoices.append(inv)
        if status in OPEN_STATUSES:
            state["open_invoices"][inv["invoice_id"]] = inv

    return pos, grns, invoices


# ---------------------------------------------------------------- dirty data
def bad_date(row, rng):
    d = row["invoice_date"]                            # 'YYYY-MM-DD'
    row["invoice_date"] = rng.choice([f"{d[8:10]}/{d[5:7]}/{d[:4]}",   # wrong format
                                      f"{d[:4]}-02-30",                # impossible date
                                      "not-a-date"])


def due_before_invoice(row, rng):
    inv = date.fromisoformat(row["invoice_date"])
    row["due_date"] = (inv - timedelta(days=rng.randint(1, 10))).isoformat()


VENDOR_ISSUES = [("duplicate_row", None),
                 ("missing_gstin", lambda r, rng: r.update(gstin=None)),
                 ("bad_gstin", lambda r, rng: r.update(gstin=r["gstin"][:-3]))]
PO_ISSUES = [("duplicate_row", None),
             ("missing_vendor_id", lambda r, rng: r.update(vendor_id=None)),
             ("zero_quantity", lambda r, rng: r.update(quantity=0))]
GRN_ISSUES = [("duplicate_row", None),
              ("orphan_po_number", lambda r, rng: r.update(po_number="PO-00000000-9999")),
              ("missing_qty_received", lambda r, rng: r.update(qty_received=None))]
INVOICE_ISSUES = [("duplicate_row", None),
                  ("bad_invoice_date", bad_date),
                  ("missing_due_date", lambda r, rng: r.update(due_date=None)),
                  ("due_before_invoice", due_before_invoice),
                  ("orphan_po_number", lambda r, rng: r.update(po_number="PO-00000000-9999")),
                  ("negative_amount", lambda r, rng: r.update(amount=-abs(r["amount"])))]


def inject(rows, file_name, key, issues, rng, rate, log):
    """Return a dirty COPY of rows. Each issue hits different rows. Every hit is logged."""
    rows = [dict(r) for r in rows]
    if not rows:
        return rows
    n = max(1, round(len(rows) * rate))
    candidates = list(range(len(rows)))
    rng.shuffle(candidates)
    extra = []
    for issue, mutate in issues:
        chosen, candidates = candidates[:n], candidates[n:]
        for i in chosen:
            if mutate is None:                         # duplicate_row
                extra.append(dict(rows[i]))
            else:
                mutate(rows[i], rng)
            log.append({"file": file_name, "issue": issue, "key": rows[i][key]})
    return rows + extra


# ---------------------------------------------------------------- output
def write_csv(path, rows, fields):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: "" if r.get(k) is None else r.get(k) for k in fields})


def parse_args():
    p = argparse.ArgumentParser(description="Generate fake AP data.")
    p.add_argument("--date", help="run date YYYY-MM-DD (default: today)")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--vendors", type=int, default=40, help="vendors on first run")
    p.add_argument("--first-pos", type=int, default=300, help="POs on first run (history)")
    p.add_argument("--daily-pos", type=int, default=40, help="POs on later runs")
    p.add_argument("--dirty-rate", type=float, default=0.02, help="share of rows per bad-data issue")
    p.add_argument("--reset", action="store_true", help="delete state.json and start over")
    return p.parse_args()


def main():
    args = parse_args()
    run_date = date.fromisoformat(args.date) if args.date else date.today()

    if args.reset and STATE_FILE.exists():
        STATE_FILE.unlink()
    state = load_state()
    if state["last_run_date"] and run_date <= date.fromisoformat(state["last_run_date"]):
        raise SystemExit(f"Last run was {state['last_run_date']}. Use a later --date, or --reset.")
    first_run = state["last_run_date"] is None

    rng = random.Random(f"{args.seed}-{run_date}")     # same seed + date = same data
    fake = Faker("en_IN")
    fake.seed_instance(rng.randint(0, 10**9))

    vendor_changes = update_vendors(state, rng, fake, run_date, first_run, args.vendors)
    invoice_updates = progress_open_invoices(state, rng, run_date)
    exceptions = []
    window = (5, 120) if first_run else (3, 25)        # days back for PO dates
    n_pos = args.first_pos if first_run else args.daily_pos
    pos, grns, new_invoices = make_transactions(state, rng, run_date, n_pos, window, exceptions)

    dq_log = []
    vendors_out = inject(list(state["vendors"].values()), "vendors", "vendor_id",
                         VENDOR_ISSUES, rng, args.dirty_rate, dq_log)
    pos_out = inject(pos, "purchase_orders", "po_number", PO_ISSUES, rng, args.dirty_rate, dq_log)
    grns_out = inject(grns, "grn", "grn_id", GRN_ISSUES, rng, args.dirty_rate, dq_log)
    invoices_out = inject(new_invoices + invoice_updates, "invoices", "invoice_id",
                          INVOICE_ISSUES, rng, args.dirty_rate, dq_log)

    out_dir = OUT_ROOT / run_date.isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    write_csv(out_dir / "vendors.csv", vendors_out, VENDOR_FIELDS)
    write_csv(out_dir / "purchase_orders.csv", pos_out, PO_FIELDS)
    write_csv(out_dir / "grn.csv", grns_out, GRN_FIELDS)
    write_csv(out_dir / "invoices.csv", invoices_out, INVOICE_FIELDS)

    counts = {"vendors": len(vendors_out), "purchase_orders": len(pos_out), "grn": len(grns_out),
              "invoices": len(invoices_out), "invoice_status_updates": len(invoice_updates)}
    manifest = {"run_date": run_date.isoformat(), "first_run": first_run, "row_counts": counts,
                "vendor_changes": vendor_changes, "business_exceptions": exceptions,
                "data_quality_issues": dq_log}
    (out_dir / "_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    state["last_run_date"] = run_date.isoformat()
    save_state(state)

    print(f"Wrote {out_dir}")
    for name, n in counts.items():
        print(f"  {name:<24}{n}")
    print(f"  vendor changes          {len(vendor_changes)}")
    print(f"  business exceptions     {len(exceptions)}")
    print(f"  planted bad rows        {len(dq_log)}")


if __name__ == "__main__":
    main()