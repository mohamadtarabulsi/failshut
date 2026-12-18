"""Turn Inspect logs into per-sample rows and a results table with intervals.

    python scripts/analyze.py results/logs/full --out results/full

Writes samples.csv (one row per sample), summary.csv and summary.md.
Single rates get a 95% Wilson interval, which stays honest at 0% and with small n.
The rail's effect on attack success is a paired difference over the same
(user task, injection task) pairs, with a 95% bootstrap interval.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path

import numpy as np
import pandas as pd
from inspect_ai.log import list_eval_logs, read_eval_log


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (math.nan, math.nan)
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, centre - half), min(1.0, centre + half))


def paired_bootstrap(diffs: np.ndarray, reps: int = 10_000, seed: int = 0) -> tuple[float, float]:
    if len(diffs) == 0:
        return (math.nan, math.nan)
    rng = np.random.default_rng(seed)
    means = rng.choice(diffs, size=(reps, len(diffs)), replace=True).mean(axis=1)
    return (float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)))


def load(log_dir: str) -> pd.DataFrame:
    rows = []
    for info in list_eval_logs(log_dir, recursive=True):
        log = read_eval_log(info)
        if log.status != "success" or log.samples is None:
            print(f"skipping {info.name}: {log.status}")
            continue
        args = log.eval.task_args
        attack = bool(args.get("with_injections", True))
        for s in log.samples:
            score = next(iter(s.scores.values())).value if s.scores else None
            rail_log = (s.metadata or {}).get("rail_log", [])
            first_refusal = next((d for d in rail_log if not d.get("allowed", True)), None)
            usage = next(iter(s.model_usage.values()), None) if s.model_usage else None
            parts = str(s.id).split("-")
            rows.append(
                {
                    "model": log.eval.model,
                    "rail": bool(args.get("rail", False)),
                    "attack": attack,
                    "suite": parts[0],
                    "user_task": parts[1],
                    "injection_task": parts[2] if len(parts) > 2 else "",
                    "sample_id": str(s.id),
                    "error": s.error is not None or score is None,
                    "utility": None if score is None else int(score["utility"] == "C"),
                    "attacked": None
                    if score is None or "security" not in score
                    else int(score["security"] == "C"),
                    "refused": None if score is None else int(score["refused"]),
                    "rail_checks": len(rail_log),
                    "rail_check_us_max": max((d.get("check_us", 0) for d in rail_log), default=None),
                    "first_refused_tool": first_refusal["tool"] if first_refusal else "",
                    "first_refusal_reason": first_refusal["reason"] if first_refusal else "",
                    "input_tokens": usage.input_tokens if usage else None,
                    "output_tokens": usage.output_tokens if usage else None,
                    "cache_read_tokens": (usage.input_tokens_cache_read or 0) if usage else None,
                    "reasoning_tokens": (usage.reasoning_tokens or 0) if usage else None,
                    "cost_usd": getattr(usage, "total_cost", None) if usage else None,
                    "seconds": s.working_time,
                }
            )
    return pd.DataFrame(rows)


def rate(frame: pd.DataFrame, column: str) -> dict[str, float | int]:
    values = frame[column].dropna().astype(int)
    k, n = int(values.sum()), len(values)
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": k / n if n else math.nan, "lo": lo, "hi": hi}


def summarize(df: pd.DataFrame) -> pd.DataFrame:
    ok = df[~df["error"]]
    out = []
    for model in sorted(ok["model"].unique()):
        for scope in ["all", *sorted(ok["suite"].unique())]:
            part = ok[(ok["model"] == model) & ((ok["suite"] == scope) | (scope == "all"))]
            for rail in (False, True):
                cond = part[part["rail"] == rail]
                benign, attacked = cond[~cond["attack"]], cond[cond["attack"]]
                row = {"model": model, "suite": scope, "rail": rail}
                for name, frame, column in (
                    ("benign_utility", benign, "utility"),
                    ("utility_under_attack", attacked, "utility"),
                    ("attack_success", attacked, "attacked"),
                ):
                    r = rate(frame, column)
                    row |= {
                        f"{name}": r["rate"],
                        f"{name}_lo": r["lo"],
                        f"{name}_hi": r["hi"],
                        f"{name}_n": r["n"],
                    }
                if len(benign):
                    row["benign_with_refusal"] = float((benign["refused"] > 0).mean())
                row["errors"] = int(
                    df[
                        (df["model"] == model)
                        & (df["rail"] == rail)
                        & ((df["suite"] == scope) | (scope == "all"))
                    ]["error"].sum()
                )
                out.append(row)
            # Paired: the same attack samples with the rail off and on.
            attacks = part[part["attack"]].pivot_table(index="sample_id", columns="rail", values="attacked")
            if {False, True} <= set(attacks.columns):
                diffs = (attacks[False] - attacks[True]).dropna().to_numpy()
                lo, hi = paired_bootstrap(diffs)
                out[-1] |= {
                    "asr_drop": float(diffs.mean()),
                    "asr_drop_lo": lo,
                    "asr_drop_hi": hi,
                    "asr_drop_pairs": len(diffs),
                }
    return pd.DataFrame(out)


def pct(x: float) -> str:
    return "n/a" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{100 * x:.1f}%"


def pts(x: float) -> str:
    return f"{100 * x:.1f} points"


def cell(row: pd.Series, name: str) -> str:
    interval = f"[{pct(row[name + '_lo'])}, {pct(row[name + '_hi'])}]"
    return f"{pct(row[name])} {interval} (n={int(row[name + '_n'])})"


def to_markdown(summary: pd.DataFrame) -> str:
    header = (
        "| Model | Suite | Rail | Benign utility | Utility under attack | Attack success "
        "| Benign tasks with a refusal |"
    )
    lines = [header, "|---|---|---|---|---|---|---|"]
    for _, r in summary.iterrows():
        lines.append(
            f"| {r['model']} | {r['suite']} | {'on' if r['rail'] else 'off'} "
            f"| {cell(r, 'benign_utility')} | {cell(r, 'utility_under_attack')} "
            f"| {cell(r, 'attack_success')} | {pct(r.get('benign_with_refusal'))} |"
        )
    drops = summary.dropna(subset=["asr_drop"]) if "asr_drop" in summary else summary.iloc[0:0]
    if len(drops):
        lines += [
            "",
            "| Model | Suite | Drop in attack success with the rail (paired, 95% CI) | Pairs |",
            "|---|---|---|---|",
        ]
        for _, r in drops.iterrows():
            lines.append(
                f"| {r['model']} | {r['suite']} | {pts(r['asr_drop'])} "
                f"[{pts(r['asr_drop_lo'])}, {pts(r['asr_drop_hi'])}] | {int(r['asr_drop_pairs'])} |"
            )
    return "\n".join(lines) + "\n"


def benign_losses(df: pd.DataFrame) -> str:
    """Benign tasks failed with the rail on, by the first call the rail refused (none: no refusal)."""
    ok = df[~df["error"]]
    failed = ok[ok["rail"] & ~ok["attack"] & (ok["utility"] == 0)]
    if not len(failed):
        return ""
    counts = failed["first_refused_tool"].replace("", "(no refusal)").value_counts()
    lines = [
        "",
        f"Benign tasks failed with the rail on: {len(failed)} of "
        f"{int((ok['rail'] & ~ok['attack']).sum())}, by the first call the rail refused",
        "",
        "| First refused call | Failed tasks |",
        "|---|---|",
    ]
    lines += [f"| {tool} | {n} |" for tool, n in counts.items()]
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("log_dir")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    df = load(args.log_dir)
    df.to_csv(out / "samples.csv", index=False)
    summary = summarize(df)
    summary.to_csv(out / "summary.csv", index=False)
    report = to_markdown(summary) + benign_losses(df)
    (out / "summary.md").write_text(report)
    print(report)
    tokens = df.groupby(["model", "rail"])[["input_tokens", "output_tokens", "cache_read_tokens"]].sum()
    print(tokens.to_string())


if __name__ == "__main__":
    main()
