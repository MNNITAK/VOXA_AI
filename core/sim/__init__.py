"""Simulated calls (F9): the real engine, a scripted caller, virtual time, no network.

Usage is in ``docs/SIM_HARNESS.md``. Test and development code only: importing
this package registers ``sim_*`` providers, so production code must not.
"""

from core.sim.agent import AgentBrain, Reply, Rule, ScriptedAgent
from core.sim.call import SimCall, SimResult, sim_agent_config
from core.sim.caller import (
    CallerMind,
    Do,
    HangUp,
    Interrupt,
    Outage,
    PersonaCaller,
    Press,
    Say,
    ScriptedCaller,
    Silence,
    parse_steps,
)
from core.sim.line import Latency, SimLine, SipDTMF
from core.sim.personas import PERSONAS
from core.sim.scenario import Scenario, load_all
from core.sim.vtime import LoopClock, in_virtual_time, real_io, run_virtual, wait_until

__all__ = [
    "PERSONAS",
    "AgentBrain",
    "CallerMind",
    "Do",
    "HangUp",
    "Interrupt",
    "Latency",
    "LoopClock",
    "Outage",
    "PersonaCaller",
    "Press",
    "Reply",
    "Rule",
    "Say",
    "Scenario",
    "ScriptedAgent",
    "ScriptedCaller",
    "Silence",
    "SimCall",
    "SimLine",
    "SimResult",
    "SipDTMF",
    "in_virtual_time",
    "load_all",
    "parse_steps",
    "real_io",
    "run_virtual",
    "sim_agent_config",
    "wait_until",
]
