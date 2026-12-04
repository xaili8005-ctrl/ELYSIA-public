import unittest

from server.http_api import ElysiaHTTPServer
from tests.helpers import SystemHarness


class SessionHistoryTests(unittest.TestCase):
    def test_interleaved_sessions_keep_separate_history(self):
        h = SystemHarness()
        try:
            api = ElysiaHTTPServer(system=h.system)
            api.handle_chat('session A first lesson', 'A')
            api.handle_chat('session B unrelated lesson', 'B')
            api.handle_chat('session A second lesson', 'A')
            turns = h.elysia._recent_turns(conversation_id='A')
            users = [t['content'] for t in turns if t['role'] == 'user']
            self.assertEqual(users, ['session A first lesson', 'session A second lesson'])
            self.assertEqual(len(api.handle_history(20, 'B')[1]['items']), 2)
            self.assertEqual(api.handle_history(20)[1]['items'], [])
            api.handle_chat('legacy default message')
            self.assertEqual(len(h.elysia._recent_turns()), 2)
            self.assertEqual(api.handle_chat('bad session', None)[0], 400)
            self.assertEqual(api.handle_chat('bad session', '')[0], 400)
        finally:
            h.close()
