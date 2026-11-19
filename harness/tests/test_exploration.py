import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from mcagent.api import MinecraftClient
from mcagent.exploration import invalidate_target, next_exploration_action, rank_targets, search_targets
from mcagent.perception import normalize_world, record_observation

STAMP='2026-11-17T04:00:00+00:00'


def world():
    return normalize_world({'status':{'ready':True,'alive':True,'pos':[0,64,0],'dimension':'overworld'},
                            'inventory':{'items':[]},
                            'find_blocks':{'blocks':[{'name':'oak_log','pos':[2,64,0]},
                                                     {'name':'oak_log','pos':[6,64,0]}]}}, observed_at=STAMP)


class ExplorationTest(unittest.TestCase):
    def test_nearest_candidate_and_horizontal_move_exact_dig(self):
        target=rank_targets(world(),['oak_log'],now=STAMP)[0]
        self.assertEqual(target['pos'],[2,64,0])
        self.assertEqual(target['move_to'],{'x':2,'z':0,'range':2})
        self.assertEqual(target['dig'],{'pos':[2,64,0],'collect':True})
        self.assertFalse(target['path_verified'])

    def test_filter_radius_limit_type_and_priority(self):
        w=world()
        self.assertEqual(len(rank_targets(w,['oak_log'],radius=3,limit=1,now=STAMP)),1)
        self.assertEqual(rank_targets(w,['diamond_ore'],now=STAMP),[])
        record_observation(w,'get_block',{'name':'birch_log','pos':[5,64,0]},observed_at=STAMP)
        targets=rank_targets(w,['oak_log','birch_log'],priorities={'birch_log':10},now=STAMP)
        self.assertEqual(targets[0]['name'],'birch_log')

    def test_observed_hostile_changes_ranking(self):
        w=world()
        record_observation(w,'get_entities',{'entities':[{'id':1,'name':'zombie','type':'hostile','pos':[2,64,0]}]},observed_at=STAMP)
        targets=rank_targets(w,['oak_log'],now=STAMP)
        self.assertEqual(targets[0]['pos'],[6,64,0])
        self.assertGreater(targets[0]['risk'],0)

    def test_fabricated_position_or_missing_proof_rejected(self):
        for tamper in ('position','source','invalid_id','ledger'):
            w=world()
            if tamper=='position': w['blocks'][0]['pos']=[999,10,999]
            elif tamper=='source': w['blocks'][0]['source']['observation_id']='model-output'
            elif tamper=='invalid_id': w['blocks'][0]['source']['observation_id']=[]
            else: w['observations']={}
            targets=rank_targets(w,['oak_log'],now=STAMP)
            self.assertNotIn([999,10,999],[t['pos'] for t in targets])
            self.assertNotIn([2,64,0],[t['pos'] for t in targets])

    def test_fractional_nan_bool_block_positions_are_not_rounded_into_cells(self):
        for pos in ([-0.5,64,0],[float('nan'),64,0],[True,64,0],[1,2]):
            w=world(); w['blocks']=[]
            record_observation(w,'get_block',{'name':'oak_log','pos':pos},observed_at=STAMP)
            self.assertEqual(rank_targets(w,['oak_log'],now=STAMP),[])

    def test_negative_integer_cell_is_kept_exactly(self):
        w=world(); w['blocks']=[]
        record_observation(w,'get_block',{'name':'oak_log','pos':[-1,64,-2]},observed_at=STAMP)
        self.assertEqual(rank_targets(w,['oak_log'],now=STAMP)[0]['dig']['pos'],[-1,64,-2])

    def test_expired_future_and_wrong_dimension_are_rejected(self):
        self.assertEqual(rank_targets(world(),['oak_log'],now='2026-11-17T04:00:31+00:00'),[])
        self.assertEqual(rank_targets(world(),['oak_log'],now='2026-11-17T03:59:59+00:00'),[])
        w=world(); w['status']['dimension']='the_nether'
        self.assertEqual(rank_targets(w,['oak_log'],now=STAMP),[])

    def test_unknown_state_or_dimension_produces_no_action_target(self):
        for key in ('ready','alive','dimension','pos'):
            w=world(); w['status'][key]=None
            self.assertEqual(rank_targets(w,['oak_log'],now=STAMP),[])

    def test_failed_target_requires_new_observation(self):
        w=world(); target=rank_targets(w,['oak_log'],now=STAMP)[0]
        invalidate_target(w,target,'path_not_found')
        self.assertEqual(rank_targets(w,['oak_log'],now=STAMP)[0]['pos'],[6,64,0])
        record_observation(w,'get_block',{'name':'oak_log','pos':[2,64,0]},observed_at=STAMP)
        self.assertEqual(rank_targets(w,['oak_log'],now=STAMP)[0]['pos'],[2,64,0])

    def test_disappeared_target_is_not_reused(self):
        w=world()
        record_observation(w,'get_block',{'name':'air','pos':[2,64,0]},observed_at=STAMP)
        self.assertNotIn([2,64,0],[t['pos'] for t in rank_targets(w,['oak_log'],now=STAMP)])

    def test_entities_have_shorter_lifetime_and_use_observed_id(self):
        w=world()
        record_observation(w,'get_entities',{'entities':[{'id':7,'name':'cow','type':'animal','pos':[3.5,64,0]}]},observed_at=STAMP)
        target=rank_targets(w,['animal'],now=STAMP)[0]
        self.assertEqual(target['move_to'],{'entity_id':7,'range':2})
        self.assertNotIn('dig',target)
        self.assertEqual(rank_targets(w,['animal'],now='2026-11-17T04:00:06+00:00'),[])

    def test_item_candidate_uses_observed_position_for_pickup_distance(self):
        w=world()
        record_observation(w,'get_entities',{'entities':[{'id':7,'name':'item','type':'item','pos':[-3.5,64.25,-0.5]}]},observed_at=STAMP)
        target=rank_targets(w,['item'],now=STAMP)[0]
        self.assertEqual(target['move_to'],{'x':-3.5,'y':64.25,'z':-0.5,'range':0.5})
        self.assertEqual(target['source'],w['entities'][0]['source'])
        self.assertEqual(rank_targets(w,['item'],now='2026-11-17T04:00:06+00:00'),[])

    def test_item_exploration_action_can_be_sent_through_existing_client(self):
        w=world()
        record_observation(w,'get_entities',{'entities':[{'id':7,'name':'item','type':'item','pos':[3.5,64,0]}]},observed_at=STAMP)
        original=deepcopy(w)
        decision=next_exploration_action(w,['item'],now=STAMP)
        with patch('mcagent.api.urlopen') as send:
            response=send.return_value.__enter__.return_value
            response.status=200
            response.read.return_value=b'{"ok":true,"result":{"pos":[3.5,64,0]}}'
            client=MinecraftClient('https://example.test/api/v1')
            client.act(decision['action'],decision['args'])
        request=send.call_args.args[0]
        self.assertEqual(request.full_url,'https://example.test/api/v1/move_to')
        self.assertEqual(json.loads(request.data),{'x':3.5,'y':64,'z':0,'range':0.5,'stop_on':['death']})
        self.assertEqual(w,original)

    def test_summary_only_grounds_its_nearest_position(self):
        w=world(); w['blocks']=[]
        record_observation(w,'find_blocks',{'blocks':{'oak_log':{'count':999,'nearest':[3,64,0]}}},observed_at=STAMP)
        self.assertEqual([t['pos'] for t in rank_targets(w,['oak_log'],now=STAMP)],[[3,64,0]])

    def test_placement_can_ground_a_facility_but_unknown_cell_cannot(self):
        w=world()
        record_observation(w,'place',{'placed':'crafting_table','pos':[1,64,1]},observed_at=STAMP)
        self.assertEqual(rank_targets(w,['crafting_table'],now=STAMP)[0]['pos'],[1,64,1])
        record_observation(w,'place',{'placed':'crafting_table'},observed_at=STAMP)
        self.assertEqual(len(rank_targets(w,['crafting_table'],now=STAMP)),1)

    def test_baseline_decision_is_compatible_and_expired_targets_trigger_observation(self):
        decision=next_exploration_action(world(),['oak_log'],now=STAMP)
        self.assertEqual(set(decision),{'reason','action','args'})
        self.assertEqual(decision['action'],'dig')
        decision=next_exploration_action(world(),['oak_log'],now='2026-11-17T04:01:00+00:00')
        self.assertEqual(decision['action'],'find_blocks')

    def test_search_never_calls_action_api(self):
        class API:
            def observe(self, path, args=None):
                return {'status':{'ready':True,'alive':True,'pos':[0,64,0],'dimension':'overworld'},
                        'inventory':{'items':[]}, 'find_blocks':{'blocks':[{'name':'oak_log','pos':[2,64,0]}]},
                        'get_entities':{'entities':[]},'events':{'last_seq':8},'advancements':{'advancements':[]}}[path]
            def act(self,*_): raise AssertionError('exploration must not execute actions')
        w,targets=search_targets(API(),['oak_log'],since=7)
        self.assertEqual(targets[0]['pos'],[2,64,0])
        self.assertEqual(w['events']['last_seq'],8)

    def test_invalid_rank_parameters_rejected(self):
        for kwargs in ({'limit':True},{'radius':float('nan')},{'max_age_seconds':-1},
                       {'risk_weight':-1},{'priorities':{'oak_log':float('inf')}}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                rank_targets(world(),now=STAMP,**kwargs)

    def test_not_ready_dead_and_busy_suggest_local_wait(self):
        for key, value in [('ready',False),('alive',False),('busy','dig')]:
            w=world(); w['status'][key]=value
            self.assertEqual(next_exploration_action(w,now=STAMP)['action'],'wait')

    def test_vertical_target_does_not_repeat_same_horizontal_move(self):
        w=world(); w['status']['pos']=[2,70,0]
        action=next_exploration_action(w,['oak_log'],now=STAMP)
        self.assertEqual(action['action'],'dig')
        self.assertEqual(action['args']['pos'],[2,64,0])

    def test_source_response_is_parsed_once_per_observation(self):
        from unittest.mock import patch
        from mcagent.perception import _spatial_records
        w=world()
        with patch('mcagent.exploration._spatial_records',wraps=_spatial_records) as parse:
            self.assertEqual(len(rank_targets(w,['oak_log'],now=STAMP)),2)
        self.assertEqual(parse.call_count,1)

    def test_source_index_is_not_reused_after_new_ranking(self):
        w=world()
        self.assertEqual(len(rank_targets(w,['oak_log'],now=STAMP)),2)
        proof=w['observations'][w['blocks'][0]['source']['observation_id']]
        proof['result']['blocks']=[]
        self.assertEqual(rank_targets(w,['oak_log'],now=STAMP),[])
