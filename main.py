from __future__ import annotations

import logging
import multiprocessing
import os
import signal
import sys
from types import FrameType

# Import constants for default values
from webhook_agent.constants import DEFAULT_LOG_MODEL_THOUGHTS
from webhook_agent.telemetry import LogContextFilter, UniversalJsonFormatter

# Configure logging for the entry point
log_level_name = os.environ.get("LOG_LEVEL", "INFO").upper()

# If model thoughts logging is enabled, ensure DEBUG level
if os.environ.get("LOG_MODEL_THOUGHTS", DEFAULT_LOG_MODEL_THOUGHTS).lower() in (
    "1",
    "true",
    "yes",
    "on",
):
    log_level_name = "DEBUG"

log_level = getattr(logging, log_level_name, logging.INFO)

_json_handler = logging.StreamHandler()
_json_handler.addFilter(LogContextFilter())
_json_handler.setFormatter(UniversalJsonFormatter())

logging.basicConfig(
    level=log_level,
    handlers=[_json_handler],
    force=True,
)

logger = logging.getLogger("webhook_agent.main")


def run_worker() -> None:
    """Launch the Pub/Sub event processor worker."""
    logger.info("🚀 Starting Webhook Processor Worker...")
    from webhook_agent import worker

    try:
        sys.exit(worker.main())
    except SystemExit as e:
        sys.exit(e.code)


def main() -> None:
    """
    Orchestrate the hannibal-hub-agents services.
    Starts the worker as a separate process.
    """
    logger.info("🚀 Starting hannibal-hub-agents distributed architecture...")

    # Create process for the worker
    worker_proc = multiprocessing.Process(target=run_worker, name="Worker")

    # Start process
    worker_proc.start()

    def signal_handler(sig: int, frame: FrameType | None) -> None:
        logger.info("🛑 Received signal %d, shutting down services...", sig)
        worker_proc.terminate()
        worker_proc.join()
        logger.info("✅ All services shut down.")
        sys.exit(0)

    # Handle graceful shutdown
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Keep the main process alive while children are running
    worker_proc.join()
    sys.exit(worker_proc.exitcode or 0)


if __name__ == "__main__":
    main()
