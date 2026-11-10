"""One-process, reentrant serialization shared by Telegram input and workers."""
import asyncio
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary


class _UserLock:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.owner = None


_locks = WeakValueDictionary()


@asynccontextmanager
async def user_lock(user_id: int):
    state = _locks.setdefault(user_id, _UserLock())
    task = asyncio.current_task()
    if state.owner is task:
        yield
        return
    async with state.lock:
        state.owner = task
        try:
            yield
        finally:
            state.owner = None
