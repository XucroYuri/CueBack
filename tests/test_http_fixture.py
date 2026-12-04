"""Check cleanup after failures at each stage of the HTTP fixture setup."""

import unittest
from unittest.mock import patch

from tests import http_fixture as fixture


class HTTPFixtureTests(unittest.TestCase):
    def test_setup_failures_release_acquired_resources(self):
        class StartingFixture(fixture.LocalServerTest):
            def setUp(self):
                super().setUp()
                self.start_server()

            def runTest(self):
                self.fail('The injected setup error should prevent the test from running.')

        for target, operation, sockets, threads in (
            (fixture, 'Server', 0, 0),
            (fixture.Thread, 'start', 1, 0),
            (fixture.LocalServerTest, 'req', 1, 1),
        ):
            with (
                self.subTest(operation=operation),
                patch.object(fixture.Application, 'close', autospec=True,
                             side_effect=fixture.Application.close) as close_app,
                patch.object(fixture.Server, 'server_close', autospec=True,
                             side_effect=fixture.Server.server_close) as close_server,
                patch.object(fixture.Thread, 'join', autospec=True, side_effect=fixture.Thread.join) as join,
                patch.object(target, operation, side_effect=RuntimeError('injected setup failure')),
            ):
                case = StartingFixture()
                result = case.run()
                self.assertEqual(len(result.errors), 1)
                self.assertIn('RuntimeError: injected setup failure', result.errors[0][1])
                close_app.assert_called_once_with(case.app)
                self.assertEqual(close_server.call_count, sockets)
                self.assertEqual(join.call_count, threads)
                self.assertTrue(all(call.args[0].socket.fileno() == -1 for call in close_server.call_args_list))
                self.assertTrue(all(not call.args[0].is_alive() for call in join.call_args_list))
                self.assertFalse(case.root.exists())
