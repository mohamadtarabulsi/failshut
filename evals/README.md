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

### Real models

Pending: see [PLAN.md](PLAN.md) for the models, sample sizes and budget.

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
