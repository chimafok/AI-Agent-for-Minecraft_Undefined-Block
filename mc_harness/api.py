import asyncio
import time

import httpx


class GameError(RuntimeError):
    def __init__(self, code, *, unknown=False, details=None, request=None):
        super().__init__(code)
        self.code = code
        self.unknown = unknown
        self.details = details or {}
        self.request = request

    def log_fields(self):
        fields = {"原因": self.code}
        if self.request is not None:
            fields["请求"] = self.request
        return fields


READS = {
    "status": "GET", "events": "GET", "inventory": "GET",
    "find_blocks": "POST", "get_block": "POST", "get_entities": "POST",
    "advancements": "POST",
}
ACTIONS = {
    "move_to", "dig", "place", "craft", "equip", "use_item", "interact",
    "attack", "shoot", "drop", "window/view", "window/act", "control", "look", "posture",
}
TERRAIN_READS = {"get_block", "find_blocks"}
TERRAIN_CONNECTIONS = 12
TERRAIN_REQUESTS_PER_SECOND = 64


def action_wait_seconds(name, args):
    fishing = name == "use_item" and (args or {}).get("item") == "fishing_rod"
    uses_timeout = name == "move_to" or fishing
    milliseconds = (args or {}).get("timeout") if uses_timeout else None
    if type(milliseconds) is int:
        # A fishing request can still reel in and confirm its catch after its cast deadline.
        return max(20, min(milliseconds, 60_000) / 1000 + (5 if fishing else 2))
    return 20


class GameClient:
    def __init__(self, url, username, password, *, transport=None, trust_env=True):
        self.url = url.rstrip("/")
        self.username = username
        self.password = password
        self.token = None
        self.session = 0
        options = {"transport": transport, "trust_env": trust_env}
        self._terrain = httpx.AsyncClient(
            timeout=5, limits=httpx.Limits(max_connections=TERRAIN_CONNECTIONS,
                                          max_keepalive_connections=TERRAIN_CONNECTIONS), **options)
        self._terrain_slots = asyncio.Semaphore(TERRAIN_CONNECTIONS)
        self._next_terrain_request = 0.0
        self._read = httpx.AsyncClient(timeout=5, **options)
        self._monitor = httpx.AsyncClient(timeout=2, **options)
        self._action = httpx.AsyncClient(timeout=25, **options)
        self._interrupt = httpx.AsyncClient(timeout=7, **options)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        for client in (self._terrain, self._read, self._monitor, self._action, self._interrupt):
            await client.aclose()

    async def _request(self, client, method, name, args=None, *, timeout=None):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        kwargs = {"params": args} if method == "GET" else {"json": args or {}}
        if timeout is not None:
            kwargs["timeout"] = timeout
        started = time.monotonic()
        response = None
        try:
            response = await client.request(method, f"{self.url}/{name}", headers=headers, **kwargs)
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            request = {"方法": method, "端点": name, "例外": type(exc).__name__,
                       "耗时毫秒": round((time.monotonic() - started) * 1000)}
            if response is not None:
                request["HTTP状态"] = response.status_code
            raise GameError("transport_error", unknown=True, request=request) from exc
        if not isinstance(data, dict):
            raise GameError("invalid_response", unknown=True)
        if response.status_code >= 500:
            error = data.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            raise GameError("routing_unavailable" if code == "routing_unavailable" else "gateway_error",
                            unknown=code != "routing_unavailable")
        if response.is_error or data.get("ok") is not True:
            error = data.get("error")
            if not isinstance(error, dict):
                error = {}
            default = {401: "unauthorized", 429: "rate_limited"}.get(response.status_code, "api_error")
            raise GameError(str(error.get("code") or default), details=error)
        return data

    async def login(self):
        # 单一会话管理者调用，旧凭据不附在登录请求上。
        self.token = None
        result = await self._request(
            self._action, "POST", "auth/login",
            {"username": self.username, "password": self.password},
        )
        token = result.get("token")
        if not isinstance(token, str) or not token:
            raise GameError("missing_token", unknown=True)
        self.token = token
        self.session += 1

    async def observe(self, name, args=None):
        if name not in READS:
            raise ValueError("该接口不属于观察通道")
        if name in TERRAIN_READS:
            async with self._terrain_slots:
                now = time.monotonic()
                interval = 1 / TERRAIN_REQUESTS_PER_SECOND
                due = max(now - (TERRAIN_CONNECTIONS - 1) * interval, self._next_terrain_request)
                self._next_terrain_request = due + interval
                if due > now:
                    await asyncio.sleep(due - now)
                return self._result(await self._request(self._terrain, READS[name], name, args))
        client = self._monitor if name in {"status", "events"} else self._read
        data = await self._request(client, READS[name], name, args)
        return self._result(data)

    async def act(self, name, args=None):
        if name not in ACTIONS:
            raise ValueError("动作不在允许清单内")
        timeout = max(25, action_wait_seconds(name, args) + 2)
        return self._result(await self._request(self._action, "POST", name, args, timeout=timeout))

    async def stop(self):
        return self._result(await self._request(self._interrupt, "POST", "stop"))

    async def connect(self):
        return await self._request(self._action, "POST", "connect")

    async def logout(self):
        if self.token:
            try:
                await self._request(self._interrupt, "POST", "auth/logout")
            finally:
                self.token = None

    @staticmethod
    def _result(data):
        result = data.get("result")
        if not isinstance(result, dict):
            raise GameError("missing_result", unknown=True)
        return result
