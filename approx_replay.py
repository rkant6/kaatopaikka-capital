#!/usr/bin/env python3
"""Approximate 2024 -> today strategy replay (Kaatopaikka Capital).

A lighter alternative to the strict, filing-by-filing engine in
historical_backtest.py. It replays the *current* strategy rules from
1 January 2024 with EUR 10,000:

* Annual revenue and operating-margin history comes from
  nordic_margin_reversion.COMPANIES, but fiscal year Y only enters the model
  from 1 March Y+1 (Nordic Q4/annual figures are public by then). January and
  February 2024 therefore use FY2022 as the latest year, March 2024 onward
  FY2023, and so on. No later fiscal year is ever visible earlier.
* The "current margin" is the latest public fiscal-year margin (Basis = FY),
  not the 2026 trailing-twelve-month figure.
* Prices, dividends, splits and FX are actual daily Yahoo Finance history,
  fetched inside the GitHub Action. Raw quotes are NOT committed (licence).
  Signals use the previous session's close; trades execute at the close of
  the first trading day of each month; 0.15 % cost per traded euro; dividends
  are credited on the ex-date as cash and reinvested at the next rebalance.

Approximations (shown on the site):
* Net debt, other EV items and beta are the 2026 snapshot values.
* Share counts are the 2026 snapshot adjusted only for stock splits.
* Annual figures may include later restatements.
* The universe is today's 30 companies (survivorship bias).

If the strict source-dated inputs in historical_data/ are ever complete, the
strict engine takes priority and this script publishes nothing of its own.

Usage:
    python approx_replay.py                      # Action: fetch Yahoo data
    python approx_replay.py --mock --output X    # offline test with synthetic quotes
"""
from __future__ import annotations

import argparse
import copy
import json
import math
import random
import sys
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "historical_data"))

import nordic_margin_reversion as model  # noqa: E402
from update_site import HQ, STRATEGY, target_weights  # noqa: E402

START = date(2024, 1, 1)
FETCH_START = date(2023, 11, 20)
MAX_CARRY_DAYS = 8
SNAPSHOT = date.fromisoformat(model.SNAPSHOT_DATE)
FX_TICKERS = dict(SEK="EURSEK=X", NOK="EURNOK=X", DKK="EURDKK=X", USD="EURUSD=X")
OUT = HERE / "historical-backtest.json"
STATUS = HERE / "historical-status.json"

NOTES = [
    "Annual figures from the model's FY2013-FY2025 history; fiscal year Y is used only from 1 March Y+1.",
    "Current margin = latest public fiscal-year margin (no 2026 trailing figures).",
    "Daily Yahoo Finance closes, dividends, splits and FX; previous-session signals, next-session execution, 0.15% costs.",
    "Approximation: net debt, other EV items and beta are 2026 snapshot values; share counts adjusted for splits only.",
    "Annual figures may contain later restatements; universe is today's 30 companies (survivorship bias).",
]


class ReplayError(RuntimeError):
    """Not enough market data to publish a replay."""


# --------------------------------------------------------------------------- data
def fy_available(day: date) -> int:
    """Latest fiscal year whose annual figures are assumed public on `day`."""
    return day.year - 1 if day >= date(day.year, 3, 1) else day.year - 2


def yahoo_download(ticker, start, end):
    from collect_market_history import download
    return download(ticker, start, end)


def mock_download(ticker, start, end):
    """Deterministic synthetic quotes for offline tests only. Never published."""
    rnd = random.Random(ticker)
    if ticker.endswith("=X"):
        level = {"EURSEK=X": 11.2, "EURNOK=X": 11.5, "EURDKK=X": 7.46, "EURUSD=X": 1.09}[ticker]
    else:
        level = rnd.uniform(20, 400)
    rows, d = [], start
    while d <= end:
        if d.weekday() < 5:
            level *= math.exp(rnd.gauss(0.0002, 0.004 if ticker.endswith("=X") else 0.016))
            div = round(level * 0.03, 4) if (d.month == 4 and d.day in (10, 11, 12) and d.weekday() == 2) else 0.0
            split = 2.0 if (ticker == model.COMPANIES[0]["yf"] and d == date(2025, 5, 5)) else 1.0
            rows.append({"date": d.isoformat(), "close": level, "dividend": div, "split_factor": split})
        d += timedelta(days=1)
    # like Yahoo, the continuous series is already split-adjusted
    return rows


def as_traded(rows):
    """Undo later splits that Yahoo bakes into historical closes."""
    future, out = 1.0, []
    for r in reversed(rows):
        f = float(r.get("split_factor") or 1.0) or 1.0
        out.append(dict(date=r["date"], close=float(r["close"]) * future,
                        dividend=float(r.get("dividend") or 0.0) * future, split=f))
        future *= f
    out.reverse()
    return out


def load_market(through: date, download_fn):
    fx = {}
    for ccy in sorted(({c["trd"] for c in model.COMPANIES} | {c["rep"] for c in model.COMPANIES}) - {"EUR"}):
        rows = download_fn(FX_TICKERS[ccy], FETCH_START, through)
        fx[ccy] = ([r["date"] for r in rows], [float(r["close"]) for r in rows])
    quotes, missing = {}, []
    for c in model.COMPANIES:
        try:
            rows = as_traded(download_fn(c["yf"], FETCH_START, through))
        except Exception as exc:  # one bad ticker must not stop the replay
            print(f"  no history for {c['name']} ({c['yf']}): {exc}")
            missing.append(c["name"])
            continue
        rows = [r for r in rows if r["close"] > 0 and math.isfinite(r["close"])]
        if rows:
            quotes[c["name"]] = rows
        else:
            missing.append(c["name"])
    if len(quotes) < 20:
        raise ReplayError(f"Only {len(quotes)} of 30 companies have price history")
    return quotes, fx, missing


def eur_per_unit(fx, ccy, iso):
    if ccy == "EUR":
        return 1.0
    dates, vals = fx[ccy]
    i = bisect_right(dates, iso) - 1
    if i < 0:
        raise ReplayError(f"No {ccy} rate before {iso}")
    return 1.0 / vals[i]


class Book:
    """Last observed quote per company, with stale-quote protection."""

    def __init__(self, quotes):
        self.q = quotes
        self.dates = {n: [r["date"] for r in rows] for n, rows in quotes.items()}

    def last(self, name, iso):
        if name not in self.q:
            return None
        i = bisect_right(self.dates[name], iso) - 1
        if i < 0:
            return None
        row = self.q[name][i]
        if (date.fromisoformat(iso) - date.fromisoformat(row["date"])).days > MAX_CARRY_DAYS:
            return None
        return row

    def on(self, name, iso):
        row = self.last(name, iso)
        return row if row and row["date"] == iso else None

    def splits_after(self, name, iso, until):
        f = 1.0
        for r in self.q.get(name, []):
            if iso < r["date"] <= until:
                f *= r["split"]
        return f


# --------------------------------------------------------------------------- model
def model_at(signal_iso, book, fx):
    signal_day = date.fromisoformat(signal_iso)
    ly = fy_available(signal_day)
    if ly not in model.YEARS:
        raise ReplayError(f"Fiscal year {ly} not in model history")
    iy = model.YEARS.index(ly)
    comps = []
    for base in model.COMPANIES:
        q = book.last(base["name"], signal_iso)
        if q is None:
            continue
        mar, rev_hist = base["mar"][iy], base["rev"][iy]
        if mar is None or rev_hist is None:
            continue
        p_snap, d_snap, sh, mcap, nd, ev, rev, ebit, beta = base["mkt"]
        shares = sh / book.splits_after(base["name"], signal_iso, SNAPSHOT.isoformat())
        price = q["close"]
        conv = eur_per_unit(fx, base["rep"], signal_iso) / eur_per_unit(fx, base["trd"], signal_iso)
        rev_t = rev_hist * conv
        new_mcap = price * shares
        other = ev - mcap - nd
        c = copy.deepcopy(base)
        c["mar"] = [m if y <= ly else None for y, m in zip(model.YEARS, base["mar"])]
        c["rev"] = [r if y <= ly else None for y, r in zip(model.YEARS, base["rev"])]
        c["mkt"] = (price, q["date"], shares, new_mcap, nd, new_mcap + nd + other,
                    rev_t, rev_t * mar / 100, beta)
        comps.append(c)
    if len(comps) < 15:
        raise ReplayError(f"Only {len(comps)} companies could be valued on {signal_iso}")
    a = model.default_assumptions()
    a["LastFY"], a["Basis"] = ly, "FY"
    return model.compute_model(comps, a), ly


# --------------------------------------------------------------------------- replay
def replay(quotes, fx, through: date, missing=()):
    book = Book(quotes)
    names = sorted(quotes)
    calendar = sorted({r["date"] for rows in quotes.values() for r in rows
                       if START.isoformat() <= r["date"] <= through.isoformat()})
    if len(calendar) < 2:
        raise ReplayError("Fewer than two trading sessions since January 2024")
    pre = [r["date"] for rows in quotes.values() for r in rows if r["date"] < START.isoformat()]
    if not pre:
        raise ReplayError("No December 2023 closes for the first signal")
    previous = max(pre)
    hurl = {c["name"]: c.get("hurl") for c in model.COMPANIES}
    trd = {c["name"]: c["trd"] for c in model.COMPANIES}

    cost = STRATEGY["cost"]
    cash, units = STRATEGY["start_capital"], {n: 0.0 for n in names}
    b_cash, b_units = STRATEGY["start_capital"], {}
    curve, decisions, snapshots, events = [], [], [], []
    last_month, last_fy, divs_total = None, None, 0.0

    for day in calendar:
        px, local = {}, {}
        for n in names:
            q = book.last(n, day)
            if q:
                local[n] = q
                px[n] = q["close"] * eur_per_unit(fx, trd[n], day)
        # corporate actions on today's ex-date (as-traded prices)
        for n in names:
            q = book.on(n, day)
            if not q:
                continue
            if q["split"] != 1.0:
                if units[n] > 0:
                    events.append(dict(date=day, type="split", company=n, factor=q["split"],
                                       description=f"{n} stock split {q['split']:g}:1 applied to held shares.",
                                       source_url=None))
                units[n] *= q["split"]
                if n in b_units:
                    b_units[n] *= q["split"]
            if q["dividend"] > 0:
                d_eur = q["dividend"] * eur_per_unit(fx, trd[n], day)
                if units[n] > 0:
                    amount = units[n] * d_eur
                    cash += amount
                    divs_total += amount
                    events.append(dict(date=day, type="dividend", company=n, amount_eur=round(amount, 2),
                                       description=f"{n}: EUR {amount:,.2f} cash dividend collected.",
                                       source_url=None))
                if n in b_units:
                    b_cash += b_units[n] * d_eur

        if not b_units:  # benchmark: equal weight, buy and hold, from the first session
            alloc = b_cash * (1 - cost) / len(px)
            b_units = {n: alloc / px[n] for n in px}
            b_cash = 0.0

        ym = day[:7]
        if ym != last_month:
            results, ly = model_at(previous, book, fx)
            if ly != last_fy:
                events.append(dict(date=day, type="earnings", company=None,
                                   description=f"FY{ly} annual figures now in the model (assumed public from {ly + 1}-03-01).",
                                   source_url=None))
                last_fy = ly
            tradable = [r for r in results if r["name"] in px]
            weights, why = target_weights(tradable)
            value = cash + sum(units[n] * px[n] for n in px)
            investable = value
            for _ in range(14):
                fees = cost * sum(abs(investable * weights.get(n, 0) - units[n] * px.get(n, 0)) for n in names)
                investable = value - fees
            orders = []
            for n in names:
                if n not in px:
                    continue
                desired = investable * weights.get(n, 0) / px[n]
                trade = (desired - units[n]) * px[n]
                if abs(trade) >= 0.01:
                    side = "BUY" if trade > 0 else "SELL"
                    reason = why.get(n, "No longer in the eligible top five")
                    orders.append(dict(company=n, id=HQ[n][3], side=side, eur=round(abs(trade), 2),
                                       shares_delta=round(desired - units[n], 8), price_eur=round(px[n], 6),
                                       price_local=round(local[n]["close"], 6),
                                       fx_to_eur=round(eur_per_unit(fx, trd[n], day), 8),
                                       fee_eur=round(abs(trade) * cost, 4), reason=reason,
                                       source_url=hurl.get(n), report_published_on=f"{ly + 1}-03-01"))
                    events.append(dict(date=day, type="trade", company=n, side=side, eur=round(abs(trade), 2),
                                       description=f"{side} {n} for EUR {abs(trade):,.2f}. {reason}.",
                                       source_url=hurl.get(n), report_published_on=f"{ly + 1}-03-01"))
                units[n] = desired
            cash = value - fees - sum(units[n] * px[n] for n in px)
            decisions.append(dict(date=day, signal_asof=previous, orders=orders, fees_eur=round(fees, 4),
                                  portfolio_weights={k: round(v, 6) for k, v in weights.items()},
                                  source=f"Approximation: FY{ly} annual figures, previous-session closes"))
            snapshots.append(dict(
                date=day, signal_asof=previous,
                companies=[dict(id=HQ[r["name"]][3], name=r["name"], signal=r["signal"], rank=r["rank"],
                                cur=r["cur"], norm=r["norm"], gap=r["gap"], revUp=r["rev_upside"],
                                score=r["score"]) for r in results],
                evidence={n: dict(published_on=f"{ly + 1}-03-01 (assumed)", period_end=f"FY{ly}",
                                  source_url=hurl.get(n)) for n in weights}))
            events.append(dict(date=day, type="rebalance", trade_count=len(orders), source_url=None,
                               description=f"Monthly rebalance on FY{ly} figures: {len(orders)} trades, "
                                           f"EUR {fees:.2f} costs."))
            last_month = ym

        value = cash + sum(units[n] * px[n] for n in px)
        bench = b_cash + sum(u * px[n] for n, u in b_units.items() if n in px)
        if curve and value / curve[-1]["nav"] - 1 <= -0.05:
            events.append(dict(date=day, type="observed_drawdown", severity=round(1 - value / curve[-1]["nav"], 6),
                               description=f"Strategy fell {1 - value / curve[-1]['nav']:.1%} in one session.",
                               source_url=None))
        curve.append(dict(date=day, nav=round(value, 4), bench_nav=round(bench, 4),
                          **{"return": round(value / STRATEGY["start_capital"] - 1, 8)},
                          bench_return=round(bench / STRATEGY["start_capital"] - 1, 8),
                          cash_eur=round(cash, 4),
                          positions=[dict(id=HQ[n][3], name=n, value=round(units[n] * px[n], 4),
                                          weight=round(units[n] * px[n] / value, 8))
                                     for n in names if units[n] > 1e-9 and n in px],
                          carried_quotes=sum(1 for n in px if local[n]["date"] != day)))
        previous = day

    order = {"earnings": 0, "rebalance": 1, "trade": 2, "split": 3, "dividend": 4, "observed_drawdown": 5}
    events.sort(key=lambda e: (e["date"], order.get(e["type"], 6)))
    return {
        "status": "approximate_replay",
        "method": "approximate",
        "from": curve[0]["date"], "through": curve[-1]["date"],
        "validated_inputs": True,
        "approximation_notes": NOTES,
        "missing_price_history": list(missing),
        "dividends_eur": round(divs_total, 2),
        "universe": "Today's 30-company universe: survivorship and selection bias",
        "execution": "Previous-session closes and fiscal years public by 1 March; next-session close; "
                     "0.15% turnover cost; actual dividends and splits",
        "benchmark": "Equal-weight buy-and-hold of the universe, 0.15% entry cost, dividends included",
        "is_investable_track_record": False,
        "is_hypothetical_retrospective": True,
        "last_rebuilt_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "history": curve, "decisions": decisions, "snapshots": snapshots, "events": events,
    }


def write_json(path: Path, obj, compact=True):
    tmp = path.with_suffix(".tmp")
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) if compact else \
        json.dumps(obj, ensure_ascii=False, indent=2)
    tmp.write_text(text + "\n", encoding="utf-8")
    tmp.replace(path)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mock", action="store_true", help="synthetic offline quotes (tests only)")
    ap.add_argument("--output", type=Path, default=OUT)
    ap.add_argument("--status", type=Path, default=STATUS)
    ap.add_argument("--through", type=date.fromisoformat, default=datetime.now(timezone.utc).date())
    args = ap.parse_args()

    status = {}
    if not args.mock:
        from refresh_status import build as strict_build
        status = strict_build()  # strict source-dated engine has priority
        if status.get("status") == "research_backtest_available":
            print("Strict historical replay available; approximation not needed.")
            return
    try:
        quotes, fx, missing = load_market(args.through, mock_download if args.mock else yahoo_download)
        result = replay(quotes, fx, args.through, missing)
    except Exception as exc:
        print(f"Approximate replay not published: {exc}")
        if not args.mock:
            status["approximate_replay"] = f"failed: {exc}"
            write_json(args.status, status, compact=False)
        if args.mock:
            raise
        return
    write_json(args.output, result)
    last = result["history"][-1]
    status.update(status="approximate_replay_available", method="approximate",
                  days=len(result["history"]), rebalance_days=len(result["decisions"]),
                  asof=result["through"], approximation_notes=NOTES, missing_price_history=list(missing))
    status.pop("reason", None)
    status.pop("approximate_replay", None)
    write_json(args.status, status, compact=False)
    print(f"Approximate replay {result['from']} -> {result['through']}: NAV EUR {last['nav']:,.0f} "
          f"({last['return']:+.1%}), benchmark {last['bench_return']:+.1%}, "
          f"{len(result['decisions'])} rebalances, dividends EUR {result['dividends_eur']:,.0f}")


if __name__ == "__main__":
    main()
