import unittest

from mcagent.member_a_task_test import _validate_task_decision, evaluate_task
from mcagent.api import TransportError
from mcagent.perception import normalize_world
from mcagent.runner import FakeAPI, ScriptedPlanner


class TaskAPI(FakeAPI):
    token='fixture-secret-token'
    def observe(self,path,args=None):
        if path=='get_entities': return {'entities':[]}
        result=super().observe(path,args)
        if path=='status': result['dimension']='overworld'
        return result


class TaskTest(unittest.TestCase):
    def test_real_inventory_delta_is_required_when_goal_already_owned(self):
        api=TaskAPI(); api.items['crafting_table']=1
        report=evaluate_task(api,ScriptedPlanner(),max_steps=8)
        self.assertEqual(report['outcome'],'complete')
        self.assertEqual(report['goal_count'],2)
        self.assertEqual(report['final_inventory']['crafting_table'],2)
        self.assertEqual(api.actions,['dig','craft','craft'])

    def test_repeated_model_error_stops_and_preserves_redacted_diagnosis(self):
        class Planner:
            api_key='fixture-secret-key'
            def decide(self,observation):
                raise RuntimeError('provider rejected fixture-secret-key fixture-secret-token')
        report=evaluate_task(TaskAPI(),Planner(),max_steps=12)
        self.assertEqual(report['outcome'],'repeated_error')
        self.assertEqual(report['model_calls'],3)
        self.assertIn('provider rejected',report['steps'][0]['error_message'])
        self.assertNotIn('fixture-secret',str(report))
        self.assertIn('planner',report['steps'][0]['timings_ms'])

    def test_exhausted_time_budget_does_not_call_model_or_act(self):
        class Planner:
            def decide(self,_): raise AssertionError('budget exhausted')
        api=TaskAPI()
        report=evaluate_task(api,Planner(),max_seconds=0)
        self.assertEqual(report['outcome'],'time_budget')
        self.assertEqual(api.actions,[])
        self.assertEqual(report['model_calls'],0)

    def test_lost_craft_response_resolves_by_inventory_without_replay(self):
        class LostResponseAPI(TaskAPI):
            def act(self,path,args):
                result=super().act(path,args)
                if path=='craft' and args.get('item')=='crafting_table':
                    raise TransportError('response lost after server crafted item')
                return result
        api=LostResponseAPI()
        report=evaluate_task(api,ScriptedPlanner(),max_steps=3)
        self.assertEqual(report['outcome'],'complete')
        self.assertTrue(report['resolved_by_final_inventory'])
        self.assertTrue(report['steps'][-1]['action_outcome_unknown'])
        self.assertEqual(api.actions,['dig','craft','craft'])

    def test_many_entities_do_not_hide_grounded_block_during_validation(self):
        world=normalize_world({'status':{'ready':True,'alive':True,'pos':[0,64,0],'dimension':'overworld'},
                               'inventory':{'items':[]},
                               'find_blocks':{'blocks':[{'name':'oak_log','pos':[10,64,0]}]},
                               'get_entities':{'entities':[{'id':i,'type':'animal','name':'cow','pos':[1,64,0]}
                                                           for i in range(30)]}})
        _validate_task_decision(world,{'action':'dig','args':{'pos':[10,64,0]}})

    def test_test_task_rejects_large_craft_count(self):
        with self.assertRaises(ValueError):
            _validate_task_decision({}, {'action':'craft','args':{'item':'crafting_table','count':64}})
