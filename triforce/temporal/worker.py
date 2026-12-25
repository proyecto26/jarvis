"""Temporal worker — connects to Temporal server and registers workflows + activities.

Start with: python -m triforce.temporal.worker

Requires: temporalio
Install with: pip install jarvis-triforce[temporal]
"""

from __future__ import annotations

import asyncio
import logging

from triforce.config import Config

logger = logging.getLogger(__name__)


async def start_worker() -> None:
    """Start the Temporal worker, registering all workflows and activities."""
    try:
        from temporalio.client import Client
        from temporalio.worker import Worker
    except ImportError:
        logger.error(
            "temporalio is not installed. "
            "Install with: pip install jarvis-triforce[temporal]"
        )
        raise SystemExit(1)

    from triforce.temporal.workflows import (
        AwakeWorkflow,
        DreamWorkflow,
        ConsolidationWorkflow,
    )
    from triforce.temporal.activities import (
        generate_content,
        generate_text,
        resolve_dream_models,
        dynamic_tool_activity,
    )
    logger.info(
        "Connecting to Temporal at %s (namespace=%s)",
        Config.TEMPORAL_ADDRESS,
        Config.TEMPORAL_NAMESPACE,
    )
    client = await Client.connect(
        Config.TEMPORAL_ADDRESS, namespace=Config.TEMPORAL_NAMESPACE
    )

    worker = Worker(
        client,
        task_queue=Config.TEMPORAL_TASK_QUEUE,
        workflows=[AwakeWorkflow, DreamWorkflow, ConsolidationWorkflow],
        activities=[generate_content, generate_text, resolve_dream_models,
                    dynamic_tool_activity],
    )

    # DurableHand runs shell commands as the signed-in user, so it is OFF unless
    # explicitly enabled, and it refuses a non-local Temporal server (anyone who
    # can reach the namespace could start workflows and send approvals) unless
    # DURABLEHAND_ALLOW_REMOTE=1 acknowledges that risk.
    import os

    runners = [worker.run()]
    if durablehand_allowed(os.environ, Config.TEMPORAL_ADDRESS):
        from triforce.durablehand.activities import ALL_ACTIVITIES as DH_ACTIVITIES
        from triforce.durablehand.activities import ensure_containment
        from triforce.durablehand.workflow import DurableHandWorkflow

        if not ensure_containment():
            logger.error("DurableHand disabled: cannot bind child processes to the worker")
        else:
            # Host-affine queue: shell state, localhost model servers and the
            # desktop belong to THIS machine.
            from triforce.durablehand.core import durablehand_task_queue

            dh_queue = durablehand_task_queue()
            runners.append(
                Worker(client, task_queue=dh_queue, workflows=[DurableHandWorkflow],
                       activities=DH_ACTIVITIES, max_concurrent_activities=4).run()
            )
            logger.info("DurableHand enabled on task queue: %s", dh_queue)

    logger.info(
        "DANTE Trinity worker started on task queue: %s", Config.TEMPORAL_TASK_QUEUE
    )
    await asyncio.gather(*runners)


def durablehand_allowed(env, temporal_address: str) -> bool:
    """DurableHand needs DURABLEHAND_ENABLED=1 and (by default) a local Temporal."""
    if str(env.get("DURABLEHAND_ENABLED", "")).lower() not in ("1", "true", "yes"):
        return False
    host = temporal_address.rsplit(":", 1)[0].strip("[]").lower()
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    if str(env.get("DURABLEHAND_ALLOW_REMOTE", "")).lower() in ("1", "true", "yes"):
        logger.warning("DurableHand enabled against a NON-LOCAL Temporal server (%s)", host)
        return True
    logger.error("DurableHand not started: Temporal address %s is not local", host)
    return False


def main() -> None:
    """Entry point for python -m triforce.temporal.worker."""
    logging.basicConfig(level=logging.INFO)
    asyncio.run(start_worker())


if __name__ == "__main__":
    main()
