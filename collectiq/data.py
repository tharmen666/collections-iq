"""Synthetic collections portfolio generator.

Everything here is fabricated with a seeded RNG. No real customer data is used.
The shape of the data mirrors what a retail bank's collections platform would
see: product, balance, arrears, delinquency, behaviour, contactability,
affordability, regulatory flags and consent.
"""
from __future__ import annotations

import math
import random

PRODUCTS = {
    "PL": "Personal Loan",
    "CC": "Credit Card",
    "VAF": "Vehicle & Asset Finance",
    "HL": "Home Loan",
}
SECURED = {"VAF", "HL"}

_BALANCE_RANGE = {"PL": (8_000, 300_000), "CC": (2_000, 90_000), "VAF": (60_000, 650_000), "HL": (350_000, 2_800_000)}
_TERM_MONTHS = {"PL": 60, "CC": 30, "VAF": 72, "HL": 240}

_FIRST = ["Thabo", "Lerato", "Sipho", "Ayesha", "Johan", "Naledi", "Pieter", "Zanele", "Kagiso", "Fatima",
          "Mandla", "Chantel", "Bongani", "Precious", "Ruan", "Nomvula", "Tshepo", "Priya", "Lwazi", "Annelie"]
_LAST = ["Mokoena", "Dlamini", "Naidoo", "van der Merwe", "Khumalo", "Botha", "Nkosi", "Pillay", "Mahlangu",
         "Smith", "Ndlovu", "Petersen", "Molefe", "Pretorius", "Zulu", "Govender", "Sithole", "Jacobs"]


def sigmoid(x: float) -> float:
    if x < -35:
        return 0.0
    return 1.0 / (1.0 + math.exp(-x))


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def generate_accounts(n: int, seed: int = 7, drift: float = 0.0, id_offset: int = 0) -> list[dict]:
    """Generate ``n`` delinquent accounts.

    ``drift`` (0..1) shifts the population towards worse behaviour, which lets the
    platform demonstrate population-stability (PSI) monitoring against the
    training data.
    """
    rng = random.Random(seed)
    accounts = []
    for i in range(n):
        product = rng.choices(list(PRODUCTS), weights=[35, 35, 20, 10])[0]
        lo, hi = _BALANCE_RANGE[product]
        balance = round(math.exp(rng.uniform(math.log(lo), math.log(hi))), 2)
        instalment = round(balance / _TERM_MONTHS[product] * 1.3, 2)

        recoveries = rng.random() < 0.08
        if recoveries:
            dpd = rng.randint(181, 1400)
        else:
            dpd = min(180, int(rng.expovariate(1 / (32 + drift * 20))) + 1)
        cycles = min(6, math.ceil(dpd / 30))
        arrears = round(min(balance, instalment * cycles), 2)

        income = round(_clamp(rng.lognormvariate(math.log(instalment * 4.5), 0.5) * (1 - drift * 0.15), 3_500, 400_000), 2)
        affordability = round(_clamp(instalment / income, 0.02, 0.95), 3)
        payments_6m = int(_clamp(round(rng.gauss(4.2 - min(dpd, 180) / 40 - drift, 1.3)), 0, 6))
        broken_ptp = int(_clamp(round(rng.expovariate(1 / (0.4 + min(dpd, 180) / 100))), 0, 8))
        contact_rate = round(_clamp(rng.betavariate(2.2, 2.5) - drift * 0.05, 0.02, 0.98), 3)
        digital = rng.random() < (0.62 if product == "CC" else 0.48)
        months_on_book = rng.randint(4, 140)
        if rng.random() < 0.35:
            last_payment_days = rng.randint(min(dpd, 25), dpd + 30)  # partial payments
        else:
            last_payment_days = dpd + rng.randint(0, 30)

        debt_review = rng.random() < (0.035 + (0.05 if affordability > 0.45 else 0))
        hardship = (not debt_review) and rng.random() < (0.04 + (0.12 if affordability > 0.4 else 0))
        s129_sent = dpd >= 60 and rng.random() < (0.55 if dpd < 120 else 0.9)

        latent = (1.1 - 0.028 * min(dpd, 180) - 0.0015 * max(0, dpd - 180)
                  + 0.38 * payments_6m - 0.45 * broken_ptp + 1.6 * contact_rate
                  - 2.4 * affordability + 0.35 * digital + 0.004 * min(months_on_book, 120)
                  - 0.004 * min(last_payment_days, 365) + rng.gauss(0, 0.7))

        accounts.append({
            "account_id": f"ACC{100000 + id_offset + i}",
            "customer_name": f"{rng.choice(_FIRST)} {rng.choice(_LAST)}",
            "product": product,
            "product_name": PRODUCTS[product],
            "secured": product in SECURED,
            "balance": balance,
            "instalment": instalment,
            "arrears": arrears,
            "dpd": dpd,
            "segment": "Recoveries" if recoveries else "Collections",
            "monthly_income": income,
            "affordability": affordability,
            "payments_6m": payments_6m,
            "broken_ptp": broken_ptp,
            "contact_rate": contact_rate,
            "digital_engaged": digital,
            "months_on_book": months_on_book,
            "last_payment_days": last_payment_days,
            "salary_day": rng.choice([15, 20, 25, 25, 25, 25, 26, 28, 30, 1]),
            "contacts_7d": rng.choices([0, 1, 2, 3, 4], [45, 25, 15, 10, 5])[0],
            "consent": {
                "sms": rng.random() < 0.9,
                "whatsapp": digital and rng.random() < 0.85,
                "email": rng.random() < 0.7,
            },
            "flags": {
                "debt_review": debt_review,
                "deceased": rng.random() < 0.004,
                "sequestration": rng.random() < 0.004,
                "disputed": rng.random() < 0.015,
                "hardship": hardship,
            },
            "s129_sent": s129_sent,
            "s129_days_ago": rng.randint(2, min(dpd - 50, 400)) if s129_sent else None,
            # ground truth for training / back-testing only; never shown to the decision engine
            "_paid_30d": rng.random() < sigmoid(latent),
        })
    return accounts
