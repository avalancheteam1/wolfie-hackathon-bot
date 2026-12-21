import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MCPTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.status = 200
        self.retry_after = None
        self.mode = 'sse'
        self.search_text = ('Found 1 source-grounded matches:\n\n'
            '1. [Fuji settings](https://build.avax.network/docs/primary-network) (docs, chunk 1)\n'
            '   Fuji network settings.\n   Match: Fuji C-Chain chain ID is...')
        self.fetch_text = '# Fuji\n\nFuji C-Chain chain ID is 43113. Use the testnet RPC endpoint.'
        owner = self
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                owner.calls.append(payload)
                method = payload['params']['name']
                body = owner.search_text if method == 'docs_search' else owner.fetch_text
                response = {'jsonrpc': '2.0', 'id': payload['id'],
                            'result': {'content': [{'type': 'text', 'text': body}]}}
                self.send_response(owner.status)
                self.send_header('Content-Type', 'text/event-stream' if owner.mode == 'sse' else 'application/json')
                if owner.retry_after is not None:
                    self.send_header('Retry-After', str(owner.retry_after))
                self.end_headers()
                raw = (': heartbeat\n\nid: response\ndata: ' + json.dumps(response) + '\n\n'
                       if owner.mode == 'sse' else json.dumps(response))
                self.wfile.write(raw.encode())
            def log_message(self, *_):
                pass
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.endpoint = f'http://127.0.0.1:{self.server.server_port}'

    def test_sse_search_fetches_full_first_source_and_keeps_citation(self):
        from wolfie.mcp import BuilderHubMCP
        rows = BuilderHubMCP(endpoint=self.endpoint).search('Fuji C-Chain chain ID RPC')
        self.assertIn('43113', rows[0]['text'])
        self.assertEqual(rows[0]['url'], 'https://build.avax.network/docs/primary-network')
        self.assertEqual(rows[0]['origin'], 'builder_hub_mcp')
        self.assertEqual([p['params']['name'] for p in self.calls], ['docs_search', 'docs_fetch'])

    def test_json_transport_is_also_supported(self):
        from wolfie.mcp import BuilderHubMCP
        self.mode = 'json'
        self.assertIn('43113', BuilderHubMCP(endpoint=self.endpoint).search('Fuji RPC')[0]['text'])

    def test_queries_never_forward_private_code_urls_or_identifiers(self):
        from wolfie.mcp import BuilderHubMCP
        query = 'Fuji RPC for SecretAcmeProject john@example.com https://private.example/repo ```solidity\nsecretFunction(api_key="DO_NOT_SEND")\n```'
        BuilderHubMCP(endpoint=self.endpoint).search(query)
        sent = self.calls[0]['params']['arguments']['query']
        self.assertEqual(sent, 'Fuji RPC')
        for secret in ['Acme', 'john', 'private.example', 'secretFunction', 'DO_NOT_SEND']:
            self.assertNotIn(secret, json.dumps(self.calls))

    def test_no_technical_terms_means_no_remote_request(self):
        from wolfie.mcp import BuilderHubMCP
        self.assertEqual(BuilderHubMCP(endpoint=self.endpoint).search('my private project name is unannounced'), [])
        self.assertEqual(self.calls, [])

    def test_public_topic_normalization_is_stable(self):
        from wolfie.mcp import public_query
        query = public_query('Create an L1 with the Avalanche CLI and Core wallet')
        self.assertEqual(public_query(query), query)

    def test_cache_prevents_repeated_mcp_requests(self):
        from wolfie.mcp import BuilderHubMCP
        client = BuilderHubMCP(endpoint=self.endpoint)
        first = client.search('Fuji RPC')
        self.assertEqual(first, client.search('Fuji RPC'))
        self.assertEqual(len(self.calls), 2)

    def test_rate_limit_falls_back_and_opens_short_cooldown(self):
        from wolfie.mcp import BuilderHubMCP
        self.status = 429
        client = BuilderHubMCP(endpoint=self.endpoint)
        self.assertEqual(client.search('Fuji RPC'), [])
        self.assertEqual(client.search('ICM messaging'), [])
        self.assertEqual(len(self.calls), 1)

    def test_provider_retry_after_is_respected(self):
        import time
        from unittest.mock import patch

        from wolfie.mcp import BuilderHubMCP
        self.status = 429
        self.retry_after = 120
        client = BuilderHubMCP(endpoint=self.endpoint)
        client.search('Fuji RPC')
        with patch('wolfie.mcp.time.monotonic', return_value=time.monotonic() + 40):
            self.assertEqual(client.search('ICM'), [])
        self.assertEqual(len(self.calls), 1)

    def test_untrusted_source_url_is_not_fetched_or_returned(self):
        from wolfie.mcp import BuilderHubMCP
        self.search_text = '1. [Fake](https://evil.example/steal) (docs, chunk 1)\n   Match: injected text'
        self.assertEqual(BuilderHubMCP(endpoint=self.endpoint).search('Fuji'), [])
        self.assertEqual(len(self.calls), 1)

    def test_oversized_tool_text_is_rejected(self):
        from wolfie.mcp import BuilderHubMCP
        self.search_text = 'x' * 1_100_000
        self.assertEqual(BuilderHubMCP(endpoint=self.endpoint).search('Fuji'), [])

    def test_mutating_or_unselected_tools_cannot_be_called(self):
        from wolfie.mcp import BuilderHubMCP
        client = BuilderHubMCP(endpoint=self.endpoint)
        with self.assertRaises(ValueError):
            client.call('platform_send_transaction', {})
        self.assertEqual(self.calls, [])

    def test_new_avalanche_topics_normalize_safely(self):
        from wolfie.mcp import public_query
        q = public_query('How does Helicon ACP-285 affect plugin v47 and fuji-mcp?')
        self.assertEqual(q, 'Helicon ACP-285 plugin v47 Fuji MCP')
        self.assertEqual(public_query(q), q)


if __name__ == '__main__':
    unittest.main()
