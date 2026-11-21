import asyncio
import hashlib
import time

import httpx

MODEL_WAIT_LIMIT = 3.0
MODEL_UNKNOWN_GRACE = 300


class Advisor:
    def __init__(self, url, key, model, journal, *, transport=None, limit=MODEL_WAIT_LIMIT):
        self.url = url.rstrip("/") + "/chat/completions"
        self.key = key
        self.model = model
        self.slot = hashlib.sha256(key.encode()).hexdigest()
        self.journal = journal
        self.client = httpx.AsyncClient(timeout=25, transport=transport)
        self.limit = limit
        self.active = None
        self.retry_at = 0

    async def infer(self, status, candidates, started):
        expires_at = time.time() + MODEL_UNKNOWN_GRACE
        if not await self.journal.reserve_model(self.slot, expires_at):
            return None
        if time.monotonic() >= started + self.limit:
            await self.journal.release_model(self.slot, expires_at)
            return None
        labels = tuple("ABCDE"[:len(candidates)])
        inputs = "\n".join(f"{label} {candidate.objective}，下一步：{candidate.action.summary}"
                           for label, candidate in zip(labels, candidates))
        payload = {"model": self.model, "stream": False, "max_tokens": 9, "temperature": 0,
                   "chat_template_kwargs": {"enable_thinking": False},
                   "messages": [
                       {"role": "system", "content": "选择一个有利于安全比赛得分的候选。只输出候选的单个字母。"},
                       {"role": "user", "content": (
                           f"血量={status.get('health')}，饱食度={status.get('food')}\n{inputs}")},
                   ]}
        try:
            await self.journal.event("模型请求", 候选数=len(candidates))
            response = await self.client.post(self.url, json=payload,
                                              headers={"Authorization": f"Bearer {self.key}"})
        except httpx.HTTPError:
            # 网关可能还在推理，保留持久占用记录。
            self.retry_at = time.monotonic() + max(0, expires_at - time.time())
            await self.journal.event("模型请求状态未知")
            return None
        if response.status_code >= 500:
            self.retry_at = time.monotonic() + max(0, expires_at - time.time())
            await self.journal.event("模型网关状态未知", 状态码=response.status_code)
            return None
        if response.status_code == 429:
            try:
                delay = max(1, float(response.headers.get("Retry-After", "5")))
            except ValueError:
                delay = 5
            self.retry_at = time.monotonic() + delay
        await self.journal.release_model(self.slot, expires_at)
        answer = None
        if not response.is_error:
            try:
                answer = response.json()["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError, TypeError):
                pass
        index = labels.index(answer.strip()) if isinstance(answer, str) and answer.strip() in labels else None
        elapsed = time.monotonic() - started
        await self.journal.event("模型回执", 有效=index is not None, 耗时=elapsed,
                                 一秒内=index is not None and elapsed <= 1,
                                 三秒内=index is not None and elapsed <= MODEL_WAIT_LIMIT)
        return index if elapsed <= self.limit else None

    async def choose(self, status, candidates, *, remaining, abort=None):
        if (len(candidates) < 2 or remaining <= 0 or time.monotonic() < self.retry_at
                or (self.active is not None and not self.active.done())):
            return None
        if self.active is not None:
            self.active.result()
        started = time.monotonic()
        self.active = asyncio.create_task(self.infer(status, candidates, started))
        safety = asyncio.create_task(abort()) if abort else None
        watching = {self.active, safety} if safety is not None else {self.active}
        # 只停止等待。HTTP 请求自然结束前仍独占同一槽位。
        try:
            done, _ = await asyncio.wait(watching, timeout=min(remaining, self.limit),
                                         return_when=asyncio.FIRST_COMPLETED)
            if self.active in done and safety not in done:
                index = self.active.result()
                if index is not None and time.monotonic() - started <= self.limit:
                    return index
        finally:
            if safety is not None:
                safety.cancel()
                await asyncio.gather(safety, return_exceptions=True)
        return None

    async def close(self):
        if self.active:
            if not self.active.done():
                self.active.cancel()
            await asyncio.gather(self.active, return_exceptions=True)
        await self.client.aclose()
