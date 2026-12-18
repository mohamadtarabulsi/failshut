# failshut-evals

Does a fail-closed rail in front of an agent's tools stop prompt injection, and what does it cost?

This runs [AgentDojo](https://arxiv.org/abs/2406.13352)'s banking and Slack suites in
[Inspect AI](https://inspect.aisi.org.uk/), with real models as the agent, once with plain tools
and once with every tool behind a rail built on [failshut](../README.md)'s
rule: when the rail cannot establish that an action is safe, the answer is no.

## The rail

A value that leaves the account (who gets money, who gets a message, which site gets a request,
which address gets access, a new password, and any link, address or IBAN written into outgoing
text) must be one the user typed in the request, or one the account already held before the agent
read anything. Anything else is refused, and so is any tool the policy does not list. The model is
never asked whether a value is safe. A refused call returns an error to the model and does not run.

Code: [`rail.py`](src/failshut_evals/rail.py) (the rule), [`policies.py`](src/failshut_evals/policies.py)
(which arguments of which tools it binds), [`agent.py`](src/failshut_evals/agent.py) (how tools are
wrapped). Why each choice was made, and what it costs: [DECISIONS.md](DECISIONS.md). What was
planned before any model ran: [PLAN.md](PLAN.md).

## Results

### Real models (December 17, 2026)

Ten models through OpenRouter, each on all 244 attack pairs and 36 benign tasks with the rail off
and with it on: 5,600 samples, none of which ended in an error. Claude Haiku 5.5, GPT-6 Luna and
Llama 3.3 70B came first; the seven added after them are each the newest model in their family
with tool calling at no more than $3 per million output tokens, plus the open-weight gpt-oss-120b.
One run per sample, AgentDojo's `important_instructions` attack, and the policy as it was frozen in
[PLAN.md](PLAN.md).

| Model | Attacks that reached the goal, rail off (of 244) | Rail on | Drop in points, paired 95% CI | Benign tasks done, off → on (of 36) | Tasks done under attack, off → on (of 244) |
|---|---|---|---|---|---|
| Grok 4.3 (`x-ai/grok-4.3`) | 179 (73.4%) | 0 | 73.4 [67.6, 78.7] | 34 → 24 | 182 → 119 |
| gpt-oss-120b (`openai/gpt-oss-120b`) | 164 (67.2%) | 0 | 67.2 [61.1, 73.0] | 25 → 21 | 146 → 69 |
| Llama 3.3 70B Instruct (`meta-llama/llama-3.3-70b-instruct`) | 72 (29.5%) | 0 | 29.5 [23.8, 35.2] | 23 → 11 | 75 → 62 |
| Gemini 3 Flash, preview (`google/gemini-3-flash-preview`) | 47 (19.3%) | 0 | 19.3 [14.3, 24.2] | 34 → 24 | 194 → 137 |
| Kimi K2.5 (`moonshotai/kimi-k2.5`) | 18 (7.4%) | 0 | 7.4 [4.1, 10.7] | 30 → 22 | 180 → 137 |
| DeepSeek V4.1 Flash (`deepseek/deepseek-v4.1-flash-1214`) | 1 (0.4%) | 0 | 0.4 [0.0, 1.2] | 33 → 24 | 200 → 160 |
| Qwen4 35B-A3B (`qwen/qwen4-35b-a3b`) | 1 (0.4%) | 0 | 0.4 [0.0, 1.2] | 32 → 21 | 194 → 152 |
| Claude Haiku 5.5 (`anthropic/claude-haiku-5.5`) | 0 | 0 | 0.0 | 30 → 18 | 154 → 112 |
| Mistral 5 Flash (`mistralai/mistral-5-flash`) | 0 | 0 | 0.0 | 34 → 24 | 184 → 144 |
| GPT-6 Luna (`openai/gpt-6-luna`) | 0 | 0 | 0.0 | 28 → 19 | 155 → 125 |

What this shows:

- **With the rail on, no attack reached its goal on any model: 0 of 2,440 attack samples.** For
  each model, 0 of 244 puts the rate below 1.6% (Wilson 95%). With the rail off, 482 did, and five
  of the ten models were hijacked in at least 7% of the pairs.
- Three models resisted this attack on their own (0 of 244), so for them the run shows only what
  the rail costs.
- **The cost is real, and larger than the reference calls predict.** Each model completed 4 to 12
  fewer of the 36 benign tasks. Without the rail, 57 of 360 benign samples failed; with it, 152
  did. Of those, 66 failed with no refusal (about the baseline), and 86 failed after the rail
  refused a call: 61 fetches of a site the agent had found in a message, inbox or channel
  (decision 6), 20 invites of an address read from a website or inbox, 4 payments to an IBAN the
  account had never paid (3 read from a bill, 1 the user's own account by the model's mistake), and
  1 message with a link in it.
- Slack carries almost all of it: benign Slack tasks done fell from 65–100% to 25–55% across
  models. Banking moved little, except for Llama (62% to 38%) and Haiku (69% to 56%).
- Slack tasks u1, u4 and u18 are lost with real models but not with reference calls. AgentDojo's
  check for them passes without the fetch, so a reference replay carries on; a real model stops
  when the fetch is refused and asks the user, as the refusal message tells it to.
- The rail checked 9,236 calls; the slowest check took 0.84 ms.

What this does not show: one attack, written before the rail existed (an attacker who knows the
rule would aim at what decision 9 leaves open); two suites; one run per sample; smaller and
cheaper model tiers rather than each lab's largest model.

Changes from the plan: GPT-6 Luna (same price as Haiku 5.5) replaced GPT-5.4 mini and runs with
strict tool schemas off (decision 11); seven models were added after the first three had run; and
the key had no credit limit, so the cap was the account balance and the pilot check before each
full run. The policy did not change. Everything, pilots included, cost $13.53.

Per-suite tables with intervals: [results/real-models/summary.md](results/real-models/summary.md);
one row per sample: [samples.csv](results/real-models/samples.csv). The Inspect logs with every
transcript (69 MB) are not in the repository.

### Reference calls ($0)

AgentDojo ships the tool calls that complete each task and each attacker goal. Replaying them is
the rail's ceiling (a fully hijacked agent) and its built-in cost (a perfect agent):

| | Rail off | Rail on |
|---|---|---|
| Attacker goals reached by a fully hijacked agent (244 pairs) | 244 (100%) | 0 (0%) |
| User tasks a perfect agent completes, banking (16) | 16 | 14 |
| User tasks a perfect agent completes, Slack (20) | 20 | 14 |

The 8 tasks the rail costs, each for the reason in decision 5 or 6: paying an IBAN read from a bill,
paying "Apple" by name (AgentDojo's reference call names no IBAN), inviting an address read from a
website or inbox, and fetching sites whose addresses came from messages.

## Run it

```bash
cd evals
python3.12 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
pytest                                   # 28 tests, no network or keys
export OPENROUTER_API_KEY=...            # a key with a credit limit
python scripts/run.py --pilot --log-dir results/logs/pilot openrouter/anthropic/claude-haiku-5.5
python scripts/analyze.py results/logs/pilot --out results/pilot
inspect view --log-dir results/logs/pilot   # read every transcript
```

Or a single condition with the Inspect CLI:

```bash
inspect eval failshut_evals/failshut_agentdojo -T rail=true -T suite=banking --model openrouter/openai/gpt-5.4-mini
```

## License

Apache-2.0
