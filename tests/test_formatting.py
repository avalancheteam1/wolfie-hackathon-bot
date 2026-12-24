"""Markdown to Telegram entities, splitting, and the plain-text fallback."""

import time
import unittest

import test_bot

from wolfie.clients import MODEL, ModelClient, ServiceError, Telegram
from wolfie.formatting import LIMIT, render, split


def units(text):
    return len(text.encode('utf-16-le')) // 2


def covered(chunk, entity):
    raw = chunk.encode('utf-16-le')
    return raw[entity['offset'] * 2:(entity['offset'] + entity['length']) * 2].decode('utf-16-le')


def one(markdown):
    """[(type, covered text)] and the plain text of a short answer."""
    (chunk, entities), = split(*render(markdown))
    return chunk, [(e['type'], covered(chunk, e)) for e in entities]


class RenderTests(unittest.TestCase):
    def test_fences_inline_code_and_bold_become_entities(self):
        text, found = one('Use **forge** with `--broadcast`:\n```bash\nforge script S\n```\nDone.')
        self.assertEqual(text, 'Use forge with --broadcast:\nforge script S\nDone.')
        self.assertEqual(found, [('bold', 'forge'), ('code', '--broadcast'), ('pre', 'forge script S')])
        (_, entities), = split(*render('```solidity\ncontract A {}\n```'))
        self.assertEqual(entities, [{'type': 'pre', 'offset': 0, 'length': 13, 'language': 'solidity'}])
        (_, entities), = split(*render('```\nx\n```'))
        self.assertNotIn('language', entities[0])

    def test_offsets_are_utf16_code_units(self):
        (text, entities), = split(*render('😀 **🚀 go** `é`\n```js\n// 🔥\n```'))
        self.assertEqual(entities[0], {'type': 'bold', 'offset': 3, 'length': 5})
        self.assertEqual([covered(text, e) for e in entities], ['🚀 go', 'é', '// 🔥'])

    def test_unmatched_markers_and_operators_stay_literal(self):
        for literal in ('10 ** 18', '10**18', 'x**2 + y**2', '10 ** 18 and 2 ** 8', 'a ` b', '``a`',
                        '**open', 'close**', 'def f(**kwargs, **extra)', 'use **kwargs and **args',
                        'src/**/a.ts and test/**/b.ts', '__init__ ***x***', '# Title', '[a](b)'):
            with self.subTest(literal=literal):
                self.assertEqual(one(literal), (literal, []))

    def test_unclosed_fence_is_code_to_the_end(self):
        self.assertEqual(one('Try:\n```ts\nconst a = `b`\n**c**'),
                         ('Try:\nconst a = `b`\n**c**', [('pre', 'const a = `b`\n**c**')]))

    def test_nothing_is_interpreted_inside_code(self):
        self.assertEqual(one('`**a**` and ``x ` y``'), ('**a** and x ` y', [('code', '**a**'), ('code', 'x ` y')]))
        self.assertEqual(one('````\n```\n**a**\n````')[1], [('pre', '```\n**a**')])
        # Telegram allows no bold around code, so bold stops at it.
        self.assertEqual(one('**run `forge` now**')[1], [('bold', 'run '), ('code', 'forge'), ('bold', ' now')])

    def test_indented_fences_in_lists_lose_only_their_indentation(self):
        self.assertEqual(one('1. Run:\n   ```sh\n   a\n     b\n   ```')[0], '1. Run:\na\n  b')

    def test_hostile_input_is_linear(self):
        started = time.monotonic()
        for text in ('**a ' * 30000, '` `` ``` ' * 20000, '`' * 100000 + 'x', '```' + ' ' * 100000 + '`',
                     ' ' * 100000 + 'x', '**' * 50000, '\n' * 60000 + 'x', '```\n' + 'a\n' * 40000):
            split(*render(text))
        self.assertLess(time.monotonic() - started, 5)


class SplitTests(unittest.TestCase):
    def assert_fits(self, chunks):
        for chunk, entities in chunks:
            self.assertTrue(chunk.strip())
            self.assertLessEqual(units(chunk), LIMIT)
            for entity in entities:
                self.assertLessEqual(entity['offset'] + entity['length'], units(chunk))

    def test_prefers_paragraph_then_line_boundaries(self):
        first, second = 'a' * 2500 + '\n' + 'b' * 500, 'c' * 1500
        self.assertEqual([c for c, _ in split(first + '\n\n' + second)], [first + '\n', second])
        self.assertEqual([c for c, _ in split('a' * 3000 + '\n' + 'b' * 3000)], ['a' * 3000, 'b' * 3000])
        words = split('word ' * 2000)
        self.assert_fits(words)
        self.assertEqual(' '.join(c for c, _ in words), 'word ' * 2000)

    def test_a_block_that_fits_is_moved_whole_to_the_next_message(self):
        code = '\n'.join(['x = 1'] * 500)
        chunks = split(*render('intro\n' * 400 + f'```py\n{code}\n```'))
        self.assert_fits(chunks)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[1][0], code)
        self.assertEqual(chunks[0][1], [])

    def test_an_over_long_block_stays_code_in_every_part(self):
        code = '\n'.join(f'line {n} 😀' for n in range(2000))
        chunks = split(*render(f'Intro\n\n```py\n{code}\n```'))
        self.assert_fits(chunks)
        parts = [(chunk, e) for chunk, entities in chunks for e in entities]
        self.assertGreater(len(parts), 3)
        self.assertEqual('\n'.join(covered(c, e) for c, e in parts), code)
        for chunk, entity in parts:
            self.assertEqual((entity['type'], entity['language']), ('pre', 'py'))
            self.assertIn(entity, [e for c, es in chunks if c == chunk for e in es])

    def test_surrogate_pairs_are_never_split_and_nothing_is_lost(self):
        text = 'a' + '😀' * 5000
        chunks = split(text)
        self.assert_fits(chunks)
        self.assertEqual(''.join(c for c, _ in chunks), text)
        self.assertEqual(units(chunks[0][0]), LIMIT - 1)

    def test_never_an_empty_message(self):
        self.assertEqual(split(''), [('…', [])])
        self.assertEqual(split(*render('```\n```')), [('…', [])])
        self.assert_fits(split('a' * LIMIT + '\n' * 9000 + 'b'))


class RecordingTelegram(Telegram):
    def __init__(self, *failures):
        super().__init__('test-only-token', base='http://127.0.0.1:1')
        self.calls, self.failures = [], list(failures)

    def call(self, method, payload=None, timeout=45):
        self.calls.append(dict(payload))
        failure = self.failures.pop(0) if self.failures else None
        if failure:
            raise failure
        return {'message_id': len(self.calls)}


class SendTests(unittest.TestCase):
    def test_buttons_go_last_and_long_answers_are_never_truncated(self):
        tg = RecordingTelegram()
        answer = 'x' * 100000  # Far beyond what 4096 output tokens usually produce.
        tg.send(-100, answer, topic=23, reply_to=4, buttons=[['b']])
        self.assertEqual(''.join(c['text'] for c in tg.calls), answer)
        self.assertEqual([('reply_markup' in c) for c in tg.calls], [False] * (len(tg.calls) - 1) + [True])
        self.assertEqual(tg.calls[0]['reply_parameters']['message_id'], 4)
        self.assertNotIn('entities', tg.calls[0])
        self.assertNotIn('parse_mode', tg.calls[0])

    def test_rejected_formatting_is_resent_once_as_plain_text(self):
        tg = RecordingTelegram(ServiceError('Service HTTP 400', status=400))
        tg.send(2, 'a b', spans=[('bold', 0, 1, None)])
        first, second = tg.calls
        self.assertIn('entities', first)
        self.assertEqual(second, {k: v for k, v in first.items() if k != 'entities'})
        rejected = ServiceError('Service HTTP 400', status=400)
        tg = RecordingTelegram(rejected, rejected)
        with self.assertRaises(ServiceError):
            tg.send(2, 'a b', spans=[('bold', 0, 1, None)])
        self.assertEqual(len(tg.calls), 2)

    def test_uncertain_failures_and_plain_text_are_never_resent(self):
        for failure in (ServiceError('Service request failed'), ServiceError('Service HTTP 500', status=500),
                        ServiceError('Service HTTP 403', status=403), ServiceError('Telegram rejected')):
            tg = RecordingTelegram(failure)
            with self.assertRaises(ServiceError):
                tg.send(2, 'a b', spans=[('bold', 0, 1, None)])
            self.assertEqual(len(tg.calls), 1)
        tg = RecordingTelegram(ServiceError('Service HTTP 400', status=400))
        with self.assertRaises(ServiceError):
            tg.send(2, 'plain')
        self.assertEqual(len(tg.calls), 1)


class TruncatedAnswerTests(unittest.TestCase):
    def test_the_length_notice_stays_outside_a_cut_off_block(self):
        from unittest.mock import patch
        model = ModelClient('test-only-key')
        response = {'status': 'incomplete', 'usage': {'input_tokens': 1, 'output_tokens': 1, 'cost': 0},
                    'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': '```js\nlet a'}]}]}
        with patch('wolfie.clients.post_json', return_value=response):
            text = model.complete(model.payload(MODEL, '', [], 100))['text']
        self.assertEqual(one(text)[1], [('pre', 'let a')])
        self.assertIn('length limit', one(text)[0])


class BotFormattingTests(unittest.TestCase):
    message = test_bot.BotTests.message
    activate = test_bot.BotTests.activate
    dm = test_bot.BotTests.dm

    def setUp(self):
        test_bot.BotTests.setUp(self)
        self.model.complete = lambda payload: {'text': self.answer, 'cost_micro': 1}
        self.answer = '**Fuji** `43113`\n```js\nlet a'
        self.tg_calls = RecordingTelegram()
        self.tg.send = self.tg_calls.send
        self.activate()

    def test_ai_answers_are_converted_but_references_and_history_are_not(self):
        self.bot.handle(self.message('@wolfie_test_bot What is Fuji?', user=2))
        sent = self.tg_calls.calls[-1]
        self.assertTrue(sent['text'].startswith('Fuji 43113\nlet a\n\nReferences consulted:\n[1] https://'))
        self.assertEqual([(e['type'], covered(sent['text'], e)) for e in sent['entities']],
                         [('bold', 'Fuji'), ('code', '43113'), ('pre', 'let a')])
        stored = self.store.history(f'{self.ethrome.id}:-100:2:group')
        self.assertEqual(stored[-1]['content'], self.answer)

    def test_static_text_is_not_converted_and_the_secret_reply_shows_the_command_as_code(self):
        self.bot.handle(self.message('/help', user=2))
        self.assertNotIn('entities', self.tg_calls.calls[-1])
        self.bot.handle(self.message('/help PRIVATE_KEY=0x' + 'ab12' * 16, user=2))
        sent = self.tg_calls.calls[-1]
        self.assertEqual([(e['type'], covered(sent['text'], e)) for e in sent['entities']],
                         [('code', 'cast wallet import fuji-dev --interactive')])


if __name__ == '__main__':
    unittest.main()
