"""Member A world observations. C owns persistence, cursor storage and execution."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from .api import MinecraftError, TransportError, valid_position, validate_observation

SCHEMA_VERSION = 'member-a.world.v1'
SPATIAL_ENDPOINTS = {'find_blocks', 'get_block', 'get_entities', 'place'}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def parse_time(value):
    if isinstance(value, datetime):
        stamp = value
    elif isinstance(value, str):
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    else:
        raise ValueError('observation time must be a timezone-aware UTC timestamp')
    if stamp.tzinfo is None:
        raise ValueError('observation time must include a timezone')
    return stamp.astimezone(timezone.utc)


def normalize_inventory(raw, issues=None):
    """Count items[] once; held/armor are views and are not added a second time."""
    issues = issues if issues is not None else []
    inventory = deepcopy(raw) if isinstance(raw, dict) else {}
    items = inventory.get('items')
    counts = Counter()
    if not isinstance(items, list):
        issues.append({'endpoint': 'inventory', 'field': 'items', 'code': 'missing_or_invalid'})
        items = []
    slots = set()
    for item in items:
        if (not isinstance(item, dict) or not isinstance(item.get('name'), str)
                or not item['name'] or not isinstance(item.get('count'), int)
                or isinstance(item['count'], bool) or item['count'] < 0):
            issues.append({'endpoint': 'inventory', 'field': 'items', 'code': 'invalid_item'})
            continue
        slot = item.get('slot')
        if isinstance(slot, int) and not isinstance(slot, bool):
            if slot in slots:
                issues.append({'endpoint': 'inventory', 'field': 'slot', 'code': 'duplicate_slot'})
                continue
            slots.add(slot)
        counts[item['name']] += item['count']
    empty = inventory.get('empty_slots')
    if not isinstance(empty, int) or isinstance(empty, bool) or empty < 0:
        empty = None
    inventory.update(items=items, counts=dict(counts), empty_slots=empty)
    return inventory


def _spatial_records(endpoint, result):
    if endpoint == 'find_blocks':
        blocks = result.get('blocks', [])
        if isinstance(blocks, list):
            return 'blocks', [deepcopy(b) for b in blocks if isinstance(b, dict)]
        if isinstance(blocks, dict):
            return 'blocks', [dict(deepcopy(b), name=name, pos=deepcopy(b.get('nearest')),
                                   summary=True) for name, b in blocks.items() if isinstance(b, dict)]
    if endpoint == 'get_block':
        return 'blocks', [deepcopy(result)]
    if endpoint == 'place' and isinstance(result.get('placed'), str) and result['placed']:
        return 'blocks', [dict(deepcopy(result), name=result['placed'])]
    if endpoint == 'get_entities' and isinstance(result.get('entities'), list):
        return 'entities', [deepcopy(e) for e in result['entities'] if isinstance(e, dict)]
    return 'blocks', []


def record_observation(world, endpoint, result, *, args=None, observed_at=None,
                       observation_id=None, request=None):
    """Attach API evidence (including C's successful place result), never model output.

    The exact raw response is retained in the ledger. A new observation replaces
    older evidence at the same block cell/entity id in the same dimension.
    """
    if not isinstance(result, dict):
        raise ValueError('API result must be an object')
    stamp = parse_time(observed_at or utc_now()).isoformat()
    identity = observation_id or uuid4().hex
    ledger = world.setdefault('observations', {})
    if identity in ledger:
        raise ValueError('observation id already exists')
    dimension = world.get('status', {}).get('dimension')
    source = {'observation_id': identity, 'endpoint': endpoint,
              'observed_at': stamp, 'dimension': dimension}
    ledger[identity] = {**source, 'args': deepcopy(args or {}), 'result': deepcopy(result)}
    if request is not None:
        ledger[identity]['request'] = deepcopy(request)
    if endpoint not in SPATIAL_ENDPOINTS:
        return source
    expected = {'find_blocks': ('blocks', (list, dict)), 'get_entities': ('entities', (list,))}
    if endpoint in expected:
        key, types = expected[endpoint]
        if not isinstance(result.get(key), types):
            world.setdefault('issues', []).append(
                {'endpoint': endpoint, 'field': key, 'code': 'missing_or_invalid'})
    kind, entries = _spatial_records(endpoint, result)
    records = world.setdefault(kind, [])
    # A complete entity snapshot can disprove old targets inside its scope.
    # At the documented 40-entity cap, absence may only mean truncation: retain
    # old evidence until its TTL instead of treating it as a disappearance.
    raw_entities = result.get('entities')
    origin = world.get('status', {}).get('pos')
    if (endpoint == 'get_entities' and isinstance(raw_entities, list) and len(raw_entities) < 40
            and valid_position(origin)):
        import math
        radius = (args or {}).get('radius', 32)
        types = (args or {}).get('types')
        returned_ids = {entry.get('id') for entry in entries if isinstance(entry.get('id'), int)}
        retained = []
        for record in records:
            prior = record.get('source', {})
            matches_type = not types or record.get('name') in types or record.get('type') in types
            covered = (prior.get('dimension') == dimension and prior.get('endpoint') == endpoint
                       and parse_time(prior['observed_at']) <= parse_time(stamp)
                       and valid_position(record.get('pos')) and matches_type
                       and math.dist(origin, record['pos']) <= radius)
            if not covered or record.get('id') in returned_ids:
                retained.append(record)
        records[:] = retained
    for entry in entries:
        key = entry.get('id') if kind == 'entities' else entry.get('pos')
        # Missing coordinates remain visible in raw evidence, never become targets.
        if key is None:
            world.setdefault('issues', []).append(
                {'endpoint': endpoint, 'field': 'pos/id', 'code': 'missing_target_identity'})
            continue
        previous = next((b for b in records if b.get('source', {}).get('dimension') == dimension
                         and (b.get('id') if kind == 'entities' else b.get('pos')) == key), None)
        if previous is not None:
            if parse_time(previous['source']['observed_at']) > parse_time(stamp):
                continue
            records.remove(previous)
        entry['source'] = deepcopy(source)
        records.append(entry)
    return source


def normalize_world(responses, *, since=0, observed_at=None, observation_id=None):
    """Normalize already-fetched result dictionaries; preserve unknowns as None."""
    validate_observation('events', {'since': since})
    stamp = parse_time(observed_at or utc_now()).isoformat()
    issues = []
    status = deepcopy(responses.get('status', {}))
    if not isinstance(status, dict):
        status = {}
        issues.append({'endpoint': 'status', 'code': 'invalid_result'})
    for key in ('ready', 'alive', 'pos', 'health', 'food', 'busy', 'dimension'):
        status.setdefault(key, None)
    events = deepcopy(responses.get('events', {}))
    if not isinstance(events, dict):
        events = {}
        issues.append({'endpoint': 'events', 'code': 'invalid_result'})
    event_list = events.get('events', [])
    if not isinstance(event_list, list):
        event_list = []
        issues.append({'endpoint': 'events', 'field': 'events', 'code': 'invalid_list'})
    # Ignore replayed seq <= since and duplicates, keeping the API order and details.
    filtered, seen = [], set()
    for event in event_list:
        seq = event.get('seq') if isinstance(event, dict) else None
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            issues.append({'endpoint': 'events', 'field': 'seq', 'code': 'invalid_sequence'})
        elif seq > since and seq not in seen:
            filtered.append(event)
            seen.add(seq)
    last_seq = events.get('last_seq', since)
    if not isinstance(last_seq, int) or isinstance(last_seq, bool) or last_seq < since:
        last_seq = since
        issues.append({'endpoint': 'events', 'field': 'last_seq', 'code': 'invalid_cursor'})
    last_seq = max([last_seq, since, *seen])
    events.update(events=filtered, last_seq=last_seq)
    advancement_result = responses.get('advancements', {})
    entries = advancement_result.get('advancements', []) if isinstance(advancement_result, dict) else []
    if not isinstance(entries, list):
        entries = []
        issues.append({'endpoint': 'advancements', 'code': 'invalid_list'})
    world = {'schema_version': SCHEMA_VERSION, 'status': status,
             'inventory': normalize_inventory(responses.get('inventory', {}), issues),
             'blocks': [], 'entities': [], 'events': events,
             'advancements': [a['id'] for a in entries if isinstance(a, dict) and isinstance(a.get('id'), str)],
             'observed_at': stamp, 'observations': {}, 'issues': issues, 'errors': {}}
    prefix = observation_id or uuid4().hex
    for endpoint, result in responses.items():
        if isinstance(result, dict):
            record_observation(world, endpoint, result, observed_at=stamp,
                               observation_id=f'{prefix}:{endpoint}')
    return world


def observe_world(client, *, since=0, block_types=None, radius=24, limit=20,
                  entity_types=None, include_blocks=True, include_entities=True,
                  include_events=True, include_advancements=True):
    """Read a non-atomic world snapshot without acting or storing C's cursor.

    status/inventory errors propagate. Optional endpoint failures are reported in
    world.errors; their missing evidence cannot produce exploration candidates.
    """
    block_args = {'radius': radius, 'limit': limit}
    if block_types is not None:
        block_args['types'] = block_types
    entity_args = {'radius': radius}
    if entity_types is not None:
        entity_args['types'] = entity_types
    queries = [('status', {}), ('inventory', {})]
    if include_blocks: queries.append(('find_blocks', block_args))
    if include_entities: queries.append(('get_entities', entity_args))
    if include_events: queries.append(('events', {'since': since, 'limit': 50}))
    if include_advancements:
        queries.append(('advancements', {'status': 'completed', 'include_recipes': False}))
    validate_observation('events', {'since': since})
    for endpoint, args in queries:
        validate_observation(endpoint, args)
    responses, evidence, errors = {}, [], {}

    def fetch(item):
        endpoint, args = item
        try:
            result = client.observe(endpoint, args or None)
            if not isinstance(result, dict):
                raise TransportError(f'{endpoint}: result is not an object')
            return endpoint, args, result, utc_now(), None
        except (MinecraftError, TransportError) as exc:
            return endpoint, args, None, None, exc

    # The six endpoints are independent HTTP calls and the server handles them
    # concurrently: serial reads cost ~8s per step, parallel reads ~1.6s.
    with ThreadPoolExecutor(max_workers=max(2, len(queries))) as pool:
        fetched = list(pool.map(fetch, queries))
    for endpoint, args, result, stamp, exc in fetched:
        if exc is not None:
            if endpoint in {'status', 'inventory'}:
                raise exc
            errors[endpoint] = {'code': getattr(exc, 'code', 'transport_error'),
                                'message': str(exc),
                                'details': deepcopy(getattr(exc, 'details', {}))}
            continue
        responses[endpoint] = result
        evidence.append((endpoint, args, deepcopy(result), stamp, None))
    world = normalize_world(responses, since=since)
    world.update(observations={}, blocks=[], entities=[], errors=errors)
    for endpoint, args, result, stamp, request in evidence:
        record_observation(world, endpoint, result, args=args, observed_at=stamp, request=request)
    return world
