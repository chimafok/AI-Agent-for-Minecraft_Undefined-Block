"""Deterministic exploration candidates grounded in Member A API observations."""
from __future__ import annotations

import math
from copy import deepcopy

from .api import _number, valid_position
from .perception import _spatial_records, observe_world, parse_time, utc_now


def _evidence_key(record, kind):
    pos, name = record.get('pos'), record.get('name')
    if not isinstance(name, str) or not valid_position(pos, block=kind == 'block'):
        return None
    if kind == 'entity':
        entity_id, entity_type = record.get('id'), record.get('type')
        if (not isinstance(entity_id, int) or isinstance(entity_id, bool) or entity_id < 0
                or not isinstance(entity_type, str)):
            return None
        return name, tuple(pos), entity_id, entity_type
    return name, tuple(pos)


def _grounded(world, record, kind, now, max_age, evidence_cache):
    source = record.get('source')
    if not isinstance(source, dict): return False
    identity = source.get('observation_id')
    if not isinstance(identity, str) or not identity: return False
    proof = world.get('observations', {}).get(identity)
    if not isinstance(proof, dict): return False
    if not isinstance(proof.get('result'), dict): return False
    if any(proof.get(k) != source.get(k) for k in ('endpoint', 'observed_at', 'dimension')):
        return False
    if source.get('dimension') != world.get('status', {}).get('dimension'):
        return False
    # A missing dimension cannot distinguish identical coordinates in other worlds.
    if not source.get('dimension'): return False
    try: age = (parse_time(now) - parse_time(source['observed_at'])).total_seconds()
    except (ValueError, TypeError, KeyError): return False
    if not 0 <= age <= max_age: return False
    if record.get('invalidated'): return False
    pos = record.get('pos')
    if not valid_position(pos, block=kind == 'block'): return False
    endpoint = source.get('endpoint')
    if endpoint not in ({'get_entities'} if kind == 'entity' else {'find_blocks', 'get_block', 'place'}):
        return False
    if kind == 'entity' and (not isinstance(record.get('id'), int)
                             or isinstance(record['id'], bool) or record['id'] < 0):
        return False
    # Index each response once per ranking call, rather than deep-copying and
    # scanning its whole block list for every candidate (quadratic work).
    if identity not in evidence_cache:
        _, originals = _spatial_records(endpoint, proof['result'])
        evidence_cache[identity] = {_evidence_key(original, kind) for original in originals}
        evidence_cache[identity].discard(None)
    key = _evidence_key(record, kind)
    return key is not None and key in evidence_cache[identity]


def _key(record):
    source = record.get('source', {})
    return (source.get('dimension'), record.get('kind', 'block'),
            record.get('id') if record.get('kind') == 'entity' else tuple(record.get('pos', [])))


def invalidate_target(world, target, reason='execution_failed'):
    """C reports a failed/consumed target. A fresh observation can restore it."""
    key = _key(target)
    for kind, records in (('block', world.get('blocks', [])), ('entity', world.get('entities', []))):
        for record in records:
            if _key(dict(record, kind=kind)) == key:
                record['invalidated'] = str(reason)


def rank_targets(world, target_types=None, *, radius=64, limit=20,
                 max_age_seconds=30, now=None, priorities=None, risk_weight=10,
                 include_open_cells=False):
    """Score = 3D distance + risk_weight * observed danger - task priority.

    Danger uses fresh API-reported hostiles/lava/fire only. It is not a proof of
    path safety or reachability; C must validate before executing each action.
    """
    if not _number(radius) or radius <= 0: raise ValueError('radius must be positive')
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError('limit must be a positive integer')
    if not _number(max_age_seconds) or max_age_seconds < 0:
        raise ValueError('max_age_seconds must be nonnegative')
    if not _number(risk_weight) or risk_weight < 0: raise ValueError('risk_weight must be nonnegative')
    if target_types is not None and (not isinstance(target_types, (list, tuple))
                                    or not all(isinstance(t, str) and t for t in target_types)):
        raise ValueError('target_types must contain names')
    priorities = priorities or {}
    if not isinstance(priorities, dict) or not all(_number(v) for v in priorities.values()):
        raise ValueError('priorities must map names to finite scores')
    status = world.get('status', {})
    if status.get('ready') is not True or status.get('alive') is not True:
        return []
    origin = status.get('pos')
    if not valid_position(origin): return []
    now = now or utc_now()
    parse_time(now)
    wanted = set(target_types) if target_types is not None else None
    fresh, evidence_cache = [], {}
    for kind, records in (('block', world.get('blocks', [])), ('entity', world.get('entities', []))):
        for record in records:
            if not isinstance(record, dict): continue
            age_limit = min(max_age_seconds, 5) if kind == 'entity' else max_age_seconds
            if _grounded(world, record, kind, now, age_limit, evidence_cache):
                fresh.append((kind, record))
    dangers = [(record['pos'], 8 if kind == 'entity' else 4) for kind, record in fresh
               if ((kind == 'entity' and record.get('type') == 'hostile')
                   or (kind == 'block' and record.get('name') in {'lava', 'fire', 'soul_fire'}))]
    candidates = []
    for kind, record in fresh:
        name, pos = record.get('name'), record['pos']
        if not isinstance(name, str) or not name or name == 'void_air':
            continue
        if name in {'air', 'cave_air'} and not include_open_cells:
            continue
        if wanted is not None and name not in wanted and record.get('type') not in wanted:
            continue
        distance = math.dist(origin, pos)
        if distance > radius: continue
        risk = max([max(0, 1 - math.dist(pos, danger) / reach) for danger, reach in dangers] or [0])
        target = deepcopy(record)
        target.update(kind=kind, distance=distance, risk=risk,
                      risk_basis='fresh_observed_hostiles_lava_fire', path_verified=False,
                      score=distance + risk_weight * risk - priorities.get(name, 0))
        if kind == 'entity' and (record.get('type') == 'item' or name == 'item'):
            # The upstream entity_id movement clamps range to >=2. Use the
            # observed drop position to reach pickup distance instead.
            target['move_to'] = {'x': pos[0], 'y': pos[1], 'z': pos[2], 'range': 0.5}
        else:
            target['move_to'] = ({'entity_id': record['id'], 'range': 2} if kind == 'entity'
                                 else {'x': pos[0], 'z': pos[2], 'range': 2})
        if (kind == 'block' and record.get('diggable') is not False
                and name not in {'air', 'cave_air', 'lava', 'water', 'fire', 'soul_fire'}):
            target['dig'] = {'pos': deepcopy(pos), 'collect': True}
        candidates.append(target)
    candidates.sort(key=lambda t: (t['score'], t['distance'], t['name'], tuple(t['pos'])))
    return candidates[:limit]


def search_targets(client, target_types, *, since=0, radius=24, limit=20):
    """Return both the fresh world and candidates; never execute a game action."""
    world = observe_world(client, since=since, block_types=target_types, radius=radius, limit=limit)
    return world, rank_targets(world, target_types, radius=radius, limit=limit)


def next_exploration_action(world, target_types=None, *, now=None, max_age_seconds=30):
    """Produce the existing reason/action/args format, not a new Planner schema."""
    status = world.get('status', {})
    if status.get('ready') is not True or status.get('alive') is not True or status.get('busy'):
        return {'reason': 'Wait for a ready, alive and idle bot before exploration',
                'action': 'wait', 'args': {'seconds': 1}}
    wanted = target_types if target_types is not None else ['oak_log', 'birch_log', 'spruce_log']
    candidates = rank_targets(world, wanted, now=now, max_age_seconds=max_age_seconds)
    if not candidates:
        return {'reason': 'No fresh grounded target; observe again before moving or digging',
                'action': 'find_blocks', 'args': {'types': list(wanted), 'radius': 24, 'limit': 20}}
    target = candidates[0]
    origin = status.get('pos')
    horizontal_distance = math.hypot(target['pos'][0] - origin[0], target['pos'][2] - origin[2])
    if 'dig' in target and (target['distance'] <= 4 or horizontal_distance <= target['move_to']['range']):
        return {'reason': 'Dig the observed block using API auto-approach; verify inventory afterwards',
                'action': 'dig', 'args': deepcopy(target['dig'])}
    return {'reason': 'Approach a fresh API-observed target; reobserve after movement',
            'action': 'move_to', 'args': deepcopy(target['move_to'])}
