import unittest
from copy import deepcopy

from mcagent.api import MinecraftError, TransportError
from mcagent.perception import normalize_inventory, normalize_world, observe_world, record_observation

STAMP = '2026-11-17T04:00:00+00:00'


def responses():
    return {'status': {'ready': True, 'alive': True, 'pos': [0,64,0], 'dimension': 'overworld'},
            'inventory': {'items': [{'name': 'oak_log', 'count': 2, 'slot': 9},
                                    {'name': 'oak_log', 'count': 3, 'slot': 10}],
                          'held': {'name': 'oak_log', 'count': 2, 'slot': 9}, 'empty_slots': 34},
            'find_blocks': {'blocks': [{'name': 'oak_log', 'pos': [-2,64,0]}]},
            'get_entities': {'entities': [{'id': 1, 'name': 'cow', 'type': 'animal', 'pos': [3.5,64,0]}]},
            'events': {'events': [{'seq': 7, 'type': 'pickup', 'item': 'oak_log'}], 'last_seq': 7, 'has_more': True},
            'advancements': {'ready': True, 'advancements': [{'id': 'minecraft:story/root', 'status': 'completed'}]}}


class FakeAPI:
    def __init__(self): self.calls = []; self.data = responses()
    def observe(self, path, args=None):
        self.calls.append((path, deepcopy(args)))
        if isinstance(self.data[path], Exception): raise self.data[path]
        return deepcopy(self.data[path])


class PerceptionTest(unittest.TestCase):
    def test_inventory_aggregates_slots_without_double_counting_held(self):
        raw = responses()['inventory']
        actual = normalize_inventory(raw)
        self.assertEqual(actual['counts'], {'oak_log': 5})
        self.assertEqual(actual['held'], raw['held'])
        self.assertEqual([i['slot'] for i in actual['items']], [9,10])
        self.assertNotIn('counts', raw)

    def test_invalid_items_and_duplicate_slots_are_explicit(self):
        issues=[]
        actual=normalize_inventory({'items': [{'name':'log','count':2,'slot':1},
                                             {'name':'log','count':2,'slot':1},
                                             {'name':'log','count':True}, {'name':'log','count':-1}]}, issues)
        self.assertEqual(actual['counts'], {'log':2})
        self.assertTrue(issues)
        self.assertIsNone(actual['empty_slots'])

    def test_missing_status_is_unknown_not_healthy_or_ready(self):
        world=normalize_world({}, observed_at=STAMP)
        for key in ('ready','alive','health','food','pos'): self.assertIsNone(world['status'][key])
        self.assertTrue(world['issues'])

    def test_normalization_preserves_metadata_and_does_not_mutate_input(self):
        raw=responses(); original=deepcopy(raw)
        world=normalize_world(raw, observed_at=STAMP, observation_id='snapshot')
        self.assertEqual(raw, original)
        self.assertEqual(world['inventory']['counts'], {'oak_log':5})
        self.assertEqual(world['advancements'], ['minecraft:story/root'])
        proof=world['observations']['snapshot:advancements']
        self.assertEqual(proof['result'], raw['advancements'])
        self.assertEqual(world['blocks'][0]['source']['dimension'], 'overworld')

    def test_summary_uses_only_nearest_not_invented_coordinates(self):
        raw=responses(); raw['find_blocks']={'blocks':{'stone':{'count':100,'nearest':[-3,63,1],'dist':4}}}
        world=normalize_world(raw, observed_at=STAMP)
        self.assertEqual(len(world['blocks']),1)
        self.assertEqual(world['blocks'][0]['pos'], [-3,63,1])
        self.assertTrue(world['blocks'][0]['summary'])

    def test_events_cursor_replay_dedup_and_backlog(self):
        raw=responses()
        raw['events']={'events':[{'seq':6},{'seq':7},{'seq':7}], 'last_seq':7, 'has_more':True}
        world=normalize_world(raw, since=6, observed_at=STAMP)
        self.assertEqual(world['events']['events'], [{'seq':7}])
        self.assertTrue(world['events']['has_more'])
        self.assertEqual(world['events']['last_seq'],7)
        self.assertEqual(world['observations'][next(k for k in world['observations'] if k.endswith(':events'))]['result'],raw['events'])

    def test_cursor_is_supplied_by_c_and_never_restarts_at_zero(self):
        api=FakeAPI()
        first=observe_world(api, since=6)
        observe_world(api, since=first['events']['last_seq'])
        self.assertEqual([args['since'] for path,args in api.calls if path=='events'], [6,7])

    def test_invalid_cursor_does_not_move_backwards_or_lose_received_events(self):
        raw=responses(); raw['events']={'events':[{'seq':9}], 'last_seq':2}
        world=normalize_world(raw, since=7, observed_at=STAMP)
        self.assertEqual(world['events']['last_seq'],9)
        self.assertTrue(world['issues'])

    def test_required_endpoint_errors_propagate(self):
        for endpoint in ('status','inventory'):
            api=FakeAPI(); api.data[endpoint]=MinecraftError('not_ready')
            with self.subTest(endpoint=endpoint), self.assertRaises(MinecraftError): observe_world(api)

    def test_optional_errors_are_visible_and_no_targets_fabricated(self):
        api=FakeAPI(); api.data['find_blocks']=MinecraftError('not_loaded', details={'chunk':1})
        api.data['events']=TransportError('offline')
        world=observe_world(api, since=7)
        self.assertEqual(world['blocks'],[])
        self.assertEqual(world['errors']['find_blocks']['details'], {'chunk':1})
        self.assertEqual(world['errors']['events']['code'],'transport_error')
        self.assertEqual(world['events']['last_seq'],7)

    def test_request_selection_and_source_timestamp(self):
        api=FakeAPI()
        world=observe_world(api, block_types=['oak_log'], radius=16, limit=3,
                            include_entities=False, include_advancements=False)
        self.assertEqual([p for p,_ in api.calls],['status','inventory','find_blocks','events'])
        self.assertEqual(api.calls[2][1], {'types':['oak_log'],'radius':16,'limit':3})
        proof=next(v for v in world['observations'].values() if v['endpoint']=='find_blocks')
        self.assertEqual(proof['args'],api.calls[2][1])
        self.assertTrue(proof['observed_at'].endswith('+00:00'))

    def test_place_and_get_block_refresh_same_cell(self):
        world=normalize_world(responses(), observed_at=STAMP)
        record_observation(world,'place',{'placed':'crafting_table','pos':[1,64,1]}, observed_at=STAMP)
        self.assertEqual(world['blocks'][-1]['name'],'crafting_table')
        record_observation(world,'get_block',{'name':'air','pos':[1,64,1]}, observed_at=STAMP)
        self.assertEqual([b['name'] for b in world['blocks'] if b['pos']==[1,64,1]], ['air'])

    def test_duplicate_observation_id_and_naive_time_rejected(self):
        world=normalize_world({}, observed_at=STAMP)
        record_observation(world,'get_block',{'name':'stone','pos':[1,64,1]}, observation_id='one',observed_at=STAMP)
        with self.assertRaises(ValueError): record_observation(world,'get_block',{},observation_id='one')
        with self.assertRaises(ValueError): normalize_world({}, observed_at='2026-11-17T04:00:00')

    def test_malformed_spatial_response_keeps_raw_and_marks_unknown(self):
        raw=responses(); raw['find_blocks']={'blocks':'invalid'}
        world=normalize_world(raw,observed_at=STAMP)
        self.assertEqual(world['blocks'],[])
        self.assertIn({'endpoint':'find_blocks','field':'blocks','code':'missing_or_invalid'},world['issues'])
        self.assertTrue(any(p['result']=={'blocks':'invalid'} for p in world['observations'].values()))

    def test_empty_entity_refresh_removes_disappeared_targets(self):
        from mcagent.exploration import rank_targets
        w=normalize_world(responses(),observed_at=STAMP)
        record_observation(w,'get_entities',{'entities':[]},args={'radius':24},
                           observed_at='2026-11-17T04:00:01+00:00')
        self.assertEqual(rank_targets(w,['animal'],now='2026-11-17T04:00:01+00:00'),[])

    def test_entity_refresh_respects_type_and_radius_scope(self):
        w=normalize_world(responses(),observed_at=STAMP)
        record_observation(w,'get_entities',{'entities':[{'id':1,'name':'cow','type':'animal','pos':[3.5,64,0]},
                                                       {'id':2,'name':'zombie','type':'hostile','pos':[2,64,0]},
                                                       {'id':3,'name':'cow','type':'animal','pos':[30,64,0]}]},
                           args={'radius':32},observed_at=STAMP)
        record_observation(w,'get_entities',{'entities':[]},args={'radius':10,'types':['hostile']},
                           observed_at='2026-11-17T04:00:01+00:00')
        self.assertNotIn(2,[e['id'] for e in w['entities']])
        self.assertIn(1,[e['id'] for e in w['entities']])
        self.assertIn(3,[e['id'] for e in w['entities']])

    def test_capped_entity_snapshot_does_not_prove_disappearance(self):
        w=normalize_world(responses(),observed_at=STAMP)
        entries=[{'id':100+i,'name':'cow','type':'animal','pos':[1,64,0]} for i in range(40)]
        record_observation(w,'get_entities',{'entities':entries},args={'radius':24},observed_at=STAMP)
        self.assertIn(1,[e['id'] for e in w['entities']])
