# AWS Cost Optimization & FinOps — How Much Does a Leak Cost Before Anyone Notices?

![AWS](https://img.shields.io/badge/AWS-FinOps-orange?logo=amazon-aws&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python&logoColor=white)
![Simulation](https://img.shields.io/badge/Monte%20Carlo-2000%20trials-brightgreen)
![License](https://img.shields.io/badge/license-MIT-lightgrey)

> Think of a cloud bill like a water bill. It rarely explodes — it *leaks*: one forgotten database still running, one disk nobody detached, one dev account nobody turned off. The expensive question is not "is there a leak?" but "**how many days does it run before somebody notices?**" This repo measures exactly that.

## TL;DR

- A leak of **$18/day on a $120/day baseline (+15%)** costs **$1,098** if you only find it on the 90-day invoice, **$227** with a weekly human review, and **$95** with a daily automated guard at a 10% threshold (Monte Carlo, 2,000 trials — reproduce with `python finops_guard.py --simulate`).
- **The threshold must be smaller than the leak.** A 20% alert threshold *never* catches a +15% leak (99.8% of trials) — no matter how often you check. This repo's guard originally defaulted to 20%; the simulation is why it now defaults to **10%**.
- FinOps (the practice of treating cloud spend like an engineering metric) is a loop: **see it → attribute it → fix it → prove it.** Tagging, commitment discounts, and rightsizing below are the "fix it" half; the guard is the "see it early" half.

## The research question

> A forgotten resource starts costing a fixed amount per day on top of a normal, noisy baseline. How much money escapes before a week-over-week anomaly check notices — and how does that depend on the alert threshold and check frequency?

**In plain words:** imagine your daily cloud spend normally wobbles around $120. One day someone leaves a test database running and spend quietly becomes ~$138/day. Nothing breaks, no alarm sounds by itself. A guard script compares "this week's total vs last week's total" and complains if the jump exceeds a threshold you pick. Pick the threshold too high and the leak hides under it forever; pick it too low and normal wobble triggers false alarms. We simulate both sides of that trade-off.

## Method

`finops_guard.py --simulate` runs a Monte Carlo simulation (the same experiment repeated thousands of times with different random noise, so the result is a distribution, not one lucky run):

| Parameter | Value |
|---|---|
| Baseline spend | $120/day, Gaussian noise σ = 3% |
| Leak | +$18/day (+15%), starting day 30 |
| Horizon | 120 days |
| Trials | 2,000 per strategy |
| Detection rule | rolling 7-day sum vs prior 7-day sum ≥ threshold |
| Strategies | no guard (found at day 90), weekly human review @10%, daily guard @5/10/15/20/30% |

False alarms are measured separately on a clean, leak-free account: how many alarm-days per 30 days does each threshold produce from noise alone?

## Findings

| Strategy | Median detection delay | Mean leaked | Never caught |
|---|---:|---:|---:|
| No guard (90-day invoice) | 60 d | **$1,098** | — |
| Weekly human review, 10% | 7 d | $227 | 5.5% |
| Daily guard, 5% | 2 d | **$51** | 0.0% |
| Daily guard, 10% | 4 d | $95 | 0.1% |
| Daily guard, 15% | 90 d | $903 | 51.5% |
| Daily guard, 20% | 90 d | $1,634 | 99.8% |
| Daily guard, 30% | 90 d | $1,638 | 100.0% |

False alarms on a clean account: **0.04 alarm-days/month at 5%**, and effectively zero at 10% and above — because comparing *weekly sums* averages out daily noise (the standard deviation of a 7-day sum is far smaller, relatively, than a single day's).

Three things worth internalising:

1. **Threshold < leak size, or you are blind.** A +15% leak can only ever push the week-over-week ratio to +15%, and only briefly (once both weeks contain the leak, the ratio falls back to ~0%). A 20% threshold is mathematically incapable of seeing it. The detection *window* is about one week wide — miss it and the leak becomes the new normal.
2. **Frequency beats cleverness.** The same 10% rule run weekly instead of daily leaks 2.4× more ($227 vs $95) and misses 5.5% of leaks entirely, because a weekly check can land after the one-week window has closed.
3. **Weekly aggregation makes low thresholds safe.** At 3% daily noise, even a 5% threshold almost never false-alarms. Real accounts have weekend seasonality (see Limitations), which is why 10% is the recommended default rather than 5%.

## Architecture

![FinOps architecture](architecture.svg)

The loop, in plain words first: **Inform** = make spend visible and attributable (who owns this dollar?). **Optimize** = pay less for the same work (commitments, Spot, rightsizing, storage tiers). **Operate** = guardrails that catch the next leak early (Budgets, anomaly detection, this repo's guard in CI/cron) and a weekly review of unit economics — cost *per order / per user*, not just total cost, because a growing bill is fine if the business grows faster.

## The guard: `finops_guard.py`

Live mode pulls the last N days of cost by service from AWS Cost Explorer, flags services whose week-over-week spend jumped past the threshold, and can create an AWS Budget alert. Exit code is non-zero when anomalies are found, so it drops straight into CI or cron.

```bash
python finops_guard.py --simulate                 # the study above, no AWS needed
python finops_guard.py --threshold 10 --days 14   # live check (needs boto3 + credentials)
python finops_guard.py --create-budget --budget-limit 5000
```

```python
from finops_guard import CostGuard

guard = CostGuard(profile="finops", threshold_pct=10.0)
for a in guard.find_anomalies(days=14):
    print(f"🚨 {a.service}: ${a.last_week:.2f} → ${a.this_week:.2f} ({a.change_pct:+.1f}%)")
guard.ensure_budget("monthly-guardrail", limit_usd=5000)  # alert at 80% actual
```

Two correctness fixes worth noting (both were bugs in the first version):

- **Pagination:** Cost Explorer returns a `NextPageToken` when there are many services; ignoring it silently drops the tail of the list.
- **Zero-fill:** a service with no usage on a day is absent from that day's groups. Appending only present days shifts later values into the wrong week, so the comparison silently compares misaligned days. Each service now gets one slot per calendar day, defaulting to `0.0`.

## Optimize: the "fix it" half

### Purchase options — which commitment fits?

| | On-Demand | Spot | Reserved Instances | Savings Plans |
|---|---|---|---|---|
| Discount vs On-Demand | 0% | up to **90%** | up to **72%** | up to **72%** |
| Interruptible? | No | **Yes** | No | No |
| Commitment | None | None | 1 or 3 yr, per instance | 1 or 3 yr, per $/hr |
| Best for | Spiky / unknown | Batch, fault-tolerant | Stable single instance family | Steady compute **across** services |

Plain-words version: On-Demand is the taxi meter. A Savings Plan is a monthly transit pass — cheaper per ride, but you pay whether you ride or not, so only buy it for the baseline you *always* use. Spot is a standby ticket: very cheap, but you can be bumped. **Rule of thumb:** cover the steady baseline with Compute Savings Plans (they apply across EC2, Fargate, and Lambda), run anything that can die and retry on Spot, keep On-Demand for true unpredictability.

### S3 storage classes — pay for how often you look

| Class | $/GB-mo (us-east-1, approx) | Retrieval fee | Min. storage |
|---|---|---|---|
| S3 Standard | ~$0.023 | none | — |
| S3 Intelligent-Tiering | ~$0.023 + monitoring | none | — |
| S3 Standard-IA | ~$0.0125 | per GB | 30 days |
| S3 Glacier Instant | ~$0.004 | per GB | 90 days |
| S3 Glacier Deep Archive | ~$0.00099 | per GB (hours) | 180 days |

One Lifecycle rule moving untouched objects `Standard → Intelligent-Tiering → Glacier` is the single highest-ROI click in S3 — like moving boxes you never open from a rented room to a warehouse.

### Tagging — the boring part that pays

| Tag key | Example | Why it matters |
|---|---|---|
| `Owner` | `team-platform` | someone to call when spend spikes |
| `Environment` | `prod` / `dev` / `staging` | kill dev on weekends |
| `Project` | `checkout-v2` | showback per initiative |
| `CostCenter` | `CC-1042` | finance speaks this language |

Enable them as **cost allocation tags** in the Billing console, or they stay invisible in Cost Explorer. Enforce with an SCP: deny `ec2:RunInstances` when required tags are missing. No tags → no attribution → the leak has no owner.

## The 30/60/90 quick wins

**Day 1–30 (stop the bleeding)**
- [ ] Turn on Cost Explorer + CUR export to S3
- [ ] Delete unattached EBS volumes & old snapshots
- [ ] Right-size anything Compute Optimizer flags "Over-provisioned"
- [ ] Add Lifecycle rules to your 3 biggest buckets
- [ ] Run the guard daily at a 10% threshold

**Day 31–60 (commit smart)**
- [ ] Buy Compute Savings Plans for your stable baseline
- [ ] Move batch workloads to Spot (EC2 ASG + EMR + Batch)
- [ ] Graviton migration for stateless services (~20% cheaper per perf)

**Day 61–90 (make it stick)**
- [ ] AWS Budgets + Anomaly Detection alerts → Slack
- [ ] Weekly FinOps review with unit economics ($ per order, $ per user)
- [ ] `finops_guard.py` in CI — fail the build on anomaly

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Guard never fires, bill keeps growing | Threshold ≥ leak size (see Findings). Lower it below the smallest leak you care about. |
| A service is missing from results | Cost Explorer data lags ~24h; brand-new services appear late. Also check IAM `ce:GetCostAndUsage`. |
| False alarms every Monday | Weekend seasonality — dev/test spend drops Sat–Sun, so week-over-week windows misalign. Compare full Mon–Sun weeks, or raise the threshold to 15% for that account. |
| Budget alert never arrives | Budget notifications go to the configured email only; confirm the address in `ensure_budget` and check spam. Budgets evaluate a few times a day, not in real time. |
| Numbers differ from the invoice | Blended vs unblended cost, taxes, credits, and refunds. The guard uses BlendedCost for trend detection, not accounting. |

## Limitations

- The simulation uses smooth Gaussian noise. Real spend has weekday/weekend seasonality, deployments, and one-off spikes, all of which raise false alarms at low thresholds — hence 10%, not 5%, as the default.
- One leak, fixed size, starting on a known day. Real leaks ramp (a growing log bucket) or step repeatedly.
- Detection is modelled as instant once the rule fires; in practice Cost Explorer data lags about a day, adding roughly one leak-day (~$18 here) to every strategy.
- Discount and S3 figures are approximate us-east-1 list prices and change over time; check current pricing before committing.

## References

- AWS Cost Explorer — https://aws.amazon.com/aws-cost-management/aws-cost-explorer/
- AWS Budgets — https://aws.amazon.com/aws-cost-management/aws-budgets/
- AWS Savings Plans — https://aws.amazon.com/savingsplans/
- FinOps Foundation, *FinOps Framework* (Inform / Optimize / Operate) — https://www.finops.org/framework/
- AWS Well-Architected Framework, Cost Optimization Pillar — https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/welcome.html
