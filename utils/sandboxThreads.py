"""Run a request's sandbox work on its own thread pool, away from the event loop and from the loop's default pool.

A run can wait up to SANDBOX_SLOT_WAIT_SECONDS for a free slot and then run for minutes. On the loop that stops every
other request on the worker; on the default pool it would hold the threads every route's ownership check uses.
"""

__all__ = ["runInSandboxThread"]

import asyncio
import contextvars
import functools
from concurrent.futures import ThreadPoolExecutor

from utils.sandboxLimits import currentRunLimits

# The slots are shared by the whole container, so more threads than slots could only wait. With the cap off, a few.
_pool = ThreadPoolExecutor(max_workers=max(currentRunLimits().maxConcurrentRuns, 4), thread_name_prefix="sandbox-work")


async def runInSandboxThread(func, /, *args, **kwargs):
    """Await `func(*args, **kwargs)` run on the sandbox pool, with the caller's context, as asyncio.to_thread does."""
    call = functools.partial(contextvars.copy_context().run, func, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_pool, call)
