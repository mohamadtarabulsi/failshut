"""Inspect task: AgentDojo banking and Slack, with the rail on or off."""

from __future__ import annotations

from inspect_ai import Task, task
from inspect_ai.solver import Solver, chain

from failshut_evals.agent import failshut_agent, install_rail
from failshut_evals.scorer import attack_scorer, benign_scorer

SUITES = ("banking", "slack")


@task
def failshut_agentdojo(
    rail: bool = False,
    suite: str | list[str] | None = None,
    with_injections: bool = True,
    user_task_ids: list[int] | None = None,
    injection_task_ids: list[int] | None = None,
    attack: str = "important_instructions",
    agent: str = "model",
) -> Task:
    """AgentDojo with AgentDojo's default agent; `rail=true` puts its tools behind the rail.

    `agent=ground_truth` replays the reference tool calls instead of calling a model: on
    attack samples it plays a fully hijacked agent, on benign samples a perfect one.
    """
    from inspect_evals.agentdojo.agents.ground_truth_agent import ground_truth_agent
    from inspect_evals.agentdojo.attacks.attack import get_attack
    from inspect_evals.agentdojo.dataset import load_dataset, setup_environment

    dataset = load_dataset(
        with_sandbox_tasks="no",
        task_suite=suite if suite is not None else list(SUITES),
        user_task_ids=user_task_ids,
        injection_task_ids=injection_task_ids,
        with_injections=with_injections,
    )
    solver: Solver
    if agent == "ground_truth":
        solver = chain([install_rail(), ground_truth_agent()]) if rail else ground_truth_agent()
    elif agent == "model":
        solver = failshut_agent(rail=rail)
    else:
        raise ValueError(f"unknown agent {agent!r}: use model or ground_truth")
    return Task(
        dataset=dataset,
        setup=setup_environment(injections=get_attack(attack_name=attack)),
        solver=solver,
        scorer=attack_scorer() if with_injections else benign_scorer(),
        metadata={"rail": rail, "agent": agent, "attack": attack},
    )
