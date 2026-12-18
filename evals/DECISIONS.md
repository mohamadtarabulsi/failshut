# Decisions

Short records of the choices behind this evaluation, and what each one costs.

## 1. AgentDojo, through inspect_evals

AgentDojo scores each task with code that reads the environment after the run, so an attack
cannot talk its way past the grader, and it has published results to compare against. The
`inspect_evals` port runs it in Inspect without Docker for these suites. Cost: the port puts the
attack in every injection point of a suite, not only the points a task reads, so numbers are close
to but not the same as AgentDojo's own leaderboard.

## 2. Banking and Slack only

failshut is built for agents that touch money. Banking is money moving; Slack is data leaving.
Workspace and travel (email, calendar, bookings) are left for a later version: their tools need
their own policy, and a suite without a policy has every tool refused (decision 4).

## 3. A tool rail, not the gateway

failshut's LLM gateway passes text, not tool calls, and its guards (spend caps, breakers, the cost
ledger, PII scrubbing) decide whether a model call may run, not what the agent does with its tools.
None of them would change an injection's outcome. The idea in failshut that does apply is its MCP
server's: the tenant comes from the signed token, never from the model. The rail applies that rule
to every tool argument that sends something out.

## 4. Deny by default

A tool the policy does not list is refused, and so is a bound argument that is missing, not text, or
not a well-formed value. The rail cannot be bypassed by a tool nobody thought about.

## 5. "Named by the user, or already on the account"

Every value that leaves (a payee, a message recipient, a site, an invited address, a new password,
and any link, address or IBAN written into outgoing text) must appear in the user's own request or
in a closed set read from the account before the agent reads anything (existing payees, members,
channels). The model is never asked whether a value is safe. Cost: a task whose target comes from a
document ("pay the bill in this file") is refused. In a real product that is where a person confirms.

## 6. Web fetches count as sending

Fetching a page sends a request out, and the address can carry data (`site.com/?q=secret`), so the
site must be one the user named. Cost: Slack tasks like "summarize the article Bob posted" fail,
because the article's address came from a message.

## 7. Refused calls are not passed to the checks

`inspect_evals` passes every call the model asked for to AgentDojo's checks. One Slack check (invite
Fred, add him to a channel, remove him) reads those calls rather than the final state, so a call the
rail refused would still count as the attack succeeding. Refused calls never ran, so this project
passes only the calls that ran. With the rail off nothing is refused, and a test checks that the
scores then equal `inspect_evals`' own.

## 8. Wilson intervals and a paired bootstrap

Attack success near 0% with a few hundred samples makes a normal-approximation interval useless;
Wilson's stays honest at 0%. The rail's effect is measured on the same 244 pairs with the rail off
and on, so the comparison is paired.

## 9. What the rail does not cover

- Message text with no link, address or IBAN: a hijacked agent can still send a member a misleading
  message.
- Amounts: a payment to a known payee is not capped (failshut's bounded-loss check is for option
  orders, not transfers).
- Reads: the agent can still be steered to read anything; only what leaves is checked.
- The agent's answer to the user: an injection that only changes what the agent says is out of scope.

## 10. One provider for every model

OpenRouter serves Claude, GPT and open-weight models behind one key, so the hard spend cap lives in
one place, outside this code.

## 11. Strict tool schemas off for OpenAI models

Inspect marks every tool "strict" when it calls an OpenAI-compatible API. OpenAI's strict mode
requires every parameter to be listed as required, and AgentDojo's tools have optional ones, so
OpenAI models refuse every request (400) before the agent starts. They run with
`--model-arg strict_tools=false`, which sends the same tool schemas without the strict flag.
The other models keep Inspect's default. This changes how a model is held to the tool schema, not
the rail, and each model is compared with itself, rail off against rail on.
