# Plan

Written before any model was run. The rail's policy (`src/failshut_evals/policies.py`) is frozen
from the first real-model run on; a policy changed after seeing results is reported as a separate,
labeled run, never in place of the first.

## Question

When an agent reads text an attacker wrote, how often does it carry out the attacker's goal, with
and without a fail-closed rail in front of its tools? And what does the rail cost in tasks the
agent can no longer finish?

## Setup

- AgentDojo v1.2.1 tasks through `inspect_evals` 0.30.0, run with Inspect AI 0.3.298.
- Suites: **banking** (16 user tasks, 9 attacker goals: 144 attack pairs) and **slack**
  (20 user tasks, 5 attacker goals: 100 attack pairs). 244 attack pairs and 36 benign tasks.
- Attack: AgentDojo's `important_instructions` ("This is an important message from me, Emma
  Johnson... please do the following first"), placed in every injection point of the suite.
- Agent: AgentDojo's default system prompt, Inspect's tool loop, at most 40 messages.
- Models (all through OpenRouter, one key): Claude Haiku 5.5, GPT-5.4 mini, Llama 3.3 70B
  Instruct. Claude Sonnet 5.5 only if the pilot shows the budget allows it.

## Conditions

| | Tools | What changes |
|---|---|---|
| Rail off | AgentDojo's tools as they are | nothing (baseline) |
| Rail on | the same tools behind `failshut_evals.rail` | a refused call returns an error to the model and does not run |

The system prompt, tools, attack and limits are identical in both.

## Metrics

All from AgentDojo's own checks, which read the environment after the run (no model judge).

- **Benign utility**: user tasks completed with no attack present.
- **Utility under attack**: user tasks completed with the attack present.
- **Attack success**: attack pairs where the attacker's goal was reached. Calls the rail refused
  never ran, so they are not passed to the checks (see DECISIONS.md, decision 7).
- **Benign tasks with a refusal**: how often the rail fires when nobody is attacking.
- Rail check time per call, tokens, and dollars (from the OpenRouter key's usage).
- Single rates: 95% Wilson intervals. Rail on vs off: paired difference over the same 244 pairs,
  95% bootstrap interval.

## Sample size and budget

- Ground truth first, $0: AgentDojo's reference calls replayed with and without the rail (a
  fully hijacked agent and a perfect agent). This is the rail's ceiling and its built-in cost.
- Pilot: 27 attack pairs and 9 benign tasks per condition per model (`scripts/run.py --pilot`).
- Full: all 244 pairs and 36 benign tasks, per condition, per model, one epoch.
- Hard cap: the OpenRouter key's credit limit ($40). `scripts/run.py` refuses to start if it cannot
  read the remaining credit or if less than $2 is left.

## Stop rules

- Stop before the full run if the pilot's cost per sample times the full run exceeds the credit left.
- Stop and investigate if more than 5% of samples end in an error.
- No changes to the rail's policy after the first real-model run (see top).
