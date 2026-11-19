"""Member A's observation seam in the production Runner, using FakeAPI only."""
import json
import tempfile
import unittest
from pathlib import Path

from mcagent.api import MinecraftError, TransportError
from mcagent.runner import FakeAPI, Runner, ScriptedPlanner


class CandidatePlanner(ScriptedPlanner):
    def decide(self, observation):
        inventory = observation['world']['inventory']['counts']
        if not inventory.get('oak_log') and not inventory.get('oak_planks'):
            for target in observation['world']['candidates']:
                if target['name'] == 'oak_log' and 'dig' in target:
                    return {'reason':'Use A\'s observed log candidate',
                            'action':'dig', 'args':target['dig']}
        return super().decide(observation)


class MemberAIntegrationTest(unittest.TestCase):
    def test_a_observation_and_candidate_feed_existing_runner_to_workbench(self):
        api = FakeAPI()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory)/'trace.jsonl'
            agent = Runner(api, CandidatePlanner(), max_steps=10, log_file=log)
            outcome = agent.run()
            rows = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(outcome, 'complete')
        self.assertEqual(api.items['crafting_table'], 1)
        self.assertEqual(api.actions, ['dig', 'craft', 'craft'])
        world = rows[0]['observation']['world']
        self.assertEqual(world['schema_version'], 'member-a.world.v1')
        self.assertEqual(world['candidates'][0]['dig']['pos'], api.wood_pos)
        self.assertNotIn('observations', world)
        self.assertTrue(agent.world['observations'])

    def test_candidate_source_resolves_to_local_raw_evidence(self):
        agent = Runner(FakeAPI(), ScriptedPlanner())
        snapshot = agent.observe(1)
        # resource_hint is the parallel probe's result: where the goal's missing
        # materials were found.  It is optional and does not replace any A field.
        self.assertEqual(set(snapshot),
                         {'goal', 'step', 'world', 'recent', 'known_positions', 'resource_hint'})
        self.assertEqual(snapshot['world']['errors'], {})
        target = snapshot['world']['candidates'][0]
        proof = agent.world['observations'][target['source']['observation_id']]
        self.assertEqual(proof['endpoint'], 'find_blocks')
        self.assertEqual(proof['observed_at'], target['source']['observed_at'])
        self.assertIn({'name':'oak_log','pos':target['pos'],'dist':2.0}, proof['result']['blocks'])
        self.assertIn(target['pos'], snapshot['known_positions'])

    def test_optional_errors_are_visible_and_existing_advancement_cadence_is_preserved(self):
        class PartialAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.calls = []
                self.advancement_reads = 0

            def observe(self, path, args=None):
                self.calls.append((path,args))
                if path in {'find_blocks','get_entities'}:
                    raise MinecraftError('not_loaded', path)
                if path == 'events':
                    return {'events':[{'seq':7,'type':'spawn'}], 'last_seq':7}
                if path == 'advancements':
                    self.advancement_reads += 1
                    if self.advancement_reads > 1:
                        raise TransportError('offline')
                    return {'advancements':[{'id':'minecraft:story/root'}]}
                return super().observe(path,args)

        api = PartialAPI()
        agent = Runner(api, ScriptedPlanner())
        first = agent.observe(1)['world']
        self.assertEqual(first['candidates'], [])
        self.assertEqual(first['errors']['find_blocks']['code'], 'not_loaded')
        self.assertEqual(first['errors']['get_entities']['code'], 'not_loaded')
        second = agent.observe(2)['world']
        self.assertEqual(second['events']['last_seq'], 7)
        self.assertEqual(second['advancements'], ['minecraft:story/root'])
        agent.observe(4)
        failed_refresh = agent.observe(6)['world']
        self.assertEqual(failed_refresh['advancements'], ['minecraft:story/root'])
        self.assertEqual(failed_refresh['errors']['advancements']['code'], 'transport_error')
        self.assertEqual([args['since'] for path,args in api.calls if path=='events'], [0,7])
        self.assertEqual(api.actions, [])

    def test_required_read_failure_and_unknown_liveness_do_not_become_empty_success(self):
        class IncompleteAPI(FakeAPI):
            def observe(self, path, args=None):
                if path == 'inventory':
                    raise TransportError('offline')
                return super().observe(path,args)

        with self.assertRaises(TransportError):
            Runner(IncompleteAPI(), ScriptedPlanner()).observe(1)

        for field, code in [('ready','not_ready'), ('alive','dead')]:
            class UnknownStateAPI(FakeAPI):
                def observe(self, path, args=None):
                    result = super().observe(path,args)
                    if path == 'status':
                        result.pop(field)
                    return result

            with self.subTest(field=field), self.assertRaises(MinecraftError) as error:
                Runner(UnknownStateAPI(), ScriptedPlanner()).observe(1)
            self.assertEqual(error.exception.code, code)
