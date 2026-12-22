"""The reactive rule when the neighbours have their own load (step 13 of docs/STEPS.md; follows studies.policy --final).

studies.policy --final tests the rule on the final runs whose neighbours carry the same load as cell 0. Here the other
final runs, with neighbours at half and at twice that load, are used as well, on the same 300 synthetic days:
  - fixed ratio: the neighbours always carry 0.5, 1 or 2 times the load of cell 0;
  - independent: each neighbour has a day of its own, with the same mean profile and its own random fluctuation. The
    load ratio then changes at every step. Power and acceptable load are interpolated between the simulated ratios
    (linear in log2 of the ratio, held at 0.5 and 2 outside them), with the mean load of the two neighbours; in the
    runs both carry the same load. As a bound, the same days with the more loaded neighbour and the next simulated
    ratio up.
The rule is the chosen one (every 5 minutes, 50% margin) with three sets of acceptable loads:
  - "same load": those of neighbours at the same load (the rule of studies.policy);
  - "cautious": those of neighbours at twice the load, whatever they carry;
  - "shared": those of the ratio measured in the previous step, so the cells must tell each other their load.

Approximation: this combines finished runs of constant load, NS-3 does not simulate the changes of load. In the runs
the neighbours pick their chains with the rule of run_campaign.sh, for their own load.

Output: results/policy_neighbours.csv. Needs studies.final first.
Run from analysis/:  ../.venv/bin/python -m studies.policy_neighbours
"""
import numpy as np
import pandas as pd

from lib import paths
from studies import policy
from studies.daily import half_ci

RATIOS = {"x0.5": 0.5, "x1": 1.0, "x2": 2.0}       # folder of studies.final -> neighbour load / load of cell 0
CHAINS = policy.CHAINS
MARGIN = 0.5
policy.MAX_MBPS = 150                              # highest load of the final campaign, as in studies.policy --final


def tables():
    """Per ratio, the final campaign indexed by load and chains. Below 10 Mbit/s only the same load was simulated:
    those rows are used for every ratio (the neighbours are almost silent there)."""
    final = pd.read_csv(paths.RESULTS / "final.csv")
    low = final[(final.factor == "x1") & (final.load < 10)]
    out = {}
    for factor in RATIOS:
        rows = final[final.factor == factor]
        out[factor] = (rows if factor == "x1" else pd.concat([low, rows])).set_index(["load", "chains"]).sort_index()
    return out


def acceptable_loads(table):
    """Highest load of each number of chains with acceptable QoS, every lower simulated load acceptable too."""
    limits = {}
    for chains in CHAINS:
        ok = table.xs(chains, level="chains").ok.astype(bool).sort_index()
        good = ok.index[ok.cummin()]
        limits[chains] = good.max() if len(good) else 0
    return limits


def at_ratio(values, ratio):
    """Interpolate values (one array or number per simulated ratio) at the ratio of each step."""
    x = np.clip(np.log2(ratio), -1, 1)
    low, same, high = (np.broadcast_to(v, ratio.shape) for v in values)
    return np.where(x < 0, same + x * (same - low), same + x * (high - same))


def watts(table, load, chains):
    """Power with symbol shutdown of the chains in use, linear between the simulated loads."""
    out = np.zeros(load.shape)
    for a in CHAINS:
        curve = table.xs(a, level="chains").piovesan
        out += np.where(chains == a, np.interp(load, curve.index, curve), 0)
    return out


def watts_always_on(table, load):
    """Power of 64 chains without symbol shutdown (final.csv gives the saving against it)."""
    row = table.xs(64, level="chains")
    return np.interp(load, row.index, row.piovesan / (1 - row.saving / 100))


def previous(x):
    """Value of the previous step (the day wraps around midnight, as in studies.policy)."""
    return np.roll(x, 1, axis=1)


def evaluate(name, load, ratio, data, limits):
    """One row per way of choosing the chains, for days of load whose neighbours carry ratio times that load."""
    true = {a: at_ratio([limits[f][a] for f in RATIOS], ratio) for a in CHAINS}      # what each step really carries
    shared = {a: previous(true[a]) for a in CHAINS}
    chosen = {"oracle": policy.choose(load, true),
              "rule, same load": policy.choose(previous(load), limits["x1"], MARGIN),
              "rule, cautious": policy.choose(previous(load), limits["x2"], MARGIN),
              "rule, shared": policy.choose(previous(load), shared, MARGIN)}
    always_on = at_ratio([watts_always_on(data[f], load) for f in RATIOS], ratio).sum(1)
    saturated = load > true[64]
    rows = []
    for policy_name, chains in chosen.items():
        power = at_ratio([watts(data[f], load, chains) for f in RATIOS], ratio).sum(1)
        too_few = np.zeros(load.shape, bool)
        for a in CHAINS:
            too_few |= (chains == a) & (load > true[a])
        saving, violation = 100 * (1 - power / always_on), 100 * (too_few & ~saturated).mean(1)
        rows.append(dict(neighbours=name, policy=policy_name, saving=saving.mean(), saving_ci=half_ci(saving),
                         violation_pct=violation.mean(), violation_ci=half_ci(violation),
                         saturated_pct=100 * saturated.mean(), mean_chains=chains.mean()))
    return rows


if __name__ == "__main__":
    pd.set_option("display.width", 200)
    data = tables()
    limits = {factor: acceptable_loads(table) for factor, table in data.items()}
    print("acceptable load per chains [Mbit/s]:", {f: {a: int(v) for a, v in x.items()} for f, x in limits.items()})

    load = policy.days(np.random.default_rng(1), policy.DAYS)                 # the days of studies.policy
    rng = np.random.default_rng(2)
    neighbours = np.stack([policy.days(rng, policy.DAYS) for _ in range(2)])
    mean_ratio, max_ratio = neighbours.mean(0) / load, neighbours.max(0) / load
    print(f"independent neighbours: mean load ratio above 1 in {100 * (mean_ratio > 1).mean():.0f}% of the steps, "
          f"outside 0.5-2 in {100 * ((mean_ratio < .5) | (mean_ratio > 2)).mean():.1f}%, "
          f"more loaded neighbour above 2 in {100 * (max_ratio > 2).mean():.1f}%")

    rows = []
    for factor, ratio in RATIOS.items():
        rows += evaluate(f"fixed {factor}", load, np.full(load.shape, ratio), data, limits)
    rows += evaluate("independent", load, mean_ratio, data, limits)
    next_ratio = np.select([max_ratio <= .5, max_ratio <= 1], [.5, 1.], 2.)
    rows += evaluate("independent, bound", load, next_ratio, data, limits)
    result = pd.DataFrame(rows)
    result.to_csv(paths.RESULTS / "policy_neighbours.csv", index=False)
    print(result.round(2).to_string(index=False))
