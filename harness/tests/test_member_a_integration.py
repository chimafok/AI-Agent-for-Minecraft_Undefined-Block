"""Mock integration at the A/C boundary without modifying the owned Runner."""
import tempfile
import unittest
from pathlib import Path

from mcagent.exploration import next_exploration_action
from mcagent.perception import observe_world
from mcagent.runner import FakeAPI, Runner, ScriptedPlanner


class ObservedFakeAPI(FakeAPI):
    def observe(self, path, args=None):
        if path == 'get_entities':
            return {'entities': []}
        result = super().observe(path, args)
        if path == 'status':
            result['dimension'] = 'overworld'
        return result


class PerceptionAdapterRunner(Runner):
    """Example for C to review, not a replacement for C's production module."""
    def observe(self, step):
        world = observe_world(self.api, since=self.events_seq, block_types=['oak_log'])
        self.events_seq = world['events']['last_seq']
        self._remember({'blocks': world['blocks']})
        return {'goal': self.goal, 'step': step, 'world': world,
                'recent': self.recent[-6:], 'known_positions': [list(p) for p in self.known_positions],
                'time_budget': {}}


class CandidatePlanner(ScriptedPlanner):
    def decide(self, observation):
        inventory = observation['world']['inventory']['counts']
        if not inventory.get('oak_log') and not inventory.get('oak_planks'):
            return next_exploration_action(observation['world'], ['oak_log'])
        return super().decide(observation)


class MemberAIntegrationTest(unittest.TestCase):
    def test_a_observation_and_candidate_feed_existing_runner_to_workbench(self):
        api = ObservedFakeAPI()
        with tempfile.TemporaryDirectory() as directory:
            outcome = PerceptionAdapterRunner(api, CandidatePlanner(), max_steps=10,
                                              log_file=Path(directory)/'trace.jsonl').run()
        self.assertEqual(outcome, 'complete')
        self.assertEqual(api.items['crafting_table'], 1)
        self.assertEqual(api.actions, ['dig', 'craft', 'craft'])
