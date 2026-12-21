import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from wolfie.clients import MODEL


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.response = {'id': 'resp_test', 'status': 'completed', 'output': [
            {'type': 'reasoning', 'summary': []},
            {'type': 'message', 'role': 'assistant', 'content': [
                {'type': 'output_text', 'text': 'Use chain ID 43113.', 'annotations': []}]}],
            'usage': {'input_tokens': 1000, 'output_tokens': 500,
                      'output_tokens_details': {'reasoning_tokens': 200}, 'cost': 0.000129}}
        self.status = 200
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                owner.calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(owner.status)
                self.end_headers()
                self.wfile.write(json.dumps(owner.response).encode())
            def log_message(self, *_):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def test_responses_wire_contract_and_reasoning_usage(self):
        from wolfie.clients import ModelClient
        model = ModelClient('test-only-key', base=self.url)
        payload = model.payload(MODEL, 'Guide builders.', [{'role': 'user', 'content': 'Fuji?'}], 2000)
        reservation = model.reserve_cost(payload)
        result = model.complete(payload)
        self.assertEqual(result['text'], 'Use chain ID 43113.')
        self.assertEqual(result['cost_micro'], 129)
        self.assertGreater(reservation, result['cost_micro'])
        self.assertFalse(self.calls[0]['store'])
        self.assertEqual(self.calls[0]['max_output_tokens'], 2000)
        self.assertNotIn('tools', self.calls[0])
        self.assertNotIn('reasoning', self.calls[0])

    def test_selected_model_is_the_free_flash_with_its_own_pricing(self):
        from wolfie.clients import MODEL, PRICES
        self.assertEqual(MODEL, 'deepseek-v4-flash')
        self.assertEqual(PRICES[MODEL], (0.042, 0.085))

    def test_unavailable_reasoning_effort_is_never_sent(self):
        # V4 Flash accepts only high/xhigh effort, so the request omits the field
        # and the provider applies its default instead of rejecting the call.
        from wolfie.clients import ModelClient
        model = ModelClient('test-only-key', base=self.url)
        payload = model.payload('deepseek-v4-flash', 'Guide builders.', [], 1000)
        self.assertNotIn('reasoning', payload)

    def test_http_failure_is_redacted_and_not_retried(self):
        from wolfie.clients import ModelClient, ServiceError
        self.status = 401
        self.response = {'error': 'test-only-key'}
        model = ModelClient('test-only-key', base=self.url)
        with self.assertRaises(ServiceError) as raised:
            model.complete(model.payload(MODEL, '', [], 1000))
        self.assertNotIn('test-only-key', str(raised.exception))
        self.assertEqual(len(self.calls), 1)

    def test_missing_usage_cannot_be_charged_as_zero(self):
        from wolfie.clients import ModelClient, ServiceError
        del self.response['usage']
        model = ModelClient('test-only-key', base=self.url)
        with self.assertRaises(ServiceError):
            model.complete(model.payload(MODEL, '', [], 1000))

    def test_provider_quota_is_classified_without_exposing_body_or_retry(self):
        from wolfie.clients import ModelClient, ServiceError
        self.status = 429
        self.response = {'error': {'code': 'insufficient_quota', 'message': 'test-only-key'}}
        model = ModelClient('test-only-key', base=self.url)
        with self.assertRaises(ServiceError) as raised:
            model.complete(model.payload(MODEL, '', [], 1000))
        self.assertEqual(raised.exception.code, 'insufficient_quota')
        self.assertNotIn('test-only-key', str(raised.exception))
        self.assertEqual(len(self.calls), 1)

    def test_rate_limit_is_not_misclassified_as_credit_failure(self):
        from wolfie.clients import ModelClient, ServiceError
        self.status = 429
        self.response = {'error': {'code': 'rate_limit_exceeded'}}
        model = ModelClient('test-only-key', base=self.url)
        with self.assertRaises(ServiceError) as raised:
            model.complete(model.payload(MODEL, '', [], 1000))
        self.assertIsNone(raised.exception.code)

    def test_free_promotion_records_actual_zero_cost(self):
        from wolfie.clients import ModelClient
        self.response['usage']['cost'] = 0
        model = ModelClient('test-only-key', base=self.url)
        result = model.complete(model.payload(MODEL, '', [], 1000))
        self.assertEqual(result['cost_micro'], 0)

    def test_missing_cost_is_not_assumed_free(self):
        from wolfie.clients import ModelClient, ServiceError
        del self.response['usage']['cost']
        model = ModelClient('test-only-key', base=self.url)
        with self.assertRaises(ServiceError):
            model.complete(model.payload(MODEL, '', [], 1000))

    def test_byok_cost_includes_upstream_charge(self):
        from wolfie.clients import ModelClient
        self.response['usage'].update({'cost': 0, 'is_byok': True,
            'cost_details': {'upstream_inference_cost': 0.002}})
        model = ModelClient('test-only-key', base=self.url)
        result = model.complete(model.payload(MODEL, '', [], 1000))
        self.assertEqual(result['cost_micro'], 2000)

    def test_invalid_or_negative_cost_is_rejected(self):
        from wolfie.clients import ModelClient, ServiceError
        model = ModelClient('test-only-key', base=self.url)
        for value in [-0.1, 'NaN', 'Infinity', True, 'not-a-cost']:
            self.response['usage']['cost'] = value
            with self.assertRaises(ServiceError):
                model.complete(model.payload(MODEL, '', [], 1000))

    def test_unpriced_model_and_oversize_input_rejected_before_request(self):
        from wolfie.clients import ModelClient
        model = ModelClient('test-only-key', base=self.url)
        with self.assertRaises(ValueError):
            model.payload('unknown-model', '', [], 1000)
        with self.assertRaises(ValueError):
            model.payload(MODEL, 'x' * 100000, [], 1000)
        self.assertEqual(self.calls, [])

    def test_telegram_preserves_topic_and_disables_previews(self):
        from wolfie.clients import Telegram
        self.response = {'ok': True, 'result': {'message_id': 45}}
        tg = Telegram('test-only-token', base=self.url)
        tg.send(-100, 'Hi builders', topic=23, reply_to=4)
        self.assertEqual(self.calls[0]['message_thread_id'], 23)
        self.assertEqual(self.calls[0]['reply_parameters']['message_id'], 4)
        self.assertTrue(self.calls[0]['link_preview_options']['is_disabled'])

    def test_chat_completions_format_estimates_cost_when_cost_omitted(self):
        from wolfie.clients import ModelClient
        self.response = {
            'id': 'chat_test',
            'choices': [{'message': {'role': 'assistant', 'content': 'Deploy on Fuji (43113).'},
                         'finish_reason': 'stop'}],
            'usage': {'prompt_tokens': 1000, 'completion_tokens': 500},
        }
        model = ModelClient('test-only-key', base=self.url, model='xava-dev-model',
                            api_format='chat_completions',
                            input_price_per_m=0.10, output_price_per_m=0.20,
                            provider_name='Xava Inference')
        payload = model.payload('xava-dev-model', 'Guide builders.',
                                [{'role': 'user', 'content': 'Fuji?'}], 1000)
        self.assertEqual(payload['messages'][0], {'role': 'system', 'content': 'Guide builders.'})
        self.assertNotIn('store', payload)
        result = model.complete(payload)
        self.assertEqual(result['text'], 'Deploy on Fuji (43113).')
        self.assertEqual(result['cost_micro'], 200)
        self.assertTrue(result['cost_estimated'])
        self.assertEqual(result['input_tokens'], 1000)
        self.assertEqual(result['output_tokens'], 500)
        self.assertEqual(model.public_config()['provider'], 'Xava Inference')

    def test_from_env_supports_custom_openai_compatible_provider(self):
        from wolfie.clients import ModelClient
        env = {
            'WOLFIE_LLM_API_KEY': 'secret-xava-key',
            'WOLFIE_LLM_BASE_URL': 'https://inference.example/v1/',
            'WOLFIE_LLM_MODEL': 'xava-model',
            'WOLFIE_LLM_API_FORMAT': 'chat_completions',
            'WOLFIE_LLM_INPUT_PRICE_USD': '0.5',
            'WOLFIE_LLM_OUTPUT_PRICE_USD': '1.0',
            'WOLFIE_LLM_PROVIDER_NAME': 'Xava Inference',
        }
        model = ModelClient.from_env(env)
        cfg = model.public_config()
        self.assertEqual(cfg['base_host'], 'inference.example')
        self.assertEqual(cfg['model'], 'xava-model')
        self.assertEqual(cfg['api_format'], 'chat_completions')
        self.assertFalse(cfg['require_reported_cost'])
        self.assertNotIn('secret-xava-key', json.dumps(cfg))

    def test_invalid_base_url_or_partial_pricing_rejected(self):
        from wolfie.clients import ModelClient
        with self.assertRaises(ValueError):
            ModelClient('key', base='https://user:pass@inference.example/v1')
        with self.assertRaises(ValueError):
            ModelClient('key', model='custom', input_price_per_m=0.5)


if __name__ == '__main__':
    unittest.main()
