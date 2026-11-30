"""Rebuild Case B cleaned tables and AR / DSO outputs from the supplied raw CSVs.

Run from the repository root with: python submission_Mayank_Mittal_caseb/code/build_caseb.py
Uses only Python's standard library. Raw source files are never edited.
"""
from __future__ import annotations
import calendar
import csv
import json
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, getcontext
from pathlib import Path

getcontext().prec = 28
REPO = Path(__file__).resolve().parents[2]
INPUT = REPO / "input_data"
OUTPUT = Path(__file__).resolve().parents[1] / "output"
AS_OF = date(2026, 6, 30)
DAY_FIRST_COMPANIES = {"GB01", "IN01"}
ZERO = Decimal("0")
CENT = Decimal("0.01")


def read_csv(name: str) -> list[dict[str, str]]:
    with (INPUT / f"{name}.csv").open("r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        return
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        for row in rows:
            writer.writerow({k: serial(v) for k, v in row.items()})


def serial(value):
    if isinstance(value, Decimal):
        return format(value.quantize(CENT), "f")
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if value is None:
        return ""
    return value


def parse_amount(value: str, field: str) -> Decimal:
    try:
        return Decimal(value.strip().replace(",", ""))
    except (InvalidOperation, AttributeError):
        raise ValueError(f"invalid {field}: {value!r}")


def parse_date(value: str, company_code: str) -> date | None:
    value = (value or "").strip()
    if not value:
        return None
    if "-" in value:
        return date.fromisoformat(value)
    parts = [int(part) for part in value.split("/")]
    if len(parts) != 3:
        raise ValueError(f"unrecognized date {value!r}")
    a, b, year = parts
    month, day = (b, a) if company_code in DAY_FIRST_COMPANIES else (a, b)
    return date(year, month, day)


def month_start(d: date) -> date:
    return date(d.year, d.month, 1)


def add_months(d: date, offset: int) -> date:
    idx = d.year * 12 + d.month - 1 + offset
    return date(idx // 12, idx % 12 + 1, 1)


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def money(value: Decimal) -> Decimal:
    return value.quantize(CENT)


def distinct_exact(rows: list[dict[str, str]]) -> tuple[list[dict[str, str]], int]:
    kept, seen = [], set()
    for row in rows:
        key = tuple(row.items())
        if key in seen:
            continue
        seen.add(key)
        kept.append(row)
    return kept, len(rows) - len(kept)


def add_quality(log, issue, rows, action, reason, amount=None):
    log.append({"issue": issue, "rows_or_amount_affected": rows,
                "decision": action, "reason_or_assumption": reason,
                "usd_amount_affected": amount})


def main() -> None:
    OUTPUT.mkdir(parents=True, exist_ok=True)
    raw = {name: read_csv(name) for name in
           ("ar_invoices", "cash_receipts", "customer_master", "company_codes", "fx_rates")}
    quality: list[dict] = []
    audit: list[dict] = []

    customer_master_clean = []
    for row in raw["customer_master"]:
        cleaned = {key: value.strip() for key, value in row.items()}
        cleaned["credit_limit_usd"] = parse_amount(cleaned["credit_limit_usd"], "credit_limit_usd")
        customer_master_clean.append(cleaned)
    company_codes_clean = [
        {key: value.strip() for key, value in row.items()}
        for row in raw["company_codes"]
    ]

    invoices_raw, receipts_raw = raw["ar_invoices"], raw["cash_receipts"]
    invoices_src, duplicate_invoice_rows = distinct_exact(invoices_raw)
    receipts_src, duplicate_receipt_rows = distinct_exact(receipts_raw)
    add_quality(quality, "ar_invoices: exact duplicate rows", duplicate_invoice_rows,
                "Reject duplicate copies", "Exact full-row duplicates would double-count billing.")
    add_quality(quality, "cash_receipts: exact duplicate rows", duplicate_receipt_rows,
                "Reject duplicate copies", "Exact full-row duplicates would double-count cash.")

    customer_by_id = {r["customer_id"]: r for r in customer_master_clean}
    company_by_code = {r["company_code"]: r for r in company_codes_clean}
    for table, records, rejected in (("ar_invoices", invoices_raw, duplicate_invoice_rows),
                                     ("cash_receipts", receipts_raw, duplicate_receipt_rows),
                                     ("customer_master", raw["customer_master"], 0),
                                     ("company_codes", raw["company_codes"], 0),
                                     ("fx_rates", raw["fx_rates"], 0)):
        audit.append({"source_table": table, "rows_in": len(records),
                      "rows_loaded": len(records) - rejected, "rows_rejected": rejected,
                      "check": "PASS" if len(records) == len(records) - rejected + rejected else "FAIL"})

    # Parse raw FX keys, average the two conflicting EUR March observations,
    # reverse only the clearly misoriented INR April value, and interpolate May BRL.
    fx_groups = defaultdict(list)
    for row in raw["fx_rates"]:
        key = (row["rate_month"].strip(), row["from_currency"].strip().upper(),
               row["to_currency"].strip().upper())
        fx_groups[key].append(parse_amount(row["avg_rate"], "avg_rate"))
    fx_rates: dict[tuple[str, str], Decimal] = {}
    fx_rows = []
    for (period, source, target), values in sorted(fx_groups.items()):
        value = sum(values, ZERO) / Decimal(len(values))
        status = "Source rate"
        if len(values) > 1:
            status = "Average of conflicting source rows"
        if source == "INR" and value > Decimal("1"):
            value = Decimal("1") / value
            status = "Reversed source rate; reciprocal used"
        fx_rates[(period, source)] = value
        fx_rows.append({"rate_month": period, "from_currency": source,
                        "to_currency": target, "effective_avg_rate": value,
                        "source_rows": len(values), "rate_status": status})
    if ("2026-05", "BRL") not in fx_rates:
        fx_rates[("2026-05", "BRL")] = (fx_rates[("2026-04", "BRL")] +
                                          fx_rates[("2026-06", "BRL")]) / Decimal("2")
        fx_rows.append({"rate_month": "2026-05", "from_currency": "BRL", "to_currency": "USD",
                        "effective_avg_rate": fx_rates[("2026-05", "BRL")], "source_rows": 0,
                        "rate_status": "Interpolated from April and June"})
    fx_rows.sort(key=lambda r: (r["rate_month"], r["from_currency"]))
    duplicate_fx = [(k, vals) for k, vals in fx_groups.items() if len(vals) > 1]
    if duplicate_fx:
        k, vals = duplicate_fx[0]
        add_quality(quality, f"fx_rates: duplicate {k[1]} rate for {k[0]}", len(vals),
                    "Keep and average", "No source record identifies the correct value; arithmetic mean is a transparent estimate.")
    add_quality(quality, "fx_rates: missing BRL rate for 2026-05", 1,
                "Estimate and flag", "Interpolate the monthly average using April and June BRL rates.")
    reversed_rows = [r for r in fx_rows if r["rate_status"] == "Reversed source rate; reciprocal used"]
    for row in reversed_rows:
        add_quality(quality, f"fx_rates: reversed {row['from_currency']} rate for {row['rate_month']}", 1,
                    "Fix and flag", "The source value is local currency per USD; reciprocal converts local currency to USD.")

    invoice_rejects = []
    clean_invoices = []
    for row in invoices_src:
        try:
            code = row["company_code"].strip()
            inv_date = parse_date(row["invoice_date"], code)
            if inv_date is None:
                raise ValueError("missing invoice_date")
            amount = parse_amount(row["invoice_amount"], "invoice_amount")
            due = parse_date(row.get("due_date", ""), code)
        except Exception as exc:
            invoice_rejects.append((row, str(exc)))
            continue
        cust_id = row["customer_id"].strip()
        term_text = customer_by_id.get(cust_id, {}).get("payment_terms", "").strip().upper()
        days = int(term_text[2:]) if term_text.startswith("NT") and term_text[2:].isdigit() else None
        clean_invoices.append({"invoice_no": row["invoice_no"].strip(), "company_code": code,
            "customer_id": cust_id, "invoice_date": inv_date, "due_date": due,
            "currency": row["currency"].strip().upper(), "amount_local": amount,
            "doc_type": row["doc_type"].strip().upper(), "sales_order": row["sales_order"].strip(),
            "payment_terms": term_text, "term_days": days,
            "country": customer_by_id.get(cust_id, {}).get("country", "Unknown / unmatched customer") or "Unknown / unmatched customer",
            "issuer_region": company_by_code.get(code, {}).get("region", "Unknown")})
    # Unique-key conflicts are unsafe to select arbitrarily; reject all conflicting copies.
    by_invoice = defaultdict(list)
    for row in clean_invoices:
        by_invoice[row["invoice_no"]].append(row)
    conflicts = {key for key, rows in by_invoice.items() if len(rows) > 1}
    if conflicts:
        for key in conflicts:
            invoice_rejects.extend((r, "conflicting duplicate invoice_no") for r in by_invoice[key])
        clean_invoices = [r for r in clean_invoices if r["invoice_no"] not in conflicts]

    due_missing_raw = sum(1 for r in invoices_raw if not r.get("due_date", "").strip())
    due_missing_distinct = sum(1 for r in invoices_src if not r.get("due_date", "").strip())
    inferred_terms = inferred_history = 0
    intervals = defaultdict(list)
    for r in clean_invoices:
        if r["due_date"]:
            intervals[r["customer_id"]].append((r["due_date"] - r["invoice_date"]).days)
    for r in clean_invoices:
        if r["due_date"] is None and r["term_days"] is not None:
            r["due_date"] = r["invoice_date"] + timedelta(days=r["term_days"])
            r["due_date_status"] = "Imputed from customer payment terms"
            inferred_terms += 1
        elif r["due_date"] is None:
            plausible = [n for n in intervals.get(r["customer_id"], []) if 1 <= n <= 180]
            if plausible:
                mode_days = Counter(plausible).most_common(1)[0][0]
                r["due_date"] = r["invoice_date"] + timedelta(days=mode_days)
                r["due_date_status"] = f"Imputed from customer modal interval ({mode_days} days)"
                inferred_history += 1
            else:
                r["due_date_status"] = "Unavailable"
        else:
            r["due_date_status"] = "Source due date"
    if due_missing_raw:
        add_quality(quality, "ar_invoices: missing due_date", f"{due_missing_raw} raw rows; {due_missing_distinct} distinct rows",
                    "Impute and flag", f"{inferred_terms} due dates derived from NT terms; {inferred_history} from each customer's modal historical due interval.")
    missing_terms = sum(1 for r in raw["customer_master"] if not r.get("payment_terms", "").strip())
    if missing_terms:
        add_quality(quality, "customer_master: missing payment_terms", missing_terms,
                    "Flag; infer only where needed", "Three missing due dates required customer-history inference; other missing terms do not change existing due dates.")
    for row in invoice_rejects:
        pass
    if invoice_rejects:
        add_quality(quality, "ar_invoices: unusable records", len(invoice_rejects), "Reject and record",
                    "A missing/invalid invoice date or amount prevents calculation.")

    invoice_by_no = {r["invoice_no"]: r for r in clean_invoices}
    for r in clean_invoices:
        period = month_key(r["invoice_date"])
        key = (period, r["currency"])
        if key not in fx_rates:
            raise ValueError(f"No effective FX rate for invoice {r['invoice_no']} ({key})")
        r["fx_rate"] = fx_rates[key]
        r["amount_usd"] = r["amount_local"] * r["fx_rate"]
        r["applied_cash_usd_as_of_2026_06_30"] = ZERO
    unknown_customer = [r for r in clean_invoices if r["country"] == "Unknown / unmatched customer"]
    if unknown_customer:
        add_quality(quality, "ar_invoices: customer_id missing from customer_master", len(unknown_customer),
                    "Keep; flag as unknown country", "Amounts remain in company totals and aging so totals reconcile; geography is unavailable.",
                    money(sum((r["amount_usd"] for r in unknown_customer), ZERO)))

    # Clean receipts. Explicit invoice_no is the allocation key. A payer mismatch is
    # flagged but does not override an otherwise valid, exact invoice reference.
    receipt_rejects = []
    clean_receipts = []
    for row in receipts_src:
        try:
            code = row["company_code"].strip()
            rec_date = parse_date(row["receipt_date"], code)
            if rec_date is None:
                raise ValueError("missing receipt_date")
            amount = parse_amount(row["amount_received"], "amount_received")
        except Exception as exc:
            receipt_rejects.append((row, str(exc)))
            continue
        app_no = row.get("applied_invoice_no", "").strip()
        target = invoice_by_no.get(app_no) if app_no else None
        if not app_no:
            status = "Unapplied"
        elif target is None:
            status = "Unresolved invoice reference"
        elif target["customer_id"] != row["customer_id"].strip():
            status = "Applied by invoice reference; customer mismatch"
        else:
            status = "Applied"
        clean_receipts.append({"receipt_id": row["receipt_id"].strip(), "company_code": code,
            "customer_id": row["customer_id"].strip(), "receipt_date": rec_date,
            "amount_received": amount, "currency": row["currency"].strip().upper(),
            "applied_invoice_no": app_no, "application_status": status,
            "linked_customer_id": target["customer_id"] if target else "",
            "invoice_month": month_key(target["invoice_date"]) if target else "",
            "cash_usd_by_invoice_rate": amount * target["fx_rate"] if target else ZERO,
            "cash_usd_by_receipt_rate": ZERO})
        if target is None:
            r = clean_receipts[-1]
            key = (month_key(rec_date), r["currency"])
            if key in fx_rates:
                r["cash_usd_by_receipt_rate"] = amount * fx_rates[key]
    if receipt_rejects:
        add_quality(quality, "cash_receipts: unusable records", len(receipt_rejects), "Reject and record",
                    "A missing/invalid receipt date or amount prevents cutoff treatment.")
    unresolved = [r for r in clean_receipts if r["application_status"] == "Unresolved invoice reference"]
    if unresolved:
        add_quality(quality, "cash_receipts: applied_invoice_no not found", len(unresolved),
                    "Flag; do not apply", "No exact invoice match exists; report separately until the reference is corrected.",
                    money(sum((r["cash_usd_by_receipt_rate"] for r in unresolved), ZERO)))
    payer_mismatches = [r for r in clean_receipts if r["application_status"] == "Applied by invoice reference; customer mismatch"]
    if payer_mismatches:
        add_quality(quality, "cash_receipts: linked invoice belongs to a different customer_id", len(payer_mismatches),
                    "Apply by exact invoice number; flag", "The explicit invoice reference is unique and the company/currency agree; verify payer master data separately.",
                    money(sum((r["cash_usd_by_invoice_rate"] for r in payer_mismatches), ZERO)))
    lower_currency = sum(1 for row in receipts_src if row["currency"].strip() != row["currency"].strip().upper())
    if lower_currency:
        add_quality(quality, "cash_receipts: lower-case currency codes", lower_currency, "Normalize to upper case",
                    "Currency case is a formatting inconsistency, not a different currency.")
    bad_limits = [r for r in raw["customer_master"] if parse_amount(r["credit_limit_usd"], "credit_limit_usd") <= ZERO]
    if bad_limits:
        add_quality(quality, "customer_master: zero/negative credit limits", len(bad_limits), "Flag; exclude from KPI math",
                    "Credit limits are not part of the required DSO or aging formulas; validate before account-level hold decisions.")

    for receipt in clean_receipts:
        app_no = receipt["applied_invoice_no"]
        if app_no in invoice_by_no:
            invoice_by_no[app_no]["applied_cash_usd_as_of_2026_06_30"] += ZERO

    dso_rows = []
    for month_index in range(1, 7):
        month = date(2026, month_index, 1)
        end = date(2026, month_index, calendar.monthrange(2026, month_index)[1])
        trailing_start = add_months(month, -2)
        open_ar = sum((r["amount_usd"] for r in clean_invoices if r["invoice_date"] <= end), ZERO)
        applied = sum((r["cash_usd_by_invoice_rate"] for r in clean_receipts
                       if r["applied_invoice_no"] in invoice_by_no and r["receipt_date"] <= end), ZERO)
        open_ar -= applied
        sales = sum((r["amount_usd"] for r in clean_invoices
                     if trailing_start <= r["invoice_date"] <= end), ZERO)
        days = (end - trailing_start).days + 1
        dso = open_ar / sales * Decimal(days) if sales else None
        dso_rows.append({"month": month.strftime("%b-%y"), "month_key": month_key(month),
                         "open_ar_usd": money(open_ar), "trailing_3m_sales_usd": money(sales),
                         "calendar_days": days, "dso_days": dso.quantize(Decimal("0.01")) if dso is not None else None})

    # Aging at 30-Jun-2026 uses applied receipts received by the cutoff only.
    for r in clean_invoices:
        r["applied_cash_usd_as_of_2026_06_30"] = sum((c["cash_usd_by_invoice_rate"] for c in clean_receipts
            if c["applied_invoice_no"] == r["invoice_no"] and c["receipt_date"] <= AS_OF), ZERO)
        r["unpaid_usd_as_of_2026_06_30"] = r["amount_usd"] - r["applied_cash_usd_as_of_2026_06_30"]
        r["days_past_due"] = (AS_OF - r["due_date"]).days if r["due_date"] else None
        d = r["days_past_due"]
        if d is None:
            r["aging_bucket"] = "Due date unavailable"
        elif d <= 0:
            r["aging_bucket"] = "Current"
        elif d <= 30:
            r["aging_bucket"] = "1-30"
        elif d <= 60:
            r["aging_bucket"] = "31-60"
        elif d <= 90:
            r["aging_bucket"] = "61-90"
        else:
            r["aging_bucket"] = "90+"

    bucket_names = ["Current", "1-30", "31-60", "61-90", "90+", "Due date unavailable"]
    country_sums = defaultdict(lambda: {b: ZERO for b in bucket_names})
    for r in clean_invoices:
        if r["invoice_date"] <= AS_OF:
            country_sums[r["country"]][r["aging_bucket"]] += r["unpaid_usd_as_of_2026_06_30"]
    aging_rows = []
    for country in sorted(country_sums):
        vals = country_sums[country]
        past_due = sum((vals[b] for b in ("1-30", "31-60", "61-90", "90+")), ZERO)
        total = sum(vals.values(), ZERO)
        aging_rows.append({"country": country, **{f"{b.lower().replace('-', '_').replace(' ', '_')}_usd": money(vals[b]) for b in bucket_names},
                           "past_due_usd": money(past_due), "total_unpaid_usd": money(total),
                           "pct_past_due": (past_due / total if total else None)})
    totals = {b: sum((country_sums[c][b] for c in country_sums), ZERO) for b in bucket_names}
    total_ar = sum(totals.values(), ZERO)
    total_past = sum((totals[b] for b in ("1-30", "31-60", "61-90", "90+")), ZERO)
    aging_rows.append({"country": "Total", **{f"{b.lower().replace('-', '_').replace(' ', '_')}_usd": money(totals[b]) for b in bucket_names},
                       "past_due_usd": money(total_past), "total_unpaid_usd": money(total_ar),
                       "pct_past_due": total_past / total_ar if total_ar else None})

    unapplied = [r for r in clean_receipts if r["application_status"] == "Unapplied"]
    unapplied_usd = sum((r["amount_received"] * fx_rates[(month_key(r["receipt_date"]), r["currency"])] for r in unapplied), ZERO)
    unresolved_usd = sum((r["cash_usd_by_receipt_rate"] for r in unresolved), ZERO)
    june_dso = dso_rows[-1]["open_ar_usd"]
    if money(june_dso) != money(total_ar):
        raise AssertionError(f"June DSO open AR {june_dso} does not tie to aging total {total_ar}")
    if len({r["invoice_no"] for r in clean_invoices}) != len(clean_invoices):
        raise AssertionError("invoice_no is not unique after cleaning")
    if len({r["receipt_id"] for r in clean_receipts}) != len(clean_receipts):
        raise AssertionError("receipt_id is not unique after cleaning")

    audit = []
    for name, original, loaded, rejected in [
        ("ar_invoices", invoices_raw, clean_invoices, duplicate_invoice_rows + len(invoice_rejects)),
        ("cash_receipts", receipts_raw, clean_receipts, duplicate_receipt_rows + len(receipt_rejects)),
        ("customer_master", raw["customer_master"], customer_master_clean, 0),
        ("company_codes", raw["company_codes"], company_codes_clean, 0),
        ("fx_rates", raw["fx_rates"], raw["fx_rates"], 0)]:
        audit.append({"source_table": name, "rows_in": len(original), "rows_loaded": len(loaded),
                      "rows_rejected": rejected,
                      "check": "PASS" if len(original) == len(loaded) + rejected else "FAIL"})
    if any(r["check"] != "PASS" for r in audit):
        raise AssertionError("Source row-count reconciliation failed")

    invoice_output = []
    for r in clean_invoices:
        invoice_output.append({"invoice_no": r["invoice_no"], "company_code": r["company_code"],
            "issuer_region": r["issuer_region"], "customer_id": r["customer_id"], "country": r["country"],
            "invoice_date": r["invoice_date"], "due_date": r["due_date"], "due_date_status": r["due_date_status"],
            "currency": r["currency"], "amount_local": r["amount_local"], "doc_type": r["doc_type"],
            "sales_order": r["sales_order"], "fx_rate": r["fx_rate"], "amount_usd": r["amount_usd"],
            "applied_cash_usd_as_of_2026_06_30": r["applied_cash_usd_as_of_2026_06_30"],
            "unpaid_usd_as_of_2026_06_30": r["unpaid_usd_as_of_2026_06_30"],
            "days_past_due": r["days_past_due"], "aging_bucket": r["aging_bucket"]})
    receipt_output = [{"receipt_id": r["receipt_id"], "company_code": r["company_code"],
        "customer_id": r["customer_id"], "receipt_date": r["receipt_date"],
        "amount_received": r["amount_received"], "currency": r["currency"],
        "applied_invoice_no": r["applied_invoice_no"], "application_status": r["application_status"],
        "linked_customer_id": r["linked_customer_id"], "invoice_month": r["invoice_month"],
        "cash_usd_by_invoice_rate": r["cash_usd_by_invoice_rate"],
        "cash_usd_by_receipt_rate": r["cash_usd_by_receipt_rate"]} for r in clean_receipts]
    write_csv(OUTPUT / "ar_invoices_clean.csv", invoice_output)
    write_csv(OUTPUT / "cash_receipts_clean.csv", receipt_output)
    write_csv(OUTPUT / "customer_master_clean.csv", customer_master_clean)
    write_csv(OUTPUT / "company_codes_clean.csv", company_codes_clean)
    write_csv(OUTPUT / "fx_rates_clean.csv", fx_rows)
    write_csv(OUTPUT / "dso_by_month.csv", dso_rows)
    write_csv(OUTPUT / "ar_aging_by_country.csv", aging_rows)
    write_csv(OUTPUT / "data_quality_log.csv", quality)
    write_csv(OUTPUT / "etl_audit.csv", audit)
    write_csv(OUTPUT / "unapplied_cash.csv", [{"category": "Unapplied (blank invoice reference)", "receipts": len(unapplied), "usd_amount": money(unapplied_usd)},
             {"category": "Unresolved applied reference (not applied to AR)", "receipts": len(unresolved), "usd_amount": money(unresolved_usd)}])

    db_path = OUTPUT / "caseb_clean.db"
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    try:
        tables = {"ar_invoices_clean": invoice_output, "cash_receipts_clean": receipt_output,
                  "customer_master_clean": customer_master_clean,
                  "company_codes_clean": company_codes_clean,
                  "fx_rates_clean": fx_rows, "dso_by_month": dso_rows,
                  "ar_aging_by_country": aging_rows, "data_quality_log": quality,
                  "etl_audit": audit}
        for table, rows in tables.items():
            if not rows:
                continue
            cols = list(rows[0].keys())
            numeric = {c for c in cols if c.endswith("_usd") or c in
                       {"amount_local", "credit_limit_usd", "fx_rate", "effective_avg_rate", "pct_past_due", "dso_days"}}
            schema = ", ".join(f'"{c}" ' + ("REAL" if c in numeric else "TEXT") for c in cols)
            conn.execute(f'CREATE TABLE "{table}" ({schema})')
            marks = ",".join("?" for _ in cols)
            values = []
            for row in rows:
                vals = []
                for c in cols:
                    v = row.get(c)
                    if isinstance(v, Decimal) and c in numeric:
                        vals.append(float(v))
                    elif isinstance(v, (date, datetime)):
                        vals.append(v.isoformat())
                    elif isinstance(v, Decimal):
                        vals.append(str(v))
                    else:
                        vals.append(v)
                values.append(tuple(vals))
            conn.executemany(f'INSERT INTO "{table}" VALUES ({marks})', values)
        conn.commit()
    finally:
        conn.close()

    total_row = aging_rows[-1]
    manifest = {"as_of": AS_OF.isoformat(), "dso": [{k: serial(v) for k, v in r.items()} for r in dso_rows],
        "aging": [{k: serial(v) for k, v in r.items()} for r in aging_rows],
        "quality": quality, "audit": audit,
        "metrics": {"june_open_ar_usd": serial(june_dso), "overall_past_due_usd": serial(total_past),
            "overall_pct_past_due": serial(total_past / total_ar), "india": next(r for r in aging_rows if r["country"] == "IN"),
            "uk": next(r for r in aging_rows if r["country"] == "GB"),
            "india_uk_past_due_usd": serial(next(r for r in aging_rows if r["country"] == "IN")["past_due_usd"] + next(r for r in aging_rows if r["country"] == "GB")["past_due_usd"]),
            "unapplied_cash_usd": serial(money(unapplied_usd)), "unresolved_cash_usd": serial(money(unresolved_usd))},
        "counts": {"invoices": len(invoices_raw), "invoices_loaded": len(clean_invoices),
                   "invoice_duplicate_rows": duplicate_invoice_rows, "receipts": len(receipts_raw),
                   "receipts_loaded": len(clean_receipts), "receipt_duplicate_rows": duplicate_receipt_rows,
                   "customers": len(raw["customer_master"]), "companies": len(raw["company_codes"]),
                   "fx_rows": len(raw["fx_rates"]), "unapplied_receipts": len(unapplied),
                   "unresolved_refs": len(unresolved), "customer_mismatches": len(payer_mismatches),
                   "unknown_customer_invoices": len(unknown_customer), "missing_due_raw": due_missing_raw,
                   "missing_due_imputed_terms": inferred_terms, "missing_due_imputed_history": inferred_history}}
    with (OUTPUT / "caseb_results.json").open("w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, default=str)
    print(f"ETL complete. Invoice rows: {len(invoices_raw)} -> {len(clean_invoices)} loaded, {duplicate_invoice_rows + len(invoice_rejects)} rejected.")
    print(f"Receipt rows: {len(receipts_raw)} -> {len(clean_receipts)} loaded, {duplicate_receipt_rows + len(receipt_rejects)} rejected.")
    print(f"June 2026 open AR: USD {money(june_dso):,.2f}; aging total ties: PASS.")
    print(f"February DSO: {dso_rows[1]['dso_days']} days; June DSO: {dso_rows[-1]['dso_days']} days.")
    print(f"Outputs: {OUTPUT}")

if __name__ == "__main__":
    main()



