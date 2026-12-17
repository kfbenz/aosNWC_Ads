# Copyright 2026 Archdiocese of Seattle
# Author: Kevin F Benz
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Repeatable import from the Access CSV exports: `flask import-access`.

Each run replaces the accounts, the ads, and the audit log with the contents of
the two CSV files, in one transaction, and then applies the business-owner
answers in app/import_rules.py. If anything fails, nothing changes. The lookup
lists and the normalization map are not touched, because they hold work done in
NWC Ads, not Access data.

This replaces sql/002_staging_import.sql, and includes the three fixes that were
made to that script by hand on the server: Windows line endings, no backslash or
quote escaping, and the commission range guard.
"""
from __future__ import annotations

import csv
import hashlib
import os
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import click
from flask import current_app
from flask.cli import with_appcontext
from sqlalchemy import delete, func, insert, select

from app import import_rules
from app.audit import AuditLog
from app.extensions import db
from app.target_models import Account, AdPlacement

CONTACTS_FILE = "tbl_ProgressContacts_01.csv"
ADS_FILE = "tbl_ProgressAds_01.csv"
IMPORT_USER = "Access import"
BATCH = 1000

TRUE_VALUES = {"TRUE", "YES", "Y", "1", "-1"}

# Access column -> accounts column.
ACCOUNT_TEXT = {
    "Advertiser": "advertiser", "Contact": "contact_name", "Address": "address1", "Address2": "address2",
    "City": "city", "State": "state_code", "Zip": "postal_code", "Phone": "phone", "Fax": "fax",
    "Email": "email", "Website": "website", "Category": "category", "AdOps": "ad_ops",
    "DirectoryYears": "directory_years", "ConNotes": "contact_notes",
}
ACCOUNT_FLAGS = {
    "Prospect": "is_prospect", "CurrentAdvertiser": "is_current_advertiser",
    "PastAdvertiser": "is_past_advertiser", "EmailList": "is_email_list",
}
# Access column -> ad_placements column (plain text fields).
AD_TEXT = {
    "Description": "description", "AuthorizedBy": "authorized_by", "Sales": "sales_rep_raw",
    "Size": "size_raw", "Section": "section_raw", "AdPage": "ad_page", "Run #": "run_code",
    "BillNumber": "bill_number", "Billed": "billed_raw", "AdNotes": "ad_notes",
}
# Fields that make an ad row more than an empty placeholder.
AD_CONTENT_FIELDS = ("DateSold", "DateRun", "Amount", *AD_TEXT)
# The same fields, in the same order, as the old SQL import's source_row_hash.
HASH_FIELDS = ("AccountNumber", "DateSold", "DateRun", "Description", "Amount", "Run #", "BillNumber", "Size")


def _text(value) -> str | None:
    value = (value or "").strip()
    return value or None


def _flag(value) -> bool:
    return (value or "").strip().upper() in TRUE_VALUES


def _date(value) -> date | None:
    value = _text(value)
    if not value:
        return None
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%m/%d/%Y"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    return None


def _decimal(value, places: str) -> Decimal | None:
    value = _text(value)
    if value is None:
        return None
    try:
        return Decimal(value).quantize(Decimal(places))
    except InvalidOperation:
        return None


def _read_csv(path: str) -> list[dict]:
    # newline="" lets the csv module handle the Windows line endings and quoted line breaks.
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


class ImportReport:
    """Counts kept during an import, printed at the end for reconciliation with Access."""

    def __init__(self):
        self.contact_rows = 0
        self.accounts = 0
        self.duplicate_account_rows = 0
        self.accounts_created = []
        self.ad_rows = 0
        self.ads = 0
        self.skipped_empty = 0
        self.skipped_rules = Counter()
        self.remapped = Counter()
        self.remap_missing = set()
        self.bad_commission = 0
        self.truncated = Counter()
        self.orphan_ads = 0
        self.orphan_groups = 0
        self.amount_by_year = defaultdict(Decimal)

    def lines(self) -> list[str]:
        out = [
            f"Accounts: {self.accounts:,} loaded from {self.contact_rows:,} Access rows"
            + (f" ({self.duplicate_account_rows} rows repeated an account number; the last one wins)"
               if self.duplicate_account_rows else ""),
        ]
        for number, name in self.accounts_created:
            out.append(f"  Created by rule: {number} {name}")
        out.append(f"Ads: {self.ads:,} loaded from {self.ad_rows:,} Access rows")
        if self.skipped_empty:
            out.append(f"  Skipped {self.skipped_empty:,} empty rows (account number only)")
        for (legacy, reason), n in sorted(self.skipped_rules.items()):
            out.append(f"  Skipped {n} under {legacy}: {reason}")
        for (legacy, target), n in sorted(self.remapped.items()):
            out.append(f"  Attached {n} ads from {legacy} to {target}")
        for legacy, target in sorted(self.remap_missing):
            out.append(f"  WARNING: rule {legacy} -> {target} not applied; account {target} is not in this export")
        if self.bad_commission:
            out.append(f"  {self.bad_commission} commission values outside 0 to 1 were left blank")
        for column, n in sorted(self.truncated.items()):
            out.append(f"  WARNING: {n} values too long for {column} were shortened")
        out.append(f"Orphan ads: {self.orphan_ads:,} in {self.orphan_groups:,} groups")
        out.append("Amount by run year:")
        for year in sorted(self.amount_by_year, key=lambda y: (y is None, y)):
            out.append(f"  {year or 'no date'}: {self.amount_by_year[year]:,.2f}")
        return out


def _fit(table, column: str, value, report: ImportReport):
    """Shorten text that is longer than its column, and count it, instead of failing the import."""
    length = getattr(table.c[column].type, "length", None)
    if value is not None and length and len(value) > length:
        report.truncated[f"{table.name}.{column}"] += 1
        return value[:length]
    return value


def run_import(contacts_path: str, ads_path: str) -> ImportReport:
    """Replace accounts, ads, and the audit log with the Access data. Call inside an app context."""
    report = ImportReport()
    contacts = _read_csv(contacts_path)
    ad_rows = _read_csv(ads_path)
    acct_table = Account.__table__
    ad_table = AdPlacement.__table__

    # ---- accounts: keyed without regard to capitals, as MariaDB compares them.
    accounts: dict[str, dict] = {}
    for r in contacts:
        number = _text(r.get("AccountNumber"))
        if not number:
            continue
        report.contact_rows += 1
        number = number[:6]
        key = number.upper()
        row = {"account_number": accounts[key]["account_number"] if key in accounts else number}
        if key in accounts:
            report.duplicate_account_rows += 1
        for src, col in ACCOUNT_TEXT.items():
            row[col] = _fit(acct_table, col, _text(r.get(src)), report)
        for src, col in ACCOUNT_FLAGS.items():
            row[col] = _flag(r.get(src))
        row["created_by"] = row["updated_by"] = IMPORT_USER
        accounts[key] = row

    for number, details in import_rules.ACCOUNTS_TO_CREATE.items():
        if number.upper() not in accounts:
            row = {c: None for c in ACCOUNT_TEXT.values()}
            row.update({c: False for c in ACCOUNT_FLAGS.values()})
            row.update(details, account_number=number, created_by=IMPORT_USER, updated_by=IMPORT_USER)
            accounts[number.upper()] = row
            report.accounts_created.append((number, details.get("advertiser") or ""))
    report.accounts = len(accounts)

    remap = {k.upper(): v.upper() for k, v in import_rules.ACCOUNT_REMAP.items()}
    skips = [{**s, "legacy": s["legacy"].upper(), "description": s["description"].strip().lower()}
             for s in import_rules.SKIP_ADS]

    # ---- ads
    ads = []
    for r in ad_rows:
        report.ad_rows += 1
        if import_rules.SKIP_EMPTY_ADS and not any(_text(r.get(c)) for c in AD_CONTENT_FIELDS):
            report.skipped_empty += 1
            continue
        legacy = _text(r.get("AccountNumber"))
        legacy = legacy[:6] if legacy else None
        key = (legacy or "").upper()
        date_run = _date(r.get("DateRun"))
        description = _text(r.get("Description"))

        rule = next((s for s in skips if s["legacy"] == key and s["date_run"] == date_run
                     and (description or "").lower() == s["description"]), None)
        if rule:
            report.skipped_rules[(legacy, rule["reason"])] += 1
            continue

        target = accounts.get(key)
        if target is None and key in remap:
            target = accounts.get(remap[key])
            if target is None:
                report.remap_missing.add((legacy, remap[key]))
            else:
                report.remapped[(legacy, target["account_number"])] += 1

        commission = _decimal(r.get("CommissionPercent"), "0.0001")
        if commission is not None and not (0 <= commission <= 1):
            report.bad_commission += 1
            commission = None
        amount = _decimal(r.get("Amount"), "0.01")

        row = {
            "legacy_account_number": legacy,
            "account_number": target["account_number"] if target else None,
            "commission_percent": commission,
            "date_sold": _date(r.get("DateSold")),
            "date_run": date_run,
            "amount": amount,
            "source_row_hash": hashlib.sha256(
                "|".join((r.get(c) or "").strip() for c in HASH_FIELDS).encode("utf-8")).hexdigest(),
            "created_by": IMPORT_USER,
            "updated_by": IMPORT_USER,
        }
        for src, col in AD_TEXT.items():
            row[col] = _fit(ad_table, col, _text(r.get(src)), report)
        ads.append(row)
        report.amount_by_year[date_run.year if date_run else None] += amount or 0
    report.ads = len(ads)

    # ---- write: one transaction. Core statements bypass the audit listeners on purpose;
    # loading Access data is not user activity.
    try:
        db.session.execute(delete(ad_table))
        db.session.execute(delete(acct_table))
        db.session.execute(delete(AuditLog.__table__))
        rows = list(accounts.values())
        for i in range(0, len(rows), BATCH):
            db.session.execute(insert(acct_table), rows[i:i + BATCH])
        for i in range(0, len(ads), BATCH):
            db.session.execute(insert(ad_table), ads[i:i + BATCH])
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    report.orphan_ads = db.session.scalar(
        select(func.count(AdPlacement.id)).where(AdPlacement.account_number.is_(None)))
    report.orphan_groups = db.session.scalar(
        select(func.count(func.distinct(func.coalesce(AdPlacement.legacy_account_number, ""))))
        .where(AdPlacement.account_number.is_(None)))
    return report


@click.command("import-access")
@click.option("--csv-dir", default=None, type=click.Path(file_okay=False),
              help="Folder with the two Access CSV exports. Default: exports/access_csv in the project.")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
@with_appcontext
def import_access_command(csv_dir, yes):
    """Replace all accounts, ads, and the audit log with the Access CSV exports."""
    csv_dir = csv_dir or os.path.join(os.path.dirname(current_app.root_path), "exports", "access_csv")
    contacts = os.path.join(csv_dir, CONTACTS_FILE)
    ads = os.path.join(csv_dir, ADS_FILE)
    for path in (contacts, ads):
        if not os.path.isfile(path):
            raise click.ClickException(f"Missing file: {path}")

    existing = db.session.scalar(select(func.count()).select_from(Account.__table__))
    click.echo(f"Database: {db.engine.url.render_as_string(hide_password=True)}")
    click.echo(f"This deletes all {existing:,} accounts, every ad, and the audit log, then loads {csv_dir}.")
    click.echo("Lookup lists and the normalization map are kept. Back up the database first.")
    if not yes:
        click.confirm("Continue?", abort=True)

    report = run_import(contacts, ads)
    for line in report.lines():
        click.echo(line)
    click.echo("Import complete.")
