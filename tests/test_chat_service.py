import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'backend'))
from app.services.chat_service import ChatConfigurationError, ChatService


class FakeResponse:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error

    def raise_for_status(self):
        if self.error:
            raise self.error

    def json(self):
        return self.payload


class StreamingResponse(FakeResponse):
    def __init__(self, lines):
        super().__init__()
        self.lines = lines

    def iter_lines(self, decode_unicode=False):
        return iter(self.lines)


class ChatServiceTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.db.collection = Mock()
        self.led = Mock()
        self.led.blynk = None
        self.service = ChatService(database=self.db, led_service=self.led,
                                   now=lambda: datetime(2026, 12, 5, 12,
                                                        tzinfo=timezone(timedelta(hours=7))))

    def test_text_response_uses_mux_model_and_returns_content(self):
        client = Mock()
        client.post.return_value = FakeResponse({
            'model': 'mux-quality',
            'choices': [{'message': {'role': 'assistant', 'content': 'All sensors are normal.', 'tool_calls': []}}],
        })
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key', 'MUX_MODEL': 'mux-quality'}, clear=False):
            result = ChatService(client=client, database=self.db, led_service=self.led).chat('status')

        self.assertEqual(result, {'message': 'All sensors are normal.'})
        request = client.post.call_args
        self.assertTrue(request.args[0].endswith('/v1/chat/completions'))
        self.assertEqual(request.kwargs['json']['model'], 'mux-quality')
        self.assertEqual(request.kwargs['headers']['Authorization'], 'Bearer test-key')

    def test_null_nonstream_response_retries_as_stream_accepting_finish_reason_stop(self):
        client = Mock()
        client.post.side_effect = [
            FakeResponse({'choices': [{'message': {'content': None, 'tool_calls': []}}]}),
            StreamingResponse([
                'data: {"choices":[{"delta":{"role":"assistant"},"finish_reason":null}]}',
                'data: {"choices":[{"delta":{"content":"Hello"},"finish_reason":null}]}',
                'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
            ]),
        ]
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            result = ChatService(client=client, database=self.db, led_service=self.led).chat('hello')
        self.assertEqual(result, {'message': 'Hello'})
        self.assertFalse(client.post.call_args_list[0].kwargs['json'].get('stream', False))
        self.assertTrue(client.post.call_args_list[1].kwargs['json']['stream'])
        self.assertTrue(client.post.call_args_list[1].kwargs['stream'])

    def test_incomplete_streams_are_rejected_without_logging_payload(self):
        for lines in ([], ['data: {"choices":[{"delta":{"role":"assistant"}}]}'],
                      ['data: {"choices":[{"delta":{"content":"secret partial"}}]}']):
            with self.subTest(lines=lines):
                client = Mock()
                client.post.side_effect = [
                    FakeResponse({'choices': [{'message': {'content': None}}]}),
                    StreamingResponse(lines),
                ]
                with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
                    with self.assertLogs('app.services.chat_service', level='WARNING') as logs:
                        with self.assertRaisesRegex(RuntimeError, 'Mux chat request failed'):
                            ChatService(client=client, database=self.db, led_service=self.led).chat('hello')
                self.assertNotIn('secret partial', '\n'.join(logs.output))

    def test_stream_tool_calls_are_reassembled_and_executed(self):
        client = Mock()
        client.post.side_effect = [
            FakeResponse({'choices': [{'message': {'content': None, 'tool_calls': []}}]}),
            StreamingResponse([
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call-","type":"function","function":{"name":"get_current_status","arguments":"{"}}]}}]}',
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"1","function":{"arguments":"}"}}]}}]}',
                'data: [DONE]',
            ]),
            FakeResponse({'choices': [{'message': {'content': 'Done', 'tool_calls': []}}]}),
        ]
        self.db.collection.find_one.return_value = {'temperature': 24}
        self.led.get_led_status.return_value = {'LED1': 'ON'}
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            result = ChatService(client=client, database=self.db, led_service=self.led).chat('status')
        self.assertEqual(result, {'message': 'Done'})
        self.assertEqual(client.post.call_args_list[1].kwargs['json']['stream'], True)
        self.assertEqual(client.post.call_args_list[2].kwargs['json']['messages'][-1]['tool_call_id'], 'call-1')

    def test_malformed_stream_is_sanitized(self):
        client = Mock()
        client.post.side_effect = [
            FakeResponse({'choices': [{'message': {'content': None, 'tool_calls': []}}]}),
            StreamingResponse(['data: {not-json']),
        ]
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'Mux chat request failed'):
                ChatService(client=client, database=self.db, led_service=self.led).chat('hello')

    def test_stream_error_is_sanitized(self):
        client = Mock()
        client.post.side_effect = [
            FakeResponse({'choices': [{'message': {'content': None, 'tool_calls': []}}]}),
            StreamingResponse(['data: {"error":{"message":"upstream details"}}']),
        ]
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'Mux chat request failed'):
                ChatService(client=client, database=self.db, led_service=self.led).chat('hello')

        client = Mock()
        client.post.side_effect = [
            FakeResponse({'choices': [{'message': {
                'role': 'assistant', 'content': None,
                'tool_calls': [{'id': 'call-1', 'type': 'function', 'function': {
                    'name': 'get_current_status', 'arguments': '{}'
                }}],
            }}]}),
            FakeResponse({'choices': [{'message': {
                'role': 'assistant', 'content': 'The current status is available.', 'tool_calls': []
            }}]}),
        ]
        self.db.collection.find_one.return_value = {'temperature': 24}
        self.led.get_led_status.return_value = {'LED1': 'ON'}
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            result = ChatService(client=client, database=self.db, led_service=self.led).chat('status')

        self.assertEqual(result['message'], 'The current status is available.')
        second_payload = client.post.call_args_list[1].kwargs['json']['messages']
        tool_message = second_payload[-1]
        self.assertEqual(tool_message['role'], 'tool')
        self.assertEqual(tool_message['tool_call_id'], 'call-1')
        self.assertIn('LED1', tool_message['content'])

    def test_missing_key_fails_before_http_request(self):
        client = Mock()
        with patch.dict(os.environ, {'MUX_API_KEY': ''}, clear=False):
            with self.assertRaisesRegex(ChatConfigurationError, 'MUX_API_KEY is not configured'):
                ChatService(client=client, database=self.db, led_service=self.led).chat('status')
        client.post.assert_not_called()

    def test_null_text_response_is_rejected_after_stream_retry(self):
        client = Mock()
        client.post.side_effect = [
            FakeResponse({'model': 'gpt-6.2-astra', 'choices': [{'message': {'content': None}}]}),
            StreamingResponse(['data: [DONE]']),
        ]
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'non-empty chat response'):
                ChatService(client=client, database=self.db, led_service=self.led).chat('status')
        self.assertEqual(client.post.call_count, 2)

    def test_timeout_logs_type_only_and_returns_sanitized_error(self):
        client = Mock()
        client.post.side_effect = __import__('requests').exceptions.Timeout('secret timeout detail')
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            with self.assertLogs('app.services.chat_service', level='WARNING') as logs:
                with self.assertRaisesRegex(RuntimeError, 'Mux chat request failed') as raised:
                    ChatService(client=client, database=self.db, led_service=self.led).chat('hello')
        self.assertNotIn('secret timeout detail', str(raised.exception))
        self.assertNotIn('secret timeout detail', '\n'.join(logs.output))
        self.assertIn('Timeout', '\n'.join(logs.output))

    def test_http_error_logs_status_only_and_returns_sanitized_error(self):
        import requests
        response = Mock(status_code=503)
        client = Mock()
        client.post.return_value = FakeResponse(error=requests.exceptions.HTTPError('secret response body', response=response))
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            with self.assertLogs('app.services.chat_service', level='WARNING') as logs:
                with self.assertRaisesRegex(RuntimeError, 'Mux chat request failed') as raised:
                    ChatService(client=client, database=self.db, led_service=self.led).chat('hello')
        self.assertNotIn('secret response body', str(raised.exception))
        self.assertIn('HTTPError', '\n'.join(logs.output))
        self.assertIn('503', '\n'.join(logs.output))
        self.assertNotIn('secret response body', '\n'.join(logs.output))

        secret = 'mux-secret-token'
        client = Mock()
        client.post.side_effect = RuntimeError(f'provider failed with Authorization Bearer {secret}')
        with patch.dict(os.environ, {'MUX_API_KEY': secret}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'Mux chat request failed') as raised:
                ChatService(client=client, database=self.db, led_service=self.led).chat('status')
        self.assertNotIn(secret, str(raised.exception))

    def test_invalid_provider_payload_is_generic(self):
        client = Mock()
        client.post.return_value = FakeResponse({'choices': []})
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'Mux chat request failed'):
                ChatService(client=client, database=self.db, led_service=self.led).chat('status')

    def test_tool_loop_is_bounded_and_tool_errors_are_sanitized(self):
        client = Mock()
        client.post.return_value = FakeResponse({'choices': [{'message': {
            'role': 'assistant', 'content': None,
            'tool_calls': [{'id': 'call-1', 'type': 'function', 'function': {
                'name': 'get_current_status', 'arguments': '{}'
            }}],
        }}]})
        self.db.collection.find_one.side_effect = RuntimeError('database secret')
        service = ChatService(client=client, database=self.db, led_service=self.led)
        with patch.dict(os.environ, {'MUX_API_KEY': 'test-key'}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'chat tool loop limit reached'):
                service.chat('status')
        self.assertEqual(client.post.call_count, service.MAX_TOOL_TURNS + 1)
        tool_message = client.post.call_args_list[-1].kwargs['json']['messages'][-1]
        self.assertEqual(tool_message['content'], 'Tool unavailable or invalid input')
        self.assertNotIn('database secret', json.dumps(tool_message))

    def test_stats_custom_range_vietnam_timezone(self):
        self.db.collection.find.return_value.sort.return_value = [{'temperature': 20, 'humidity': 50, 'light': 40}]
        result = self.service.execute_tool('get_sensor_stats', {'period': 'custom', 'start': '2026-12-01', 'end': '2026-12-02'})
        query = self.db.collection.find.call_args.args[0]['timestamp']
        self.assertEqual(query['$gte'].isoformat(), '2026-11-30T17:00:00+00:00')
        self.assertEqual(query['$lte'].isoformat(), '2026-12-02T16:59:59.999999+00:00')
        self.assertEqual(result['stats']['temperature']['avg'], 20)

    def test_relay_tool_is_disabled(self):
        with self.assertRaises(ValueError):
            self.service.execute_tool('control_relay', {'led_id': 'LED2', 'action': 'OFF'})
        self.led.send_led_command.assert_not_called()

    def test_relay_tool_controls_led_with_explicit_command(self):
        self.led.blynk = Mock()
        self.led.send_led_command.return_value = {'accepted': True, 'confirmation': 'cloud_only', 'history_saved': True}
        result = self.service.execute_tool('control_relay', {'led_id': 'LED2', 'action': 'ON'})
        self.assertEqual(result['accepted'], True)
        self.led.send_led_command.assert_called_once_with('LED2', 'ON', source='chat')

    def test_relay_tool_rejects_invalid_command(self):
        self.led.blynk = Mock()
        for args in ({'led_id': 'LED9', 'action': 'ON'},
                     {'led_id': 'LED1', 'action': 'TOGGLE'},
                     {'led_id': 'LED1'},
                     {'led_id': 'LED1', 'action': 'ON', 'pin': 'V8'}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.service.execute_tool('control_relay', args)
        self.led.send_led_command.assert_not_called()

    def test_relay_off_and_rejected_command(self):
        self.led.blynk = Mock()
        self.led.send_led_command.return_value = {'accepted': True, 'confirmation': 'cloud_only', 'history_saved': False}
        result = self.service.execute_tool('control_relay', {'led_id': 'LED4', 'action': 'OFF'})
        self.assertFalse(result['history_saved'])
        self.led.send_led_command.assert_called_once_with('LED4', 'OFF', source='chat')
        self.led.send_led_command.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'not accepted'):
            self.service.execute_tool('control_relay', {'led_id': 'LED4', 'action': 'OFF'})

    def test_chat_executes_only_matching_explicit_led_command(self):
        client = Mock()
        client.post.return_value = FakeResponse({'choices': [{'message': {
            'content': None, 'tool_calls': [{'id': 'x', 'type': 'function', 'function': {
                'name': 'control_relay', 'arguments': '{"led_id":"LED1","action":"ON"}'}}]
        }}]})
        self.led.blynk = Mock()
        self.led.send_led_command.return_value = {'accepted': True, 'confirmation': 'cloud_only', 'history_saved': True}
        service = ChatService(client=client, database=self.db, led_service=self.led)
        with patch.dict(os.environ, {'MUX_API_KEY': 'test'}, clear=False):
            self.assertIn('chưa xác nhận', service.chat('bật led 1')['message'])
            self.assertIn('chưa xác nhận', service.chat('tắt led 1')['message'])
            self.assertIn('rõ ràng', service.chat('cho tôi biết trạng thái')['message'])
        self.assertEqual(self.led.send_led_command.call_count, 2)
        self.led.send_led_command.assert_any_call('LED1', 'ON', source='chat')
        self.led.send_led_command.assert_any_call('LED1', 'OFF', source='chat')

    def test_custom_names_and_ambiguous_names(self):
        self.led.blynk = Mock()
        self.led.send_led_command.return_value = {'accepted': True, 'history_saved': True}
        names = {'LED1': 'Đèn phòng khách', 'LED2': 'Đèn bàn'}
        with patch.dict(os.environ, {'MUX_API_KEY': 'test'}, clear=False):
            self.assertIn('chưa xác nhận', self.service.chat('BẬT đèn phòng khách!', led_names=names)['message'])
            self.assertIn('chưa xác nhận', self.service.chat('tắt Đèn bàn', led_names=names)['message'])
            self.assertIn('bị trùng', self.service.chat('bật Đèn bàn', led_names={'LED1': 'Đèn bàn', 'LED2': 'đèn bàn'})['message'])
        self.assertEqual(self.led.send_led_command.call_count, 2)
        self.led.send_led_command.assert_any_call('LED1', 'ON', source='chat')
        self.led.send_led_command.assert_any_call('LED2', 'OFF', source='chat')

    def test_status_uses_current_database_and_led_state(self):
        self.db.collection.find_one.return_value = {'temperature': 24}
        self.led.get_led_status.return_value = {'LED1': 'ON'}
        result = self.service.execute_tool('get_current_status', {})
        self.assertEqual(result['sensors']['temperature'], 24)
        self.assertEqual(result['led_states']['LED1'], 'ON')

    def test_blynk_live_status_does_not_depend_on_mongo(self):
        self.db.collection = None
        self.led.blynk = Mock()
        self.led.blynk.get_sensor_data.return_value = {'temperature': 24, 'humidity': 50, 'light': 40}
        result = self.service.execute_tool('get_current_status', {})
        self.assertEqual(result['sensors']['temperature'], 24)
        self.led.blynk.get_sensor_data.assert_called_once_with()

    def test_mongo_outage_is_not_reported_as_empty_success(self):
        self.db.collection = None
        with self.assertRaisesRegex(RuntimeError, 'MongoDB unavailable'):
            self.service.execute_tool('get_current_status', {})


if __name__ == '__main__':
    unittest.main()
