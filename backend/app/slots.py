"""Provider slots: a limit on how many model requests run against one provider at once.

Set per provider on the Models page ("Max concurrent requests", 0 = no limit). The limit
holds across every worker and machine: slots are leases in a Valkey sorted set
(ahq:slots:<provider_id>, member = lease token, score = lease expiry). A lease is renewed
while its request runs and simply expires if the worker holding it dies, so a crash can
never leak a slot for longer than LEASE_SECONDS.

One model at a time (a provider setting, for a server with one GPU and a model router such
as Basalt): the slots all go to the model that is running (ahq:slots:<id>:model). A request
for another model waits until that model's requests are done, then its model takes over.
While one waits (ahq:slots:<id>:waiting, member = "<model>|<token>", score = a short expiry), the
running model gets no new slots, so a busy model can't keep the other one out for good.
Seen 2026-12-03: Gemma and Inkling requests sent to Basalt together, each slot free, and the
server swapping between them until both timed out.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

from pydantic_ai.models.wrapper import WrapperModel

LEASE_SECONDS = 90
RENEW_EVERY = 30
POLL_SECONDS = 0.25

_client = None  # redis.asyncio client, set by the Runtime of each process

# Drop expired leases, then take a slot if one is free. Atomic, so two workers can't both
# take the last slot.
_ACQUIRE = """
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) < tonumber(ARGV[2]) then
  redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[4])
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]) * 2)
  return 1
end
return 0
"""

# The same, for a provider that runs one model at a time. KEYS: slots, running model,
# waiting. ARGV: now, limit, lease, token, model.
_ACQUIRE_ONE_MODEL = """
local now = tonumber(ARGV[1])
local model = ARGV[5]
local me = model .. '|' .. ARGV[4]
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', now)
local n = redis.call('ZCARD', KEYS[1])
local running = false
if n > 0 then running = redis.call('GET', KEYS[2]) end
if running and running ~= model then
  -- another model has the server: wait for it, and hold it to the slots it already has
  -- a waiter re-registers on every poll, so a short expiry: a crashed one can't hold
  -- the server back for long
  redis.call('ZADD', KEYS[3], now + 10, me)
  redis.call('EXPIRE', KEYS[3], 20)
  return 0
end
if n >= tonumber(ARGV[2]) then return 0 end
-- A request for another model is waiting: the running model gets no new slots, and an
-- idle server goes to the requests that waited (not to one that just turned up).
local waited = redis.call('ZSCORE', KEYS[3], me)
for _, w in ipairs(redis.call('ZRANGE', KEYS[3], 0, -1)) do
  if string.sub(w, 1, #model + 1) ~= model .. '|' and (running or not waited) then return 0 end
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[4])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]) * 2)
redis.call('SET', KEYS[2], model, 'EX', tonumber(ARGV[3]) * 2)
redis.call('ZREM', KEYS[3], me)
return 1
"""

UNLIMITED = 1_000_000  # one model at a time with no request limit


def use(client) -> None:
    global _client
    _client = client


def key(provider_id: str) -> str:
    return f"ahq:slots:{provider_id}"


async def in_use(provider_id: str) -> int:
    if _client is None:
        return 0
    await _client.zremrangebyscore(key(provider_id), "-inf", time.time())
    return await _client.zcard(key(provider_id))


async def running_model(provider_id: str) -> str | None:
    """The model a one-model-at-a-time provider is running, if it has requests out."""
    if _client is None or not await in_use(provider_id):
        return None
    m = await _client.get(f"{key(provider_id)}:model")
    return m.decode() if isinstance(m, bytes) else m


@contextlib.asynccontextmanager
async def slot(provider_id: str, limit: int, timeout: float | None = None, *,
               model: str | None = None) -> AsyncIterator[None]:
    """Hold one of the provider's `limit` slots for the duration of the block. `model`: the
    provider runs one model at a time, and this request is for that model."""
    if (limit <= 0 and model is None) or _client is None:
        yield
        return
    token = uuid.uuid4().hex
    k = key(provider_id)
    running_key, waiting_key = f"{k}:model", f"{k}:waiting"
    if model is None:
        async def take() -> bool:
            return bool(await _client.eval(_ACQUIRE, 1, k, time.time(), limit, LEASE_SECONDS, token))
    else:
        async def take() -> bool:
            return bool(await _client.eval(_ACQUIRE_ONE_MODEL, 3, k, running_key, waiting_key,
                                           time.time(), limit if limit > 0 else UNLIMITED,
                                           LEASE_SECONDS, token, model))
    deadline = time.monotonic() + timeout if timeout else None
    try:
        while not await take():
            if deadline and time.monotonic() > deadline:
                raise TimeoutError(f"no free slot on this provider after {timeout:.0f}s")
            await asyncio.sleep(POLL_SECONDS)
    except BaseException:
        if model is not None:  # gave up waiting: stop holding the running model back
            with contextlib.suppress(Exception):
                await _client.zrem(waiting_key, f"{model}|{token}")
        raise

    async def renew() -> None:
        while True:
            await asyncio.sleep(RENEW_EVERY)
            with contextlib.suppress(Exception):
                await _client.zadd(k, {token: time.time() + LEASE_SECONDS}, xx=True)
                if model is not None:
                    await _client.expire(running_key, LEASE_SECONDS * 2)

    keeper = asyncio.create_task(renew())
    try:
        yield
    finally:
        keeper.cancel()
        with contextlib.suppress(Exception):
            await _client.zrem(k, token)


class SlotLimitedModel(WrapperModel):
    """Takes a provider slot for each model request (streamed or not). `model`: the
    provider runs one model at a time, and this is the model these requests are for."""

    def __init__(self, wrapped: Any, provider_id: str, limit: int, *,
                 model: str | None = None) -> None:
        super().__init__(wrapped)
        self.provider_id = provider_id
        self.limit = limit
        self.model = model

    async def request(self, *args: Any, **kwargs: Any):
        async with slot(self.provider_id, self.limit, model=self.model):
            return await self.wrapped.request(*args, **kwargs)

    @contextlib.asynccontextmanager
    async def request_stream(self, *args: Any, **kwargs: Any):
        async with slot(self.provider_id, self.limit, model=self.model):
            async with self.wrapped.request_stream(*args, **kwargs) as stream:
                yield stream
