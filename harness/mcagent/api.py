"""Defensive client for Minecraft HTTP API. Non-idempotent actions are never auto-retried."""
from __future__ import annotations
import json, math, time
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# stop_signal is served by the local LAN bridge only.  Remote game servers
# return 404 for it; the runner treats any failure as "no stop requested", so
# adding it here cannot break the hosted endpoint.
OBSERVE = {"status", "inventory", "events", "stop_signal"}
QUERY_POST = {"find_blocks", "get_block", "get_entities", "advancements", "window/view"}
# pillar is served by the local LAN bridge (stack a block underfoot and jump).
# The hosted API has no such action; it answers 404, which the caller treats as
# a failed action and falls back to digging.
ACTIONS = {"move_to", "dig", "place", "interact", "use_item", "attack", "pillar",
           "shoot", "craft", "window/act", "equip", "posture",
           "dismount", "drop", "chat", "stop", "connect", "disconnect",
           # /control and /look are part of the official API too: control is the
           # low-level key driver used for fine combat and escaping.
           "control", "look"}
ALLOWED = OBSERVE | QUERY_POST | ACTIONS | {"wait"}

class MinecraftError(RuntimeError):
    def __init__(self, code, message="", details=None):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.details = code, message, details or {}

class TransportError(RuntimeError):
    pass

def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def valid_position(pos, *, block=False):
    """Keep exact coordinates; block evidence must identify one integer grid cell."""
    return (isinstance(pos, (list, tuple)) and len(pos) == 3
            and all(_number(v) and (not block or float(v).is_integer()) for v in pos))

def _redact(value, secrets=()):
    if isinstance(value, dict):
        return {k: ('[REDACTED]' if str(k).lower().replace('-', '_') in
                    {'password', 'token', 'authorization', 'api_key', 'access_token'}
                    else _redact(v, secrets)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    if isinstance(value, str):
        for secret in secrets:
            if isinstance(secret, str) and secret:
                value = value.replace(secret, '[REDACTED]')
    return value

def _integer(value, minimum=0):
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum

def validate_observation(name, args):
    if name not in OBSERVE | QUERY_POST:
        raise ValueError('not an observation endpoint')
    if not isinstance(args, dict):
        raise ValueError('args must be an object')
    validate_action(name, args)
    if name in {'status', 'inventory'} and args:
        raise ValueError(f'{name} does not accept arguments')
    if 'types' in args and (not isinstance(args['types'], list)
                           or not all(isinstance(v, str) and v for v in args['types'])):
        raise ValueError('types must be an array of names')
    if 'radius' in args and (not _number(args['radius']) or args['radius'] <= 0
                            or (name == 'find_blocks' and args['radius'] > 64)):
        raise ValueError('invalid search radius (find_blocks supports 1..64)')
    if name == 'find_blocks' and 'radius' in args and args['radius'] < 1:
        raise ValueError('find_blocks.radius must be within [1,64]')
    if 'limit' in args and (not _integer(args['limit'], 1)
                           or (name == 'events' and args['limit'] > 500)):
        raise ValueError('invalid limit')
    if 'since' in args and not _integer(args['since']):
        raise ValueError('events.since must be a nonnegative integer sequence')
    if 'properties' in args and not isinstance(args['properties'], dict):
        raise ValueError('properties must be an object')
    for key in ('mature', 'include_recipes'):
        if key in args and not isinstance(args[key], bool):
            raise ValueError(f'{key} must be boolean')
    if name == 'get_block' and not valid_position(args.get('pos', [args.get(k) for k in ('x','y','z')]), block=True):
        raise ValueError('get_block requires exact block coordinates')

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
    target = args.get('target')
    if target is not None:
        if not isinstance(target, dict): raise ValueError('target must be an object')
        if 'pos' in target and not valid_position(target['pos']):
            raise ValueError('target.pos must be three finite coordinates')
        for key in ('x', 'y', 'z'):
            if key in target and not _number(target[key]): raise ValueError(f'target.{key} must be finite')
        if 'entity_id' in target and not _integer(target['entity_id']):
            raise ValueError('target.entity_id must be a nonnegative integer')
    if 'entity_id' in args and not _integer(args['entity_id']):
        raise ValueError('entity_id must be a nonnegative integer')
    if name == 'dig' and not valid_position(args.get('pos', [args.get(k) for k in ('x','y','z')]), block=True):
        raise ValueError('dig requires exact block coordinates')
    if 'count' in args and not _integer(args['count'], 1):
        raise ValueError('count must be a positive integer')
    for key in ('timeout', 'range'):
        if key in args and (not _number(args[key]) or args[key] < 0):
            raise ValueError(f'{key} must be finite and nonnegative')
    if name in {"attack", "shoot"} and "entity_id" in args and not isinstance(args["entity_id"], int):
        raise ValueError("entity_id must be an integer")
    if name == "window/act" and not isinstance(args.get("ops"), list):
        raise ValueError("window/act requires ops[]")

@dataclass
class MinecraftClient:
    base_url: str
    timeout: float = 40
    token: str | None = field(default=None, repr=False)
    last_request: dict | None = field(default=None, init=False, repr=False)

    # Tokens die when a second client logs in with the same account (the
    # bridge keeps one session per token) or when they simply expire.  A live
    # leaderboard run cannot afford to die on that: re-login and retry.
    TOKEN_DEAD = {"invalid_token", "token_expired", "not_authenticated",
                  "unauthorized", "auth_required"}

    def __post_init__(self):
        self.base_url = self.base_url.rstrip("/")
        self._creds = None
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http(s)://")
        if not _number(self.timeout) or self.timeout <= 0:
            raise ValueError('timeout must be finite and positive')

    def _raw(self, path, data=None, *, method="POST", retries=0):
        started = time.perf_counter()
        self.last_request = {'endpoint': path.split('?')[0], 'method': method,
                             'attempts': 0, 'http_status': None, 'server_ms': None}
        secrets = (self.token, (data or {}).get('password'))
        try:
            try:
                return self._request(path, data, method=method, retries=retries, secrets=secrets)
            except MinecraftError as exc:
                if (path != "auth/login"
                        and getattr(exc, "code", "") in self.TOKEN_DEAD
                        and self._relogin()):
                    secrets = (self.token, (data or {}).get('password'))
                    return self._request(path, data, method=method,
                                         retries=retries, secrets=secrets)
                raise
        finally:
            self.last_request['elapsed_ms'] = round((time.perf_counter() - started) * 1000, 3)

    def _request(self, path, data=None, *, method='POST', retries=0, secrets=()):
        if path.startswith("/") or ".." in path:
            raise ValueError("invalid API path")
        url = self.base_url + "/" + path
        # The public gateway rejects urllib's default Python-urllib signature.
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": "mcagent-harness/1.0"}
        if self.token and path != 'auth/login':
            headers["Authorization"] = f"Bearer {self.token}"
        body = None if method == "GET" else json.dumps(data if data is not None else {}).encode()
        req = Request(url, body, headers, method=method)
        for attempt in range(retries + 1):
            self.last_request['attempts'] = attempt + 1
            http_status = 200
            try:
                with urlopen(req, timeout=self.timeout) as response:
                    http_status = getattr(response, "status", 200)
                    payload = json.loads(response.read().decode("utf-8"))
                self.last_request['http_status'] = http_status
                break
            except HTTPError as exc:
                http_status = exc.code
                self.last_request['http_status'] = http_status
                raw = exc.read().decode("utf-8", errors="replace")
                try: payload = json.loads(raw)
                except ValueError:
                    payload = {"ok": False, "error": {"code": f"http_{exc.code}", "message": raw[:300]}}
                if (exc.code == 429 or 500 <= exc.code <= 599) and attempt < retries:
                    delay = min(2**attempt, 4)
                    try: delay = min(max(float(exc.headers.get('Retry-After', delay)), 0), 4)
                    except (TypeError, ValueError, AttributeError): pass
                    time.sleep(delay)
                    continue
                break
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                if attempt < retries:
                    time.sleep(min(2**attempt, 4))
                    continue
                self.last_request['error_code'] = 'transport_error'
                raise TransportError(_redact(f"{method} {path}: {type(exc).__name__}: {exc}", secrets)) from None
        if not isinstance(payload, dict):
            raise TransportError(f"{path}: response is not a JSON object")
        self.last_request['server_ms'] = payload.get('ms') if _number(payload.get('ms')) else None
        if payload.get("ok") is not True or http_status != 200:
            error = payload.get("error")
            if not isinstance(error, dict):
                error = {}
            code = error.get("code") or (f"http_{http_status}" if http_status != 200 else "invalid_response")
            # Gateways can return problem-details JSON instead of the game's envelope.
            message = error.get("message") or ": ".join(
                str(payload[key]) for key in ("title", "detail") if payload.get(key))
            if not message:
                message = "API response did not include ok=true or an error message"
            self.last_request['error_code'] = _redact(str(code), secrets)
            details = {**error, 'http_status': http_status}
            raise MinecraftError(_redact(str(code), secrets), _redact(str(message), secrets),
                                 _redact(details, secrets))
        return payload

    def login(self, username, password):
        if not isinstance(username, str) or not username.strip() or not isinstance(password, str) or not password:
            raise ValueError("missing skin credentials")
        token = self._raw("auth/login", {"username": username, "password": password}).get('token')
        if not isinstance(token, str) or not token:
            raise TransportError('auth/login: successful response is missing token')
        self.token = token
        self._creds = (username, password)

    def _relogin(self) -> bool:
        """Refresh an expired/superseded token.  Returns success."""
        if not self._creds:
            return False
        username, password = self._creds
        try:
            payload = self._request("auth/login",
                                    {"username": username,
                                     "password": password})
        except (MinecraftError, TransportError, ValueError):
            return False
        token = payload.get("token") if isinstance(payload, dict) else None
        if isinstance(token, str) and token:
            self.token = token
            self.last_request['relogin'] = True
            return True
        return False

    def logout(self):
        if not self.token: return
        try: self._raw("auth/logout", {})
        finally: self.token = None

    def observe(self, path, args=None):
        args = {} if args is None else args
        validate_observation(path, args)
        # Kept in the legacy query interface, but opening a window may move the
        # bot or change window state. It is not a replay-safe read operation.
        retries = 0 if path == 'window/view' else 2
        if path == "events" and args:
            payload = self._raw("events?" + urlencode(args), method="GET", retries=retries)
        else:
            payload = self._raw(path, args, method="GET" if path in OBSERVE else "POST", retries=retries)
        return self._result(path, payload)

    @staticmethod
    def _result(path, payload):
        if not isinstance(payload.get('result'), dict):
            raise TransportError(f'{path}: successful response is missing a result object')
        return payload['result']

    def act(self, path, args=None):
        if path not in ACTIONS: raise ValueError("not an action endpoint")
        args = {} if args is None else args
        validate_action(path, args)
        # Never replay side effects: timed-out actions may already have succeeded.
        return self._result(path, self._raw(path, args))

    def ready(self, timeout_seconds=45, poll=1.0, on_status=None):
        if not _number(timeout_seconds) or timeout_seconds <= 0 or not _number(poll) or poll <= 0:
            raise ValueError('ready timeout and poll must be finite and positive')
        deadline = time.monotonic() + timeout_seconds
        last_status = {"error": "no_status_received"}
        while time.monotonic() < deadline:
            try:
                state = self.observe("status")
                last_status = {key: state[key] for key in ("ready", "alive", "health", "busy")
                               if key in state}
                if on_status is not None:
                    on_status(last_status)
                if state.get("ready") is True and state.get("alive") is True:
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
