import tempfile
import unittest
from pathlib import Path


class KnowledgeTests(unittest.TestCase):
    def test_live_docs_precede_snapshot_and_keep_cascade_results(self):
        from wolfie.knowledge import Knowledge
        class Live:
            def search(self, query, limit=3):
                return [{'title': 'Current Fuji docs', 'url': 'https://build.avax.network/docs/fuji',
                         'text': 'Fuji current guidance.', 'fetched_at': '2026-09-10', 'origin': 'builder_hub_mcp'}]
        kb = Knowledge([
            {'title': 'Old Fuji docs', 'url': 'https://build.avax.network/docs/fuji.md', 'text': 'Fuji old guidance.', 'fetched_at': '2025-01-01'},
            {'title': 'Fuji community', 'url': 'https://cascade.team1.network/developers', 'text': 'Fuji ecosystem help.', 'fetched_at': '2026-09-10'}], mcp=Live())
        self.addCleanup(kb.close)
        rows = kb.search('Fuji')
        self.assertEqual(rows[0]['title'], 'Current Fuji docs')
        self.assertTrue(any('cascade.team1.network' in r['url'] for r in rows))
        self.assertFalse(any(r['title'] == 'Old Fuji docs' for r in rows))

    def test_unavailable_mcp_keeps_offline_retrieval_working(self):
        from wolfie.knowledge import Knowledge
        class Unavailable:
            def search(self, query, limit=3):
                return []
        kb = Knowledge([{'title': 'Fuji', 'url': 'https://build.avax.network/docs/fuji',
                         'text': 'Fuji chain ID 43113.', 'fetched_at': '2026-09-10'}], mcp=Unavailable())
        self.addCleanup(kb.close)
        self.assertIn('43113', kb.search('Fuji')[0]['text'])

    def test_cascade_specific_query_does_not_call_builder_hub(self):
        from wolfie.knowledge import Knowledge
        class Unexpected:
            def search(self, query, limit=3):
                raise AssertionError('Cascade should use its own sources')
        kb = Knowledge([{'title': 'Cascade', 'url': 'https://cascade.team1.network/developers',
                         'text': 'Cascade developer resources.', 'fetched_at': '2026-09-10'}], mcp=Unexpected())
        self.addCleanup(kb.close)
        self.assertTrue(kb.search('Cascade developer resources'))

    def test_curated_quickstart_is_loaded_alongside_snapshot(self):
        import json

        from wolfie.knowledge import Knowledge
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'snapshot.json').write_text('[]')
            (root / 'curated.json').write_text(json.dumps([{
                'url': 'https://build.avax.network/docs/primary-network',
                'title': 'Fuji chain ID RPC', 'text': 'Fuji chain ID is 43113.', 'fetched_at': '2026-09-10'}]))
            kb = Knowledge.from_file(root / 'snapshot.json')
            self.addCleanup(kb.close)
            self.assertIn('43113', kb.search('Fuji chain ID RPC')[0]['text'])

    def test_url_boundary_blocks_other_hosts_and_credentials(self):
        from wolfie.knowledge import allowed_url
        self.assertTrue(allowed_url('https://build.avax.network/docs/primary-network'))
        for url in ['http://build.avax.network/docs', 'https://build.avax.network.evil.test/',
                    'https://evil.test/', 'https://user@build.avax.network/',
                    'https://build.avax.network:8443/', 'file:///etc/passwd']:
            self.assertFalse(allowed_url(url))

    def test_html_removes_scripts_and_navigation_but_keeps_code(self):
        from wolfie.knowledge import extract
        text, links = extract('<nav>noise</nav><main><h1>Fuji</h1><pre>chainId: 43113</pre>'
                              '<script>secret script</script><a href="/docs/test">Docs</a></main>',
                              'https://build.avax.network/')
        self.assertIn('43113', text)
        self.assertNotIn('noise', text)
        self.assertNotIn('secret script', text)
        self.assertIn('https://build.avax.network/docs/test', links)

    def test_search_finds_specific_code_and_preserves_source(self):
        from wolfie.knowledge import Knowledge
        kb = Knowledge([
            {'url': 'https://build.avax.network/docs/fuji', 'title': 'Fuji network',
             'text': 'Fuji chain ID 43113. RPC endpoint for testnet deployment.', 'fetched_at': '2026-09-10'},
            {'url': 'https://cascade.team1.network/faq', 'title': 'Cascade',
             'text': 'Ecosystem onboarding and teams.', 'fetched_at': '2026-09-10'}])
        self.addCleanup(kb.close)
        rows = kb.search('what is Fuji chain ID?')
        self.assertEqual(rows[0]['url'], 'https://build.avax.network/docs/fuji')
        self.assertEqual(kb.search('" OR * ; DROP TABLE docs'), [])

    def test_failed_refresh_preserves_old_source(self):
        import json

        from wolfie.knowledge import refresh
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / 'snapshot.json'
            dest.write_text(json.dumps([{'url': 'https://cascade.team1.network/developers',
                'title': 'Old', 'text': 'Previously verified developer material.', 'fetched_at': '2026-09-01'}]))
            def failing(url):
                raise OSError('offline')
            report = refresh(['https://cascade.team1.network/developers'], dest, limit=1, fetcher=failing)
            self.assertEqual(report['retained'], 1)
            self.assertEqual(json.loads(dest.read_text())[0]['title'], 'Old')

    def test_inline_html_boundaries_do_not_merge_search_terms(self):
        from wolfie.knowledge import extract
        text, _ = extract('<main><span>Fuji</span><span>Chain ID</span><code>43113</code></main>',
                          'https://build.avax.network/docs/primary-network')
        self.assertIn('Fuji Chain ID 43113', text)

    def test_retrieval_limits_repetition_from_one_document(self):
        from wolfie.knowledge import Knowledge
        kb = Knowledge([
            {'url': 'https://build.avax.network/docs/cli', 'title': 'CLI',
             'text': 'Fuji network deployment ' * 1000, 'fetched_at': '2026-09-10'},
            {'url': 'https://build.avax.network/docs/network', 'title': 'Fuji network',
             'text': 'Fuji network endpoint and chain ID.', 'fetched_at': '2026-09-10'}])
        self.addCleanup(kb.close)
        rows = kb.search('Fuji network', 5)
        self.assertLessEqual(sum(r['url'].endswith('/cli') for r in rows), 2)


if __name__ == '__main__':
    unittest.main()
