import json
import unittest
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from mcagent.api import MinecraftClient, MinecraftError, TransportError


class Response:
    status = 200

    def __init__(self, payload): self.payload = payload
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def read(self): return json.dumps(self.payload).encode()


def http_error(status, payload=None, headers=None):
    return HTTPError('https://example.test/api/v1/status', status, 'test error', headers or {},
                     BytesIO(json.dumps(payload or {'ok': False, 'error': {'code': f'http_{status}'}}).encode()))


class ApiTest(unittest.TestCase):
    def setUp(self): self.client = MinecraftClient('https://example.test/api/v1')

    def test_login_missing_credentials_does_not_send(self):
        for username, password in [('', 'x'), ('x', ''), (None, 'x'), ('  ', 'x')]:
            with self.subTest(username=username), patch('mcagent.api.urlopen') as send:
                with self.assertRaises(ValueError): self.client.login(username, password)
                send.assert_not_called()

    def test_login_token_and_observation_bearer(self):
        with patch('mcagent.api.urlopen', side_effect=[Response({'ok': True, 'token': 'private-token'}),
                                                      Response({'ok': True, 'result': {'health': 20}})]) as send:
            self.client.login('user', 'private-password')
            self.assertEqual(self.client.observe('status'), {'health': 20})
        self.assertEqual(send.call_args.args[0].get_header('Authorization'), 'Bearer private-token')
        self.assertNotIn('private-token', repr(self.client))

    def test_login_business_and_http_failure(self):
        for response in [Response({'ok': False, 'error': {'code': 'invalid_credentials'}}),
                         http_error(401, {'ok': False, 'error': {'code': 'invalid_credentials'}})]:
            with self.subTest(response=type(response).__name__), patch('mcagent.api.urlopen') as send:
                if isinstance(response, Exception): send.side_effect = response
                else: send.return_value = response
                with self.assertRaises(MinecraftError) as error: self.client.login('u', 'p')
                self.assertEqual(error.exception.code, 'invalid_credentials')
                self.assertEqual(send.call_count, 1)

    def test_http_200_business_details_preserved(self):
        payload = {'ok': False, 'error': {'code': 'missing_ingredients', 'required': {'stick': 2}}}
        with patch('mcagent.api.urlopen', return_value=Response(payload)):
            with self.assertRaises(MinecraftError) as error: self.client.act('craft', {'item': 'wooden_pickaxe'})
        self.assertEqual(error.exception.details['required'], {'stick': 2})
        self.assertEqual(error.exception.details['http_status'], 200)

    def test_http_401_is_not_retried(self):
        with patch('mcagent.api.urlopen', side_effect=http_error(401)) as send:
            with self.assertRaises(MinecraftError) as error: self.client.observe('status')
        self.assertEqual(error.exception.code, 'http_401')
        self.assertEqual(send.call_count, 1)

    def test_http_429_and_5xx_observation_retries_are_bounded(self):
        for status in (429, 500, 502, 503, 504):
            with self.subTest(status=status), patch('mcagent.api.urlopen', side_effect=[http_error(status) for _ in range(3)]) as send, patch('mcagent.api.time.sleep') as sleep:
                with self.assertRaises(MinecraftError) as error: self.client.observe('status')
                self.assertEqual(error.exception.details['http_status'], status)
                self.assertEqual(send.call_count, 3)
                self.assertEqual(sleep.call_count, 2)

    def test_retry_after_is_capped(self):
        with patch('mcagent.api.urlopen', side_effect=[http_error(429, headers={'Retry-After': '99'}),
                                                      Response({'ok': True, 'result': {}})]), patch('mcagent.api.time.sleep') as sleep:
            self.client.observe('status')
        sleep.assert_called_once_with(4)

    def test_query_posts_retry_transport_but_actions_never_replay(self):
        with patch('mcagent.api.urlopen', side_effect=URLError('offline')) as send, patch('mcagent.api.time.sleep'):
            with self.assertRaises(TransportError): self.client.observe('find_blocks', {'types': ['oak_log']})
            self.assertEqual(send.call_count, 3)
        for action, args in [('dig', {'pos': [0,64,0]}), ('craft', {'item': 'stick'}),
                             ('place', {'item': 'crafting_table'}), ('window/act', {'ops': []}),
                             ('move_to', {'x': 1, 'z': 2})]:
            with self.subTest(action=action), patch('mcagent.api.urlopen', side_effect=TimeoutError('timeout')) as send:
                with self.assertRaises(TransportError): self.client.act(action, args)
                self.assertEqual(send.call_count, 1)

    def test_action_http_503_not_replayed(self):
        with patch('mcagent.api.urlopen', side_effect=http_error(503)) as send:
            with self.assertRaises(MinecraftError): self.client.act('craft', {'item': 'stick'})
        self.assertEqual(send.call_count, 1)

    def test_window_view_keeps_query_interface_but_does_not_replay(self):
        with patch('mcagent.api.urlopen', side_effect=TimeoutError('timeout')) as send:
            with self.assertRaises(TransportError):
                self.client.observe('window/view', {'target': {'pos': [1,64,1]}})
        self.assertEqual(send.call_count, 1)

    def test_game_actions_use_documented_death_only_interruption_by_default(self):
        with patch('mcagent.api.urlopen', return_value=Response({'ok': True, 'result': {}})) as send:
            self.client.act('dig', {'pos': [0, 64, 0]})
            self.client.observe('window/view', {'target': {'pos': [1, 64, 1]}})
            self.client.act('move_to', {'pos': [1, 64, 1], 'stop_on': ['hurt', 'death']})
            self.client.act('control', {'forward': True, 'jump': True, 'yaw': 0, 'ms': 1100})
        bodies = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertEqual([body['stop_on'] for body in bodies], [['death'], ['death'], ['hurt', 'death'], ['death']])

    def test_secrets_redacted_from_repr_errors_details_and_metrics(self):
        self.client.token = 'private-token'
        payload = {'ok': False, 'error': {'code': 'invalid_credentials',
                   'message': 'echo private-password private-token',
                   'context': {'password': 'private-password', 'Authorization': 'Bearer private-token'}}}
        output = StringIO()
        with redirect_stdout(output), patch('mcagent.api.urlopen', return_value=Response(payload)):
            with self.assertRaises(MinecraftError) as error: self.client.login('user', 'private-password')
        exposed = repr(self.client) + str(error.exception) + repr(error.exception.details) + repr(self.client.last_request) + output.getvalue()
        self.assertNotIn('private-password', exposed)
        self.assertNotIn('private-token', exposed)

    def test_transport_error_does_not_expose_echoed_token(self):
        self.client.token = 'private-token'
        with patch('mcagent.api.urlopen', side_effect=URLError('private-token')), patch('mcagent.api.time.sleep'):
            with self.assertRaises(TransportError) as error: self.client.observe('status')
        self.assertNotIn('private-token', str(error.exception))

    def test_bad_envelopes_are_transport_errors(self):
        for payload in ([], {'ok': True}, {'ok': True, 'result': []}):
            with self.subTest(payload=payload), patch('mcagent.api.urlopen', return_value=Response(payload)):
                with self.assertRaises(TransportError): self.client.observe('status')
        with patch('mcagent.api.urlopen', return_value=Response({'ok': True})):
            with self.assertRaises(TransportError): self.client.login('u', 'p')

    def test_invalid_observations_and_actions_send_nothing(self):
        cases = [('find_blocks', {'radius': 65}), ('find_blocks', {'radius': True}),
                 ('find_blocks', {'types': 'oak_log'}), ('find_blocks', {'limit': 0}),
                 ('events', {'since': -1}), ('events', {'since': True}), ('events', {'limit': 501}),
                 ('get_block', {'pos': [1.2,64,0]}), ('get_entities', {'radius': float('nan')}),
                 ('inventory', {'ignored': 1}), ('status', [])]
        with patch('mcagent.api.urlopen') as send:
            for path, args in cases:
                with self.subTest(path=path, args=args), self.assertRaises(ValueError):
                    self.client.observe(path, args)
            for path, args in [('dig', {'pos': [-0.5,64,0]}), ('attack', {'entity_id': True}),
                               ('window/act', {'target': {'pos': [1,float('inf'),0]}, 'ops': []}),
                               ('craft', []), ('craft', {'item': 'stick', 'count': True})]:
                with self.subTest(path=path), self.assertRaises(ValueError): self.client.act(path, args)
        send.assert_not_called()

    def test_event_query_and_timing_metadata(self):
        with patch('mcagent.api.urlopen', return_value=Response({'ok': True, 'ms': 7, 'result': {'last_seq': 8}})) as send:
            self.client.observe('events', {'since': 7, 'limit': 50})
        self.assertIn('since=7', send.call_args.args[0].full_url)
        self.assertEqual(self.client.last_request['endpoint'], 'events')
        self.assertEqual(self.client.last_request['server_ms'], 7)
        self.assertEqual(self.client.last_request['attempts'], 1)
        self.assertGreaterEqual(self.client.last_request['elapsed_ms'], 0)

    def test_ready_does_not_invent_alive_and_close_always_clears_token(self):
        with patch.object(self.client, 'observe', return_value={'ready': True}), patch('mcagent.api.time.monotonic', side_effect=[0,0,2]), patch('mcagent.api.time.sleep'):
            with self.assertRaises(TimeoutError): self.client.ready(timeout_seconds=1)
        self.client.token = 'private-token'
        with patch.object(self.client, '_raw', side_effect=TransportError('offline')):
            with self.assertRaises(TransportError): self.client.close()
        self.assertIsNone(self.client.token)
