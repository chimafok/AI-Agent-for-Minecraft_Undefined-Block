"""Member A offline exploration demo and opt-in read-only live acceptance."""
from __future__ import annotations

import argparse
import json
import os
from copy import deepcopy
from pathlib import Path

from .api import MinecraftClient
from .config import load_env_file
from .exploration import invalidate_target, next_exploration_action, rank_targets
from .perception import observe_world, record_observation, utc_now

OUTPUT_DIR = Path(__file__).resolve().parents[2] / 'test' / 'cache'


class DemoAPI:
    """Small observed world fixture, not a physics/pathfinding simulator."""
    def __init__(self):
        self.calls = []
        self.last_request = None

    def observe(self, path, args=None):
        self.calls.append({'endpoint': path, 'args': deepcopy(args)})
        self.last_request = {'endpoint': path, 'attempts': 1, 'elapsed_ms': 0,
                             'server_ms': 0, 'http_status': 200}
        return deepcopy({
            'status': {'ready': True, 'alive': True, 'pos': [0,64,0],
                       'dimension': 'overworld', 'health': 20, 'food': 20, 'busy': None},
            'inventory': {'items': [{'name':'oak_log','count':2,'slot':9},
                                    {'name':'oak_log','count':3,'slot':10}], 'empty_slots':34},
            'find_blocks': {'blocks': [{'name':'oak_log','pos':[-2,64,0],'dist':2},
                                       {'name':'oak_log','pos':[6,64,0],'dist':6}]},
            'get_entities': {'entities':[{'id':7,'type':'hostile','name':'zombie','pos':[-2,64,0]}]},
            'events': {'events':[{'seq':7,'type':'pickup','item':'oak_log','count':1}], 'last_seq':7},
            'advancements': {'advancements':[{'id':'minecraft:story/root','status':'completed'}]},
            'get_block': {'name':'oak_log','pos':[6,64,0],'diggable':True},
        }[path])


def _target_summary(target):
    return {key: deepcopy(target[key]) for key in
            ('name','kind','pos','distance','risk','score','source','move_to','dig') if key in target}


def run_offline():
    api = DemoAPI()
    world = observe_world(api, block_types=['oak_log'], since=6)
    stamp = world['observed_at']
    targets = rank_targets(world, ['oak_log'], now=stamp)
    decision = next_exploration_action(world, ['oak_log'], now=stamp)
    expired = next_exploration_action(world, ['oak_log'], now='2099-01-01T00:00:00+00:00')
    invalidate_target(world, targets[0], 'path_not_found')
    after_failure = rank_targets(world, ['oak_log'], now=stamp)
    fresh = api.observe('get_block', {'pos': targets[0]['pos']})
    record_observation(world, 'get_block', fresh, args={'pos': targets[0]['pos']}, observed_at=stamp)
    refreshed = rank_targets(world, ['oak_log'], now=stamp)
    second = observe_world(api, since=world['events']['last_seq'], block_types=['oak_log'])
    checks = {'inventory_counts': world['inventory']['counts'] == {'oak_log':5},
              'safer_target_first': bool(targets) and targets[0]['pos'] == [6,64,0],
              'no_invented_y_for_move': 'y' not in targets[0]['move_to'],
              'expired_requires_observation': expired['action'] == 'find_blocks',
              'failure_excluded_until_refresh': all(t['pos'] != [6,64,0] for t in after_failure),
              'refresh_restores_target': refreshed[0]['pos'] == [6,64,0],
              'event_cursor_forwarded': [c['args']['since'] for c in api.calls if c['endpoint']=='events'] == [6,7],
              'no_replayed_events': second['events']['events'] == []}
    return {'mode':'offline', 'at':utc_now(), 'outcome':'pass' if all(checks.values()) else 'fail',
            'checks':checks, 'candidates':[_target_summary(t) for t in targets],
            'decision':decision, 'world_example':world, 'queries':api.calls}


def run_live():
    """Use locally configured credentials; no models, move/dig/craft or RCON."""
    load_env_file()
    missing = [k for k in ('MC_AGENT_USERNAME','MC_AGENT_PASSWORD') if not os.environ.get(k)]
    if missing: raise ValueError('Missing local settings: ' + ', '.join(missing))
    base = os.environ.get('MC_AGENT_API_URL', 'https://apiin.nmo.net.cn/api/v1')
    client = MinecraftClient(base, timeout=15)
    if not base.startswith('https://'): raise ValueError('Live credentials require HTTPS')
    calls=[]
    class ObservedClient:
        @property
        def last_request(self): return client.last_request
        def observe(self, path, args=None):
            try: return client.observe(path, args)
            finally: calls.append(deepcopy(client.last_request))
    try:
        client.login(os.environ['MC_AGENT_USERNAME'], os.environ['MC_AGENT_PASSWORD'])
        login_metric = deepcopy(client.last_request)
        client.ready(timeout_seconds=60)
        world = observe_world(ObservedClient(), block_types=['oak_log','birch_log','spruce_log','cherry_log'], limit=10)
        candidates = rank_targets(world, ['oak_log','birch_log','spruce_log','cherry_log'])
        queried_block = None
        if candidates:
            pos = candidates[0]['pos']
            queried_block = ObservedClient().observe('get_block', {'pos':pos})
            record_observation(world,'get_block',queried_block,args={'pos':pos})
            candidates = rank_targets(world,['oak_log','birch_log','spruce_log','cherry_log'])
        second = observe_world(ObservedClient(), since=world['events']['last_seq'],
                               include_blocks=False, include_entities=False, include_advancements=False)
        checks = {'login_and_ready':world['status']['ready'] is True and world['status']['alive'] is True,
                  'required_observations':not world['errors'],
                  'cursor_not_backwards':second['events']['last_seq'] >= world['events']['last_seq'],
                  'grounded_log_candidate':bool(candidates),
                  'get_block':queried_block is not None}
        # Keep the public report free of username, chat and credential material.
        return {'mode':'live-read-only', 'at':utc_now(), 'base_url':base,
                'outcome':'pass' if all(checks.values()) else 'partial', 'checks':checks,
                'status':{k:world['status'].get(k) for k in ('ready','alive','health','food','pos','dimension')},
                'inventory_counts':world['inventory']['counts'],
                'entities_count':len(world['entities']), 'advancements_count':len(world['advancements']),
                'events_cursor':{'since':0,'last_seq':world['events']['last_seq'],
                                 'next_since':world['events']['last_seq'],'next_last_seq':second['events']['last_seq']},
                'errors':{k:{'code':v['code']} for k,v in world['errors'].items()},
                'candidates':[_target_summary(t) for t in candidates],
                'decision':next_exploration_action(world,['oak_log','birch_log','spruce_log','cherry_log']),
                'request_metrics':[login_metric,*calls]}
    finally:
        client.close()


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true',help='Login to the configured authorized test API and query only')
    parser.add_argument('--output',type=Path)
    opts=parser.parse_args(argv)
    output=opts.output or OUTPUT_DIR / ('member-a-live.json' if opts.live else 'member-a-offline.json')
    try:
        report=run_live() if opts.live else run_offline()
    except Exception as exc:
        # Error types/codes are useful; raw credential/config exception text is not.
        report={'mode':'live-read-only' if opts.live else 'offline','at':utc_now(),
                'outcome':'failed','error_type':type(exc).__name__,
                'error_code':getattr(exc,'code',None)}
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k not in {'world_example','queries'}},ensure_ascii=False))
    print(json.dumps({'report':str(output)},ensure_ascii=False))
    return 0 if report['outcome']=='pass' else 2


if __name__ == '__main__':
    raise SystemExit(main())
