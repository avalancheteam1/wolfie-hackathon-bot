import unittest

from wolfie.questions import (
    is_event_question,
    is_pasted_code,
    needs_private_help,
    should_search_docs,
)

CONCEPTUAL = (
    'How do I deploy a smart contract with Foundry?',
    'My contract fails, why?',
    'how do I submit a transaction with viem?',
    'What is the deadline parameter in a swap permit?',
    'How do I write a function that accepts payments?',
    'What does a TypeError mean in viem?',
    'How do I import OpenZeppelin in Foundry?',
    'Which contract should I use? {name} is a placeholder',
    'Come faccio il deploy di un contratto con Hardhat?',
    'Come invio una transazione con ethers?',
)
CODE = (
    '```solidity\ncontract A {}\n```',
    'contract Counter { uint count; }',
    'contract Vault is Ownable {\n  uint x;\n}',
    'function inc() public { count += 1; }',
    'DeclarationError: Undeclared identifier.',
    'Error (7576): Undeclared identifier.',
    'Error: execution reverted',
    'Traceback (most recent call last):\n  File "a.py", line 3',
    '    at send (/app/node_modules/viem/index.ts:12:9)',
    'const hash = await client.sendTransaction(request);',
    'import {Test} from "forge-std/Test.sol";',
    'pragma solidity ^0.8.24;',
)
EVENT = (
    'What are our Team1 tracks and prizes?',
    'How do I submit my project?',
    'When is the submission deadline?',
    'Who are the mentors?',
    'What is the prize for the smart contract track?',
    'Quali sono i premi?',
    'Quando è la scadenza?',
    'Come funziona la consegna del progetto?',
    'Quali sono i criteri di valutazione?',
)


class QuestionTests(unittest.TestCase):
    def test_conceptual_questions_search_docs(self):
        for text in CONCEPTUAL:
            with self.subTest(text=text):
                self.assertFalse(is_pasted_code(text))
                self.assertFalse(is_event_question(text))
                self.assertTrue(should_search_docs(text))

    def test_pasted_code_and_traces_skip_docs_unless_avalanche_is_named(self):
        for text in CODE:
            with self.subTest(text=text):
                self.assertTrue(is_pasted_code(text))
                self.assertTrue(needs_private_help(text))
                self.assertFalse(should_search_docs(text))
                self.assertTrue(should_search_docs(text + '\nThis is on Fuji.'))

    def test_hackathon_logistics_skip_generic_docs(self):
        for text in EVENT:
            with self.subTest(text=text):
                self.assertTrue(is_event_question(text))
                self.assertFalse(should_search_docs(text))

    def test_debugging_requests_still_move_to_private_help(self):
        self.assertTrue(needs_private_help('can you debug this?'))
        self.assertFalse(needs_private_help('How do I deploy a smart contract with Foundry?'))


if __name__ == '__main__':
    unittest.main()
