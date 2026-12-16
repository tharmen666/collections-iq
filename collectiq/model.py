"""Propensity-to-pay model: regularised logistic regression fitted with IRLS.

Pure Python on purpose (no numpy / sklearn) so the prototype runs anywhere.
In production this unit is replaced by an Azure ML registered model (e.g.
LightGBM) behind the same ``predict`` / ``explain`` contract.
"""
from __future__ import annotations

import math

from .data import sigmoid

# (key, human label used in reason codes, extractor)
FEATURES = [
    ("dpd", "Days past due", lambda a: min(a["dpd"], 360)),
    ("payments_6m", "Payments made in last 6 months", lambda a: a["payments_6m"]),
    ("broken_ptp", "Broken promises-to-pay", lambda a: a["broken_ptp"]),
    ("contact_rate", "Contactability (right-party contact rate)", lambda a: a["contact_rate"]),
    ("affordability", "Instalment-to-income ratio", lambda a: a["affordability"]),
    ("digital", "Digital engagement", lambda a: 1.0 if a["digital_engaged"] else 0.0),
    ("last_payment_days", "Days since last payment", lambda a: min(a["last_payment_days"], 730)),
    ("months_on_book", "Months on book", lambda a: min(a["months_on_book"], 120)),
    ("log_balance", "Outstanding balance", lambda a: math.log(a["balance"])),
    ("prod_CC", "Product: credit card", lambda a: 1.0 if a["product"] == "CC" else 0.0),
    ("prod_VAF", "Product: vehicle finance", lambda a: 1.0 if a["product"] == "VAF" else 0.0),
    ("prod_HL", "Product: home loan", lambda a: 1.0 if a["product"] == "HL" else 0.0),
]


def featurize(account: dict) -> list[float]:
    return [f(account) for _, _, f in FEATURES]


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        m[c], m[p] = m[p], m[c]
        piv = m[c][c]
        for r in range(c + 1, n):
            f = m[r][c] / piv
            if f:
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (m[r][n] - sum(m[r][k] * x[k] for k in range(r + 1, n))) / m[r][r]
    return x


class PropensityModel:
    version = "ptp-logit-1.0"

    def __init__(self, l2: float = 1.0):
        self.l2 = l2
        self.means: list[float] = []
        self.stds: list[float] = []
        self.coef: list[float] = []  # [intercept, β1..βp] on standardised features

    def _z(self, x: list[float]) -> list[float]:
        return [1.0] + [(v - m) / s for v, m, s in zip(x, self.means, self.stds)]

    def fit(self, accounts: list[dict], max_iter: int = 30) -> "PropensityModel":
        X = [featurize(a) for a in accounts]
        y = [1.0 if a["_paid_30d"] else 0.0 for a in accounts]
        n, p = len(X), len(X[0])
        self.means = [sum(r[j] for r in X) / n for j in range(p)]
        self.stds = [max(1e-9, math.sqrt(sum((r[j] - self.means[j]) ** 2 for r in X) / n)) for j in range(p)]
        Z = [self._z(r) for r in X]
        d = p + 1
        beta = [0.0] * d
        for _ in range(max_iter):
            H = [[0.0] * d for _ in range(d)]
            g = [0.0] * d
            for zi, yi in zip(Z, y):
                mu = sigmoid(sum(b * z for b, z in zip(beta, zi)))
                w = mu * (1 - mu)
                r = yi - mu
                for j in range(d):
                    g[j] += zi[j] * r
                    wz = w * zi[j]
                    Hj = H[j]
                    for k in range(j, d):
                        Hj[k] += wz * zi[k]
            for j in range(d):
                for k in range(j):
                    H[j][k] = H[k][j]
                if j:  # don't penalise the intercept
                    H[j][j] += self.l2
                    g[j] -= self.l2 * beta[j]
            step = _solve(H, g)
            beta = [b + s for b, s in zip(beta, step)]
            if max(abs(s) for s in step) < 1e-7:
                break
        self.coef = beta
        return self

    def predict(self, account: dict) -> float:
        z = self._z(featurize(account))
        return sigmoid(sum(b * v for b, v in zip(self.coef, z)))

    def explain(self, account: dict, top: int = 4) -> list[dict]:
        """Reason codes: each feature's additive contribution to the log-odds."""
        z = self._z(featurize(account))[1:]
        contrib = [
            {"feature": key, "label": label, "impact": round(b * v, 3),
             "direction": "raises" if b * v > 0 else "lowers"}
            for (key, label, _), b, v in zip(FEATURES, self.coef[1:], z)
        ]
        contrib.sort(key=lambda c: abs(c["impact"]), reverse=True)
        return contrib[:top]

    def coefficients(self) -> list[dict]:
        return [{"feature": label, "weight": round(b, 3)} for (_, label, _), b in zip(FEATURES, self.coef[1:])]


# ---------------------------------------------------------------- monitoring

def auc(scores: list[float], labels: list[bool]) -> float:
    """Area under ROC via the Mann-Whitney rank statistic (ties averaged)."""
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    pos = sum(1 for l in labels if l)
    neg = len(labels) - pos
    rank_sum = sum(r for r, l in zip(ranks, labels) if l)
    return (rank_sum - pos * (pos + 1) / 2) / (pos * neg)


def calibration(scores: list[float], labels: list[bool], bins: int = 10) -> list[dict]:
    pairs = sorted(zip(scores, labels))
    size = len(pairs) / bins
    out = []
    for b in range(bins):
        chunk = pairs[int(b * size):int((b + 1) * size)]
        if chunk:
            out.append({"bin": b + 1,
                        "predicted": round(sum(s for s, _ in chunk) / len(chunk), 3),
                        "actual": round(sum(1 for _, l in chunk if l) / len(chunk), 3)})
    return out


def psi(expected: list[float], actual: list[float], bins: int = 10) -> float:
    """Population Stability Index of the score distribution (deciles of ``expected``)."""
    ref = sorted(expected)
    cuts = [ref[int(len(ref) * k / bins)] for k in range(1, bins)]

    def dist(xs):
        counts = [0] * bins
        for x in xs:
            counts[sum(1 for c in cuts if x > c)] += 1
        return [max(c / len(xs), 1e-4) for c in counts]

    e, a = dist(expected), dist(actual)
    return sum((ai - ei) * math.log(ai / ei) for ei, ai in zip(e, a))
