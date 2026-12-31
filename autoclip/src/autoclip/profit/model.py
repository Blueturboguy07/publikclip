"""Campaign profit engine: which campaign should the next clips go to?

Pure and standard library only: no network, no database, no clock, no hidden randomness. The bot adapter
(store.py) feeds it plain records and reads back a ranking.

Views of one clip, on a log10 scale:

    y = x'theta + u_campaign + noise          x = (1, platform, account, others' signal)
    noise: mostly N(0, s2), and with chance pi a breakout that is BREAK_DEX higher

theta and u are Gaussian, so their posterior is exact (u is integrated out campaign by campaign). "Others' signal" is
what clippers who are not us already got on the same campaign; how far it carries over to our own accounts is a learned
slope, not an assumption. Money of a clip with V views:

    0 below need(platform), else min(V * rate / 1000, cap, budget left) * (1 - fee)

which is a floor, a straight line and a cap, so its expectation under a lognormal has a closed form.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

LN10 = math.log(10.0)
BREAK_DEX = 1.0        # a breakout clip gets about ten times what the same clip normally gets
BREAK_SD = 0.45
PI_A, PI_B = 1.2, 28.8  # prior chance of a breakout: 4 in 100
S0, S0_N = 0.55, 12.0   # prior spread of one clip (log10), worth this many clips
TAU0 = 0.35             # prior spread between campaigns that the signal does not explain
MARKET_SD = 0.60        # spread of one clip inside a campaign, other clippers
BASE_LOG = 3.0          # signal is measured from 1,000 views
DEAD_VIEWS = 25.0       # a day later still under this: the platform never showed the clip
ALIVE_A, ALIVE_B = 9.0, 1.0   # prior chance that a clip is shown at all
PLATFORMS = ("youtube", "tiktok", "instagram", "x", "facebook")


def phi(z: float) -> float:
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


# ---------------------------------------------------------------- records

@dataclass(frozen=True)
class Terms:
    """What a campaign pays on one platform."""
    rate: float                 # dollars per 1,000 views
    need: float = 0.0           # views before anything is paid
    cap: float = math.inf       # most dollars for one clip
    fee: float = 0.0
    flat: float = 0.0           # fixed dollars per accepted clip (needs `need` views)


@dataclass
class Campaign:
    id: str
    terms: Mapping[str, Terms]
    budget_left: float = math.inf
    burn_per_day: float = 0.0           # dollars spent per day lately, everybody together
    market_clips: int = 0               # accepted clips of other people
    market_views: float = 0.0
    market_tops: Sequence[float] = ()
    source: str = ""
    days_left: float = math.inf         # until a stated end
    minutes_per_clip: float = 25.0
    outside_median: float = 0.0         # median views of clips of this creator on clip channels, outside campaigns
    outside_clips: int = 0


@dataclass(frozen=True)
class Obs:
    """One posted clip of ours."""
    campaign: str
    platform: str
    account: str
    views: float
    age_h: float = 1e9
    accepted: bool | None = None
    age_days: float = 0.0


# ---------------------------------------------------------------- views still to come

_MATURITY = {   # share of the final views that is there after h hours (Clipsie 2026 for Shorts, 11,884 TikTok posts)
    "youtube": ((1, .10), (6, .40), (24, .78), (48, .93), (168, 1.0)),
    "tiktok": ((1, .10), (6, .35), (24, .68), (120, .90), (168, .93), (720, 1.0)),
    "instagram": ((1, .08), (6, .30), (24, .60), (72, .82), (168, .93), (720, 1.0)),
}


def maturity(platform: str, age_h: float) -> float:
    pts = _MATURITY.get(platform, _MATURITY["instagram"])
    if age_h >= pts[-1][0]:
        return 1.0
    if age_h <= pts[0][0]:
        return max(0.02, pts[0][1] * max(age_h, 0.0) / pts[0][0])
    for (h0, f0), (h1, f1) in zip(pts, pts[1:]):
        if age_h <= h1:
            w = (math.log(age_h) - math.log(h0)) / (math.log(h1) - math.log(h0))
            return f0 + w * (f1 - f0)
    return 1.0


# ---------------------------------------------------------------- what other clippers got

def market_signal(c: Campaign) -> tuple[float, float]:
    """(log10 of the typical clip of other people minus BASE_LOG, trust 0 to 1).

    Accepted clips are a chosen group: many campaigns only count a clip once it passes the minimum, so a high minimum
    inflates the average. The typical clip is the median m for which a lognormal cut at a part of the minimum has the
    average that was seen."""
    n, total = c.market_clips, c.market_views
    parts: list[tuple[float, float]] = []
    if n > 0 and total > 0 and math.isfinite(total):
        mean = total / n
        need = min((t.need for t in c.terms.values()), default=0.0)
        cut = 0.5 * min(need, mean)
        parts.append((_median_from_mean(mean, cut, MARKET_SD), float(n)))
    if c.outside_clips > 0 and c.outside_median > 0:
        parts.append((math.log10(c.outside_median), 0.5 * c.outside_clips))
    if not parts:
        return 0.0, 0.0
    w = sum(k for _, k in parts)
    x = sum(v * k for v, k in parts) / w - BASE_LOG
    return max(-2.0, min(2.5, x)), w / (w + 6.0)


def _median_from_mean(mean: float, cut: float, sd: float) -> float:
    s = sd * LN10
    if cut <= 1.0:
        return math.log10(max(mean, 1.0)) - 0.5 * s * s / LN10
    lo, hi = 0.0, math.log10(mean)
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        mu = mid * LN10
        a = (mu - math.log(cut)) / s
        p = phi(a)
        m = math.exp(mu + 0.5 * s * s) * phi(a + s) / p if p > 1e-12 else cut
        if m > mean:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def market_breakouts(c: Campaign) -> tuple[float, float]:
    """(breakouts among other people's clips, clips) as pseudo counts, worth at most 40 clips."""
    n = c.market_clips
    if n < 3 or not c.market_tops:
        return 0.0, 0.0
    x, _ = market_signal(c)
    line = 10 ** (BASE_LOG + x + 1.5 * MARKET_SD)
    k = sum(1 for v in c.market_tops if v >= line)
    w = min(1.0, 40.0 / n)
    return k * w, n * w


# ---------------------------------------------------------------- money

def _partial(mu: float, s: float, a: float, b: float) -> float:
    """E[V; a < V < b] for ln V ~ N(mu, s2)."""
    if b <= a:
        return 0.0
    up = 1.0 if math.isinf(b) else phi((math.log(b) - mu - s * s) / s)
    dn = 0.0 if a <= 0 else phi((math.log(a) - mu - s * s) / s)
    return math.exp(min(mu + 0.5 * s * s, 60.0)) * max(0.0, up - dn)


def _above(mu: float, s: float, a: float) -> float:
    return 1.0 if a <= 0 else (0.0 if math.isinf(a) else phi((mu - math.log(a)) / s))


def _pay_one(m: float, sd: float, t: Terms, limit: float) -> tuple[float, float]:
    """(expected dollars, chance of any money) for log10 V ~ N(m, sd2)."""
    mu, s = m * LN10, max(sd, 1e-6) * LN10
    cap = min(t.cap, limit)
    if not (cap > 0 and t.rate >= 0 and t.flat >= 0 and all(map(math.isfinite, (t.rate, t.flat, t.fee))) and not math.isnan(t.need) and math.isfinite(m)):
        return 0.0, 0.0
    p = _above(mu, s, t.need)
    net = min(1.0, max(0.0, 1.0 - t.fee))
    if t.rate <= 0:
        return min(t.flat, cap) * net * p, p if t.flat > 0 else 0.0
    knee = max(0.0, (cap - t.flat)) * 1000.0 / t.rate
    usd = min(t.flat, cap) * p
    if knee > t.need:
        usd += t.rate / 1000.0 * _partial(mu, s, t.need, knee)
        if not math.isinf(knee):
            usd += (cap - min(t.flat, cap)) * _above(mu, s, knee)
    else:
        usd += (cap - min(t.flat, cap)) * p
    return usd * net, (p if t.need > 0 else 1.0)


@dataclass(frozen=True)
class Outlook:
    """What one more clip is worth on a campaign, platform and account."""
    campaign: str
    platform: str
    account: str
    usd: float              # expected dollars, everything counted
    p_paid: float           # chance that it pays anything
    typical_views: float
    p_breakout: float
    mean: float             # log10
    var: float              # of the mean (what more clips would teach us)
    clips: float            # our clips so far on this campaign
    paid_usd: float         # expected dollars when it pays
    keep: float             # shown, accepted, and money still there


# ---------------------------------------------------------------- the model

def _turn(e: float, s2: float) -> float:
    """The residual to judge "was it a breakout" by. Of two normals the wider one wins far out on BOTH sides, so past the
    point where the odds turn around they are held: more views never make a clip look less like a breakout."""
    d = s2 - BREAK_SD ** 2
    if abs(d) < 1e-9:
        return e
    top = s2 * BREAK_DEX / d
    return min(e, top) if d > 0 else max(e, top)


class Model:
    def __init__(self, campaigns: Iterable[Campaign], obs: Iterable[Obs], *, half_life_days: float = 45.0,
                 slope0: float = 0.55, slope_sd: float = 0.25, base0: float = 2.85, base_sd: float = 0.5):
        self.campaigns = {c.id: c for c in campaigns}
        self.signal = {c.id: market_signal(c) for c in self.campaigns.values()}
        self.obs = [o for o in obs if o.views is not None and math.isfinite(o.views) and o.views >= 0
                    and math.isfinite(o.age_days) and maturity(o.platform, o.age_h) >= .3]
        self.half_life = half_life_days
        self.dead = [o for o in self.obs if o.views < DEAD_VIEWS and o.age_h >= 24]
        self.shown = [o for o in self.obs if o.views >= DEAD_VIEWS]
        self.accounts = sorted({o.account for o in self.obs})
        self.names = ["base", *("p:" + p for p in PLATFORMS), *("a:" + a for a in self.accounts), "signal"]
        self.ix = {n: i for i, n in enumerate(self.names)}
        d = len(self.names)
        self.prior_mean = [0.0] * d
        self.prior_mean[0], self.prior_mean[-1] = base0, slope0
        self.prior_prec = [0.0] * d
        for i, n in enumerate(self.names):
            sd = base_sd if n == "base" else slope_sd if n == "signal" else 0.25 if n[0] == "p" else 0.35
            self.prior_prec[i] = 1.0 / sd ** 2
        self.s2, self.tau2 = S0 ** 2, TAU0 ** 2
        self.pi_a, self.pi_b = PI_A, PI_B
        self._fit()

    # design row
    def _x(self, campaign: str, platform: str, account: str) -> list[tuple[int, float]]:
        sig, trust = self.signal.get(campaign, (0.0, 0.0))
        row = [(0, 1.0)]
        j = self.ix.get("p:" + platform)
        if j is not None:
            row.append((j, 1.0))
        j = self.ix.get("a:" + account)
        if j is not None:
            row.append((j, 1.0))
        if trust:
            row.append((len(self.names) - 1, sig * trust))
        return row

    def _fit(self) -> None:
        rows = []
        for o in self.shown:
            f = maturity(o.platform, o.age_h)
            y = math.log10(max(o.views, 1.0) / f)
            w = 0.5 ** (max(o.age_days, 0.0) / self.half_life) * (f if f < 1 else 1.0)
            rows.append((o.campaign, self._x(o.campaign, o.platform, o.account), y, w))
        r = [0.04] * len(rows)          # chance that each clip was a breakout
        for step in range(4 if rows else 1):
            self._solve([(c, x, y - r[i] * BREAK_DEX, w) for i, (c, x, y, w) in enumerate(rows)])
            if not rows:
                return
            rss, nw, spread, groups = 0.0, 0.0, 0.0, {}
            pi = self.pi_a / (self.pi_a + self.pi_b)
            k = 0.0
            for i, (c, x, y, w) in enumerate(rows):
                m = sum(self.theta[j] * v for j, v in x) + self.u.get(c, (0.0, 0.0))[0]
                e = y - m
                q = _turn(e, self.s2)
                a = (1 - pi) * math.exp(-q * q / (2 * self.s2)) / math.sqrt(self.s2)
                b = pi * math.exp(-(q - BREAK_DEX) ** 2 / (2 * BREAK_SD ** 2)) / BREAK_SD
                r[i] = b / (a + b) if a + b > 0 else (1.0 if e > 0 else 0.0)
                rss += w * (1 - r[i]) * min(e * e, (9 if e > 0 else 2.25) * self.s2)
                nw += w * (1 - r[i])
                k += w * r[i]
                groups[c] = groups.get(c, 0.0) + w
            self.s2 = max(0.12, (S0_N * S0 ** 2 + rss) / (S0_N + nw * max(0.5, 1 - len(groups) / max(len(rows), 1) / 2)))
            for c in groups:
                m, v = self.u[c]
                spread += m * m + v
            self.tau2 = min(0.6, max(0.03, (6 * TAU0 ** 2 + spread) / (6 + len(groups))))
            self.pi_a, self.pi_b = PI_A + k, PI_B + nw
        self._solve([(c, x, y - r[i] * BREAK_DEX, w) for i, (c, x, y, w) in enumerate(rows)])
        self.breakouts = {}
        for i, (c, _x, _y, w) in enumerate(rows):
            a, b = self.breakouts.get(c, (0.0, 0.0))
            self.breakouts[c] = (a + w * r[i], b + w)

    def _solve(self, rows) -> None:
        d = len(self.names)
        A = [[0.0] * d for _ in range(d)]
        b = [0.0] * d
        for i in range(d):
            A[i][i] = self.prior_prec[i]
            b[i] = self.prior_prec[i] * self.prior_mean[i]
        by: dict[str, list] = {}
        for c, x, y, w in rows:
            by.setdefault(c, []).append((x, y, w))
        s2, t2 = self.s2, self.tau2
        stats = {}
        for c, rr in by.items():
            W, Wy, Wx = 0.0, 0.0, {}
            for x, y, w in rr:
                w /= s2
                W += w
                Wy += w * y
                for i, v in x:
                    Wx[i] = Wx.get(i, 0.0) + w * v
                    b[i] += w * v * y
                    for j, z in x:
                        A[i][j] += w * v * z
            g = 1.0 / (1.0 / t2 + W)
            for i, v in Wx.items():
                b[i] -= g * v * Wy
                for j, z in Wx.items():
                    A[i][j] -= g * v * z
            stats[c] = (g, W, Wy, Wx)
        self.L = _chol(A)
        self.theta = _csolve(self.L, b)
        self.gain = stats
        self.u = {}
        for c, (g, _W, Wy, Wx) in stats.items():
            m = g * (Wy - sum(v * self.theta[i] for i, v in Wx.items()))
            self.u[c] = (m, g)

    # posterior of the clip mean on a campaign: (mean, variance)
    def mean(self, campaign: str, platform: str, account: str) -> tuple[float, float]:
        x = dict(self._x(campaign, platform, account))
        m = sum(self.theta[i] * v for i, v in x.items())
        st = self.gain.get(campaign)
        if st is None:
            v = self.tau2
        else:
            g, _W, _Wy, Wx = st
            m += self.u[campaign][0]
            v = g
            for i, z in Wx.items():
                x[i] = x.get(i, 0.0) - g * z
        z = _fsolve(self.L, [x.get(i, 0.0) for i in range(len(self.names))])
        v += sum(q * q for q in z)
        if account and "a:" + account not in self.ix:
            v += 0.35 ** 2
        _s, trust = self.signal.get(campaign, (0.0, 0.0))
        return m, v + 0.12 * (1 - trust)

    def p_breakout(self, campaign: str) -> float:
        c = self.campaigns.get(campaign)
        k, n = market_breakouts(c) if c else (0.0, 0.0)
        ok, on = getattr(self, "breakouts", {}).get(campaign, (0.0, 0.0))
        base = self.pi_a / (self.pi_a + self.pi_b)
        return min(0.35, (30 * base + 0.5 * k + ok) / (30 + 0.5 * n + on))

    def p_shown(self, platform: str, account: str) -> float:
        """Chance that a clip on this account gets shown at all; platform first, then the account itself."""
        def count(rows, same):
            return sum(0.5 ** (max(o.age_days, 0.0) / self.half_life) for o in rows if same(o))
        pd = count(self.dead, lambda o: o.platform == platform and o.account != account)
        ps = count(self.shown, lambda o: o.platform == platform and o.account != account)
        base = (ALIVE_A + ps) / (ALIVE_A + ALIVE_B + ps + pd)
        ad, as_ = count(self.dead, lambda o: o.account == account), count(self.shown, lambda o: o.account == account)
        return (6 * base + as_) / (6 + as_ + ad)

    def p_accept(self, campaign: str) -> float:
        """Chance that a clip is accepted: 0.80 from the public record (77 of 100), then our own answers."""
        c = self.campaigns.get(campaign)
        src = c.source if c else ""
        a = b = sa = sb = 0.0
        for o in self.obs:
            if o.accepted is None:
                continue
            if o.campaign == campaign:
                a, b = a + o.accepted, b + (not o.accepted)
            elif src and self.campaigns.get(o.campaign) and self.campaigns[o.campaign].source == src:
                sa, sb = sa + o.accepted, sb + (not o.accepted)
        base = (8.0 + sa) / (10.0 + sa + sb)
        return (5 * base + a) / (5 + a + b)

    def p_money_left(self, c: Campaign, days: float = 4.0) -> float:
        """Chance that the budget and the campaign last until the clip is paid. Spending is uneven: log-sd 0.8."""
        if c.budget_left <= 0 or c.days_left <= 0:
            return 0.0
        p = 1.0
        if c.burn_per_day > 0 and not math.isinf(c.budget_left):
            p = phi((math.log(c.budget_left / c.burn_per_day) - math.log(days)) / 0.8)
        if not math.isinf(c.days_left):
            p *= phi((math.log(max(c.days_left, 1e-3)) - math.log(max(days - 1, .5))) / 0.5)
        return p

    def _shown(self, platform: str, account: str) -> float:
        key = (platform, account)
        if not hasattr(self, "_seen"):
            self._seen = {}
        if key not in self._seen:
            self._seen[key] = self.p_shown(platform, account)
        return self._seen[key]

    def outlook(self, campaign: str, platform: str, account: str = "", *, mean: float | None = None,
                p_accept: float | None = None) -> Outlook:
        c = self.campaigns[campaign]
        t = c.terms.get(platform)
        m, v = self.mean(campaign, platform, account)
        n = self.gain[campaign][1] * self.s2 if campaign in self.gain else 0.0
        pb = self.p_breakout(campaign)
        if t is None:
            return Outlook(campaign, platform, account, 0.0, 0.0, 10 ** m, pb, m, v, n, 0.0, 0.0)
        mm, sd = (m, math.sqrt(v + self.s2)) if mean is None else (mean, math.sqrt(self.s2))
        sb = math.sqrt((v if mean is None else 0.0) + BREAK_SD ** 2)
        u0, p0 = _pay_one(mm, sd, t, c.budget_left)
        u1, p1 = _pay_one(mm + BREAK_DEX, sb, t, c.budget_left)
        usd, p = (1 - pb) * u0 + pb * u1, (1 - pb) * p0 + pb * p1
        keep = (self.p_accept(campaign) if p_accept is None else p_accept) * self.p_money_left(c) * self._shown(platform, account)
        return Outlook(campaign, platform, account, usd * keep, p * keep, 10 ** mm, pb, mm, v, n,
                       usd / p if p > 0 else 0.0, keep)


# ---------------------------------------------------------------- small linear algebra

def _chol(A):
    n = len(A)
    L = [[0.0] * n for _ in range(n)]
    for i in range(n):
        Li = L[i]
        for j in range(i + 1):
            Lj = L[j]
            s = A[i][j] - sum(Li[k] * Lj[k] for k in range(j))
            if i == j:
                Li[j] = math.sqrt(max(s, 1e-10))
            else:
                Li[j] = s / Lj[j]
    return L


def _fsolve(L, b):
    y = []
    for i, row in enumerate(L):
        y.append((b[i] - sum(row[k] * y[k] for k in range(i))) / row[i])
    return y


def _csolve(L, b):
    y = _fsolve(L, b)
    n = len(L)
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (y[i] - sum(L[k][i] * x[k] for k in range(i + 1, n))) / L[i][i]
    return x
