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

"""Business-owner answers that the Access import applies on every run.

The import (app/access_import.py, `flask import-access`) reloads all accounts
and ads from Access each time, so a fix made by hand in NWC Ads before the
final cutover is lost. Record the answer here instead, and every later import
applies it. Account numbers are compared without regard to capitals.

Each entry records who decided and when, so the reason is never lost.
"""
from __future__ import annotations

from datetime import date

# Ads whose Access account number has no account, and the account they belong to.
# The original number stays on each ad (legacy_account_number).
ACCOUNT_REMAP: dict[str, str] = {
    # St Michael School, Olympia. Business owner, 2026-12-17.
    "003447": "001104",
    # "Mass on TV" (2005): a typo for INTMTV. Business owner, 2026-12-17.
    "INTTVM": "INTMTV",
    # Stewardship, ACA, CYO camps, Planned Giving (2014 to 2015): the account
    # named "Stewardship.ACA.OYYAE.CYO", whose number is just "INT". Business owner, 2026-12-17.
    "STEWAR": "INT",
}

# Accounts that Access never had, but that its ads use. The import creates each
# one only if the Access export does not contain it. Fill in the details in NWC Ads
# after the final import.
ACCOUNTS_TO_CREATE: dict[str, dict] = {
    # Tributes to priests and bishops (2021 to 2025). Purpose unknown; kept apart
    # from INTNWC until someone identifies it. Business owner, 2026-12-17.
    "INTHOS": {"advertiser": "Internal: INTHOS (unidentified)", "category": "Interoffice"},
    # Classified advertiser (July 2016). Business owner, 2026-12-17.
    "003875": {"advertiser": "Albert Gion", "category": "Classified"},
}

# Ads not to load, matched exactly on old account number, run date, and description.
# Matching all three means that a new, real ad under the same number still loads.
SKIP_ADS: list[dict] = [
    # Earlier entries of the October 2022 Deacon Formation ad, which was re-entered
    # under INTDEC. Loading them would count the $2,125 ad three times. Business owner, 2026-12-17.
    {"legacy": "INTVIC", "date_run": date(2022, 10, 1), "description": "Deacon Formation",
     "reason": "duplicate of the INTDEC ad"},
    {"legacy": "INTVFC", "date_run": date(2022, 10, 1), "description": "Deacon Formation",
     "reason": "duplicate of the INTDEC ad"},
]

# Ad rows that hold nothing but an account number (and perhaps a commission rate)
# are not loaded. Access holds about 324 of them; they remain in the Access archive.
# Business owner, 2026-12-17.
SKIP_EMPTY_ADS = True
