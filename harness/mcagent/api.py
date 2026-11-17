"""Defensive client for Minecraft HTTP API. Non-idempotent actions are never auto-retried."""
from __future__ import annotations
import json, math, time
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

OBSERVE = {"status", "inventory", "events"}
QUERY_POST = {"find_blocks", "get_block", "get_entities", "advancements", "window/view"}
ACTIONS = {"move_to", "dig", "place", "interact", "use_item", "attack",
           "shoot", "craft", "window/act", "equip", "posture",
           "dismount", "drop", "chat", "stop", "connect", "disconnect"}
ALLOWED = OBSERVE | QUERY_POST | ACTIONS | {"wait"}

class MinecraftError(RuntimeError):
    def __init__(self, code, message="", details=None):
        super().__init__(f"{code}: {message}")
        self.code, self.details = code, details or {}

class TransportError(RuntimeError):
    pass

def validate_action(name, args):
    if name not in ALLOWED: raise ValueError(f"unsupported action: {name}")
    if not isinstance(args, dict): raise ValueError("args must be an object")
    if name == "chat" and str(args.get("message", "")).lstrip().startswith("/"):
        raise ValueError("server commands are forbidden")
    if name == "wait":
        n = args.get("seconds", 1)
        if not isinstance(n, (int, float)) or isinstance(n, bool) or not math.isfinite(n) or not 0 <= n <= 10:
            raise ValueError("wait.seconds must be finite within [0,10]")
    if "pos" in args:
        p = args["pos"]
        if not (isinstance(p, list) and len(p) == 3
                and all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) for n in p)):
            raise ValueError("pos must be three finite coordinates")
    for k in ("x", "y", "z"):
        if k in args and (not isinstance(args[k], (int, float)) or isinstance(args[k], bool) or not math.isfinite(args[k])):
            raise ValueError(f"{k} must be finite")
    if name in {"attack", "shoot"} and "entity_id" in args and not isinstance(args["entity_id"], int):
        raise ValueError("entity_id must be an integer")
    if name == "window/act" and not isinstance(args.get("ops"), list):
        raise ValueError("window/act requires ops[]")

@dataclass
class MinecraftClient:
    base_url: str
    timeout: float = 40
    token: str | None = None

    def __post_init__(self):
        self.base_url = self.base_url.rstrip("/")
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http(s)://")

    def _raw(self, path, data=None, *, method="POST", retries=0):
        if path.startswith("/") or ".." in path:
            raise ValueError("invalid API path")
        url = self.base_url + "/" + path
        # The public gateway rejects urllib's default Python-urllib signature.
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": "mcagent-harness/1.0"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = None if method == "GET" else json.dumps(data if data is not None else {}).encode()
        req = Request(url, body, headers, method=method)
        for attempt in range(retries + 1):
            http_status = 200
            try:
                with urlopen(req, timeout=self.timeout) as response:
                    http_status = getattr(response, "status", 200)
                    payload = json.loads(response.read().decode("utf-8"))
                break
            except HTTPError as exc:
                http_status = exc.code
                raw = exc.read().decode("utf-8", errors="replace")
                try: payload = json.loads(raw)
                except ValueError:
                    payload = {"ok": False, "error": {"code": f"http_{exc.code}", "message": raw[:300]}}
                if exc.code in (429, 502, 503, 504) and attempt < retries:
                    time.sleep(min(2**attempt, 4))
                    continue
                break
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                if attempt < retries:
                    time.sleep(min(2**attempt, 4))
                    continue
                raise TransportError(f"{method} {path}: {type(exc).__name__}: {exc}") from exc
        if not isinstance(payload, dict):
            raise TransportError(f"{path}: response is not a JSON object")
        if payload.get("ok") is not True:
            error = payload.get("error")
            if not isinstance(error, dict):
                error = {}
            code = error.get("code") or (f"http_{http_status}" if http_status != 200 else "invalid_response")
            # Gateways can return problem-details JSON instead of the game's envelope.
            message = error.get("message") or ": ".join(
                str(payload[key]) for key in ("title", "detail") if payload.get(key))
            if not message:
                message = "API response did not include ok=true or an error message"
            raise MinecraftError(str(code), str(message), error or {"http_status": http_status})
        return payload

    def login(self, username, password):
        if not username or not password: raise ValueError("missing skin credentials")
        self.token = self._raw("auth/login", {"username": username, "password": password})["token"]

    def logout(self):
        if not self.token: return
        try: self._raw("auth/logout", {})
        finally: self.token = None

    def observe(self, path, args=None):
        if path not in OBSERVE | QUERY_POST:
            raise ValueError("not an observation endpoint")
        if path == "events" and args:
            return self._raw("events?" + urlencode(args), method="GET", retries=2)["result"]
        return self._raw(path, args, method="GET" if path in OBSERVE else "POST", retries=2)["result"]

    def act(self, path, args=None):
        if path not in ACTIONS: raise ValueError("not an action endpoint")
        validate_action(path, args or {})
        # Never replay side effects: timed-out actions may already have succeeded.
        return self._raw(path, args or {})["result"]

    def ready(self, timeout_seconds=45, poll=1.0, on_status=None):
        deadline = time.monotonic() + timeout_seconds
        last_status = {"error": "no_status_received"}
        while time.monotonic() < deadline:
            try:
                state = self.observe("status")
                last_status = {key: state[key] for key in ("ready", "alive", "health", "busy")
                               if key in state}
                if on_status is not None:
                    on_status(last_status)
                if state.get("ready") and state.get("alive", True):
                    return state
            except MinecraftError as exc:
                if exc.code not in {"not_connected", "wrong_server", "not_ready"}: raise
                last_status = {"error": exc.code, "message": str(exc)[:300]}
                if on_status is not None:
                    on_status(last_status)
            time.sleep(poll)
        raise TimeoutError(f"Minecraft bot not ready after {timeout_seconds:g}s; last status: "
                           + json.dumps(last_status, ensure_ascii=False))

    def close(self):
        try:
            if self.token:
                try: self.act("disconnect")
                except (MinecraftError, TransportError): pass
                self.logout()
        finally: self.token = None
