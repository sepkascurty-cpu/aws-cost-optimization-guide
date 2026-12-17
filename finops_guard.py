"""
finops_guard.py — lightweight AWS cost anomaly guard.

Pulls the last N days of cost by service from AWS Cost Explorer,
flags services whose week-over-week spend jumped past a threshold,
and can create an AWS Budget alert as a guardrail.

Usage:
    python finops_guard.py --threshold 10 --days 14
    python finops_guard.py --create-budget --budget-limit 5000
    python finops_guard.py --simulate        # no AWS account needed

The --simulate mode is a Monte Carlo study of the question this repo
asks: a forgotten resource starts leaking a fixed $/day on top of a
noisy baseline — how much money escapes before a week-over-week
anomaly guard with a given threshold notices, and how often does that
threshold cry wolf on a clean account? It needs no boto3 and no
credentials, so the numbers in the README are reproducible anywhere.

Requires (live mode only): boto3, AWS credentials with
ce:GetCostAndUsage and budgets:*
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass
class Anomaly:
    service: str
    last_week: float
    this_week: float
    change_pct: float


class CostGuard:
    def __init__(self, profile: str | None = None, region: str = "us-east-1",
                 threshold_pct: float = 10.0) -> None:
        import boto3  # lazy: import only when actually used

        session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        # Cost Explorer is a global service; us-east-1 is the standard endpoint.
        self.ce = session.client("ce", region_name="us-east-1")
        self.budgets = session.client("budgets", region_name=region)
        self.sts = session.client("sts", region_name=region)
        self.threshold_pct = threshold_pct

    def _daily_cost_by_service(self, start: date, end: date) -> dict[str, list[float]]:
        """Return {service: [daily blended costs]} for the window.

        Two correctness details matter here:

        * Pagination — Cost Explorer returns a NextPageToken when there
          are many services; ignoring it silently drops the tail.
        * Zero-fill — a service with no usage on a day is simply absent
          from that day's Groups. Appending only present days shifts
          every later value one slot earlier, so "last week vs this
          week" would compare misaligned days. Each service therefore
          gets a slot per calendar day, defaulting to 0.0.
        """
        n_days = (end - start).days
        series: dict[str, list[float]] = {}
        token: str | None = None
        while True:
            kwargs: dict = {
                "TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()},
                "Granularity": "DAILY",
                "Metrics": ["BlendedCost"],
                "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"}],
            }
            if token:
                kwargs["NextPageToken"] = token
            resp = self.ce.get_cost_and_usage(**kwargs)
            for i, day in enumerate(resp.get("ResultsByTime", [])):
                for g in day.get("Groups", []):
                    svc = g["Keys"][0]
                    amt = float(g["Metrics"]["BlendedCost"]["Amount"])
                    series.setdefault(svc, [0.0] * n_days)[i] = amt
            token = resp.get("NextPageToken")
            if not token:
                return series

    def find_anomalies(self, days: int = 14) -> list[Anomaly]:
        """Compare this week vs last week per service; flag big jumps."""
        if days % 2:
            raise ValueError("days must be even so weeks split cleanly")
        end = date.today()
        start = end - timedelta(days=days)
        series = self._daily_cost_by_service(start, end)
        half = days // 2
        out: list[Anomaly] = []
        for svc, daily in series.items():
            if len(daily) < days:
                continue  # partial data — skip rather than mislead
            last_wk, this_wk = sum(daily[:half]), sum(daily[half:])
            if last_wk <= 0:
                change = float("inf") if this_wk > 0 else 0.0
            else:
                change = (this_wk - last_wk) / last_wk * 100
            if change >= self.threshold_pct:
                out.append(Anomaly(svc, last_wk, this_wk, change))
        return sorted(out, key=lambda a: a.change_pct, reverse=True)

    def ensure_budget(self, name: str, limit_usd: float,
                      alert_at_pct: float = 80.0) -> str:
        """Create (or confirm) a monthly cost budget with an actual-spend alert."""
        account_id = self.sts.get_caller_identity()["Account"]
        try:
            self.budgets.create_budget(
                AccountId=account_id,
                Budget={
                    "BudgetName": name,
                    "BudgetLimit": {"Amount": str(limit_usd), "Unit": "USD"},
                    "CostTypes": {"IncludeTax": True, "IncludeSubscription": True,
                                  "UseBlended": False},
                    "TimeUnit": "MONTHLY",
                    "BudgetType": "COST",
                },
                NotificationsWithSubscribers=[{
                    "Notification": {
                        "NotificationType": "ACTUAL",
                        "ComparisonOperator": "GREATER_THAN",
                        "Threshold": alert_at_pct,
                        "ThresholdType": "PERCENTAGE",
                    },
                    "Subscribers": [{"SubscriptionType": "EMAIL",
                                     "Address": "finops@example.com"}],
                }],
            )
            return f"created budget '{name}' (${limit_usd:,.0f}/mo, alert at {alert_at_pct:.0f}%)"
        except Exception as exc:  # noqa: BLE001 — surface AWS errors plainly
            if "already exists" in str(exc).lower() or "Duplicate" in type(exc).__name__:
                return f"budget '{name}' already exists — nothing to do"
            raise


# ---------------------------------------------------------------------------
# Simulation: how much does a leak cost before the guard notices?
# ---------------------------------------------------------------------------

def _detect_day(daily: list[float], leak_start: int, threshold_pct: float,
                check_every: int = 1) -> int | None:
    """First day >= leak_start where rolling 7d vs prior 7d jumps past
    the threshold. Checks run every `check_every` days (1 = daily cron,
    7 = a human doing a weekly review)."""
    for day in range(leak_start, len(daily)):
        if (day - leak_start) % check_every:
            continue
        this_wk = sum(daily[day - 6:day + 1])
        last_wk = sum(daily[day - 13:day - 6])
        if last_wk > 0 and (this_wk - last_wk) / last_wk * 100 >= threshold_pct:
            return day
    return None


def simulate(trials: int = 2000, seed: int = 42) -> None:
    """Monte Carlo: baseline $120/day with 3% daily noise; on day 30 a
    forgotten resource starts leaking $18/day (+15%). For each guard
    threshold, measure detection delay and leaked dollars; separately,
    measure false alarms on a clean (leak-free) account."""
    import random
    import statistics

    baseline, leak, leak_start, horizon = 120.0, 18.0, 30, 120
    rng = random.Random(seed)

    def make_series(with_leak: bool) -> list[float]:
        return [
            max(0.0, rng.gauss(baseline, baseline * 0.03))
            + (leak if with_leak and d >= leak_start else 0.0)
            for d in range(horizon)
        ]

    print(f"Baseline ${baseline:.0f}/day, noise 3%, leak ${leak:.0f}/day "
          f"from day {leak_start}, {trials} trials per row\n")
    print(f"{'strategy':<28}{'median delay':>13}{'mean leaked':>13}"
          f"{'never caught':>14}")
    strategies = [
        ("no guard (90-day invoice)", None, None),
        ("weekly human review, 10%", 10.0, 7),
        ("daily guard, 5%", 5.0, 1),
        ("daily guard, 10%", 10.0, 1),
        ("daily guard, 15%", 15.0, 1),
        ("daily guard, 20%", 20.0, 1),
        ("daily guard, 30%", 30.0, 1),
    ]
    for name, threshold, every in strategies:
        delays, leaked, missed = [], [], 0
        for _ in range(trials):
            daily = make_series(with_leak=True)
            if threshold is None:
                detect = 90  # someone finally reads the quarterly invoice
            else:
                detect = _detect_day(daily, leak_start, threshold, every)
            if detect is None:
                missed += 1
                detect = horizon
            delays.append(detect - leak_start)
            leaked.append(leak * (detect - leak_start + 1))
        print(f"{name:<28}{statistics.median(delays):>11.0f} d"
              f"{'$' + format(statistics.mean(leaked), ',.0f'):>13}"
              f"{missed / trials:>13.1%}")

    print("\nFalse alarms on a clean account (no leak), per 30 days:")
    for threshold in (5.0, 10.0, 15.0, 20.0):
        alarms = 0
        for _ in range(trials):
            daily = make_series(with_leak=False)
            # count distinct alarm days after the 14-day warm-up
            alarms += sum(
                1 for day in range(14, horizon)
                if (sum(daily[day - 6:day + 1]) - sum(daily[day - 13:day - 6]))
                / sum(daily[day - 13:day - 6]) * 100 >= threshold
            )
        per_month = alarms / trials / (horizon - 14) * 30
        print(f"  threshold {threshold:>4.0f}%: {per_month:.2f} alarm-days/month")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="AWS cost anomaly guard")
    p.add_argument("--profile", default=None, help="AWS CLI profile name")
    p.add_argument("--threshold", type=float, default=10.0,
                   help="WoW increase %% that counts as an anomaly")
    p.add_argument("--days", type=int, default=14, help="lookback window (even number)")
    p.add_argument("--create-budget", action="store_true",
                   help="create a monthly guardrail budget")
    p.add_argument("--budget-limit", type=float, default=5000.0)
    p.add_argument("--budget-name", default="monthly-guardrail")
    p.add_argument("--simulate", action="store_true",
                   help="run the leak-detection Monte Carlo (no AWS needed)")
    args = p.parse_args(argv)

    if args.simulate:
        simulate()
        return 0

    guard = CostGuard(profile=args.profile, threshold_pct=args.threshold)
    anomalies = guard.find_anomalies(days=args.days)
    if not anomalies:
        print(f"✅ No service jumped more than {args.threshold:.0f}% week-over-week.")
    else:
        print(f"🚨 {len(anomalies)} anomal{'y' if len(anomalies) == 1 else 'ies'} detected:")
        for a in anomalies:
            print(f"   {a.service}: ${a.last_week:,.2f} → ${a.this_week:,.2f} "
                  f"({a.change_pct:+.1f}%)")

    if args.create_budget:
        print(guard.ensure_budget(args.budget_name, args.budget_limit))

    return 1 if anomalies else 0


if __name__ == "__main__":
    sys.exit(main())
