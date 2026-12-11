"""The planning agent (CrewAI).

One agent. It reads the goal and the price list and picks a machine and a number of
hours. It does not do the arithmetic and it cannot spend: the amount is computed here
from the price list, and the choice is checked before it is returned. If the agent
names a machine that is not on the list, the plan is rejected and the fallback is used.

The workflow calls this once. Its result is saved in the workflow history, so after
a crash the LLM is not asked again and the plan (and therefore the approval ticket)
cannot change under a pending approval.
"""
import logging
import os

# No telemetry or tracing to outside services.
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("CREWAI_DISABLE_TRACKING", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")

from typing import Literal

from pydantic import BaseModel, Field

logger = logging.getLogger("signoff.planner")

# Sample prices for the demo, not a real cloud price list.
PRICE_PER_HOUR_USD = {"T4": 0.63, "A10": 1.10, "A100": 3.67}
MAX_HOURS = 8
MODEL = os.environ.get("PLANNER_MODEL", "gemini/gemini-flash-latest")


class MachineChoice(BaseModel):
    machine: Literal["T4", "A10", "A100"] = Field(description="Exactly one name from the price list")
    hours: int = Field(description="Whole hours needed, at least 1")
    reason: str = Field(description="One sentence: why this machine and this many hours")


def _build_plan(machine: str, hours: int, reason: str, planned_by: str) -> dict:
    if machine not in PRICE_PER_HOUR_USD:
        raise ValueError(f"unknown machine {machine!r}")
    if hours < 1 or hours > MAX_HOURS:
        raise ValueError(f"hours must be 1..{MAX_HOURS}, got {hours}")
    amount = round(PRICE_PER_HOUR_USD[machine] * hours, 2)
    return {
        "action": f"start_gpu_vm:{machine}:{hours}h",
        "amount_usd": amount,
        "reason": reason,
        "planned_by": planned_by,
    }


def fallback_plan(goal: str, why: str) -> dict:
    """Used when there is no model key or the agent fails: cheapest machine, one hour."""
    return _build_plan("T4", 1, goal, f"fallback ({why})")


def plan_with_crewai(goal: str) -> dict:
    from crewai import Agent, Crew, LLM, Task

    lines = []
    for name, price in PRICE_PER_HOUR_USD.items():
        lines.append(f"- {name}: ${price:.2f} per hour")
    price_list = "\n".join(lines)

    llm = LLM(model=MODEL, temperature=0)
    planner = Agent(
        role="Cloud spend planner",
        goal="Choose the cheapest GPU machine and the fewest hours that satisfy the request.",
        backstory=(
            "You plan paid cloud actions for an engineering team. Every plan you make is "
            "reviewed by a human before any money is spent, so you are exact and frugal."
        ),
        llm=llm,
        verbose=False,
        allow_delegation=False,
        max_iter=4,
    )
    task = Task(
        description=(
            "Request: {goal}\n\n"
            "These are the only machines that can be started:\n{price_list}\n\n"
            "Choose one machine and a whole number of hours. The machine must be exactly one of "
            "the names in the list (T4, A10 or A100), not a cloud instance type. If the request "
            "names a machine or a duration, use it. Otherwise choose the cheapest machine and "
            f"1 hour. Never more than {MAX_HOURS} hours."
        ),
        expected_output="The chosen machine, the number of hours, and a one-sentence reason.",
        agent=planner,
        output_pydantic=MachineChoice,
    )
    result = Crew(agents=[planner], tasks=[task], verbose=False).kickoff(
        inputs={"goal": goal, "price_list": price_list})
    choice = result.pydantic
    if choice is None:
        raise ValueError("the agent did not return a structured choice")
    logger.info(f"PLAN: agent chose {choice.machine} for {choice.hours}h: {choice.reason}")
    return _build_plan(choice.machine.strip(), int(choice.hours), choice.reason.strip(),
                       f"crewai ({MODEL})")


def make_plan(goal: str) -> dict:
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")):
        logger.warning("PLAN: no model key in the environment, using the fallback plan.")
        return fallback_plan(goal, "no model key")
    try:
        return plan_with_crewai(goal)
    except Exception as error:  # the agent failing must not start a spend
        logger.warning(f"PLAN: agent failed ({type(error).__name__}: {error}); using the fallback plan.")
        return fallback_plan(goal, f"agent error: {type(error).__name__}")
