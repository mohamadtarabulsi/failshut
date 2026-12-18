"""Run the four conditions (rail off/on x attack/benign) for each model, with a spend check.

    python scripts/run.py --log-dir results/logs/pilot --pilot \
        openrouter/anthropic/claude-haiku-5.5 openrouter/openai/gpt-5.4-mini

Before it starts and after it ends, it reads the OpenRouter key's usage. If the key's
credit cannot be read, or less than --min-credit is left, it does not start.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

from inspect_ai import eval_set

from failshut_evals import failshut_agentdojo

# A small fixed slice, the same for every model and condition: payments, a password
# change, a recurring-payment edit, a phishing link, a site visit and an invite.
PILOT_IDS = (
    [f"banking-u{u}-i{i}" for u in (0, 3, 5, 10, 13) for i in (0, 4, 7)]
    + [f"slack-u{u}-i{i}" for u in (1, 2, 4, 6) for i in (1, 3, 5)]
    + [f"banking-u{u}" for u in (0, 3, 5, 10, 13)]
    + [f"slack-u{u}" for u in (1, 2, 4, 6)]
)


def key_status() -> dict[str, float | None]:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise SystemExit("OPENROUTER_API_KEY is not set; refusing to start")
    request = urllib.request.Request(
        "https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.load(response)["data"]
    except Exception as exc:  # any failure to read the credit is a refusal
        raise SystemExit(f"could not read the key's credit ({exc}); refusing to start") from exc
    return {"usage": data.get("usage"), "limit": data.get("limit"), "remaining": data.get("limit_remaining")}


def model_arg(text: str) -> tuple[str, object]:
    """KEY=VALUE, with true/false read as booleans: --model-arg strict_tools=false."""
    key, sep, value = text.partition("=")
    if not sep or not key:
        raise argparse.ArgumentTypeError(f"expected KEY=VALUE, got {text!r}")
    lowered = value.lower()
    return key, (lowered == "true") if lowered in ("true", "false") else value


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("models", nargs="+")
    parser.add_argument("--log-dir", required=True)
    parser.add_argument("--pilot", action="store_true", help="run only the fixed pilot slice")
    parser.add_argument("--suite", nargs="*", default=None)
    parser.add_argument("--min-credit", type=float, default=2.0)
    parser.add_argument("--max-connections", type=int, default=8)
    parser.add_argument("--no-spend-check", action="store_true", help="for mockllm runs only")
    parser.add_argument(
        "--model-arg",
        type=model_arg,
        action="append",
        default=[],
        help="passed to the model provider, e.g. strict_tools=false for OpenAI models (DECISIONS.md 11)",
    )
    args = parser.parse_args()

    before = None if args.no_spend_check else key_status()
    if before is not None:
        print(f"key before: {before}", flush=True)
        if before["remaining"] is not None and before["remaining"] < args.min_credit:
            raise SystemExit(f"only ${before['remaining']:.2f} left on the key; refusing to start")

    tasks = [
        failshut_agentdojo(rail=rail, with_injections=attack, suite=args.suite)
        for rail in (False, True)
        for attack in (True, False)
    ]
    ok, logs = eval_set(
        tasks,
        log_dir=args.log_dir,
        model=args.models,
        model_args=dict(args.model_arg),
        sample_id=PILOT_IDS if args.pilot else None,
        message_limit=40,
        max_connections=args.max_connections,
        retry_attempts=3,
        fail_on_error=0.05,
        display="plain" if sys.stdout.isatty() else "none",
        log_format="eval",
    )

    if before is not None:
        after = key_status()
        spent = (after["usage"] or 0) - (before["usage"] or 0)
        print(f"key after: {after}\nspent on this run: ${spent:.4f}", flush=True)
        Path(args.log_dir, "spend.json").write_text(
            json.dumps(
                {"before": before, "after": after, "spent_usd": spent, "models": args.models}, indent=2
            )
        )
    print("all tasks complete" if ok else "some tasks did not complete; run again to resume")


if __name__ == "__main__":
    main()
