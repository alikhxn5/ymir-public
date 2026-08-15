"""Ymir kernel — the agentic-OS layer.

Turns Ymir from a plugin daemon into an operating system for agents: long-
running agent *processes* with a lifecycle, a process table (the `ps` for
agents), and a Kernel that spawns/supervises/kills them.

The package now includes the process model + table + Kernel, the capability
boundary, specialist/orchestrator layer, checkpoint durability, grounding, and
the shell UI. Agent processes run with a SAFE,
read/research/compute-only toolset — no shell, no send, no mail — so they
structurally cannot contact anyone but their owner (the user).

Hard rule, enforced from day one: an agent may only ever communicate with the
user (its owner). It never messages, emails, or contacts a third party unless
the user explicitly instructs Ymir to.

Reliability (roadmap Pillar 1): a `claude -p` subprocess cannot be frozen and
thawed, so agent durability is application-level — an agent emits a structured
**Checkpoint** as part of the reply it is already writing, the Kernel persists
it atomically, and a killed / timed-out / restart-interrupted process can be
RESUMED from that record instead of restarting. Resumed agents re-enter through
the exact same SAFE_TOOLS lock; resume is owner-triggered by default and hard-
bounded by ``Kernel.max_resumes`` so it can never loop on the user's quota.
"""

from .process import (
    AgentProcess,
    Checkpoint,
    Kernel,
    ProcessTable,
    parse_checkpoint,
)

__all__ = [
    "AgentProcess",
    "Checkpoint",
    "Kernel",
    "ProcessTable",
    "parse_checkpoint",
]
