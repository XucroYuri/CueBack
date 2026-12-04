"""Exercise scan/search routing and model ownership without a model runtime."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import signal
import sys
from time import monotonic, sleep
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, call, patch

from cueback.__main__ import main
from cueback.access import digest
from cueback.server import APIError, Application, Server


class FakeEncoder:
    def __init__(self, fingerprint='test-weights'):
        self.fingerprint = fingerprint
        self.encode_clip = Mock(return_value=(1.0, 0.0))
        self.encode_query = Mock(return_value=(1.0, 0.0))
        self.close = Mock()


@contextmanager
def team_server(app):
    with Server(('127.0.0.1', 0), app) as server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02})
        thread.start()

        def request(route, body=None, user='reader', status=200):
            headers = {'Authorization': 'Bearer ' + user, 'Content-Type': 'application/json'}
            with closing(HTTPConnection(*server.server_address, timeout=4)) as conn:
                conn.request('GET' if body is None else 'POST', route,
                             body=None if body is None else json.dumps(body), headers=headers)
                with conn.getresponse() as response:
                    data = json.load(response)
                    if response.status != status:
                        raise AssertionError((response.status, data))
                    return data

        try:
            yield request
        finally:
            server.shutdown()
            thread.join()


def wait_for_job(app, job_id, predicate):
    deadline = monotonic() + 4
    while monotonic() < deadline:
        job = app.scan_jobs.get(job_id)
        if predicate(job):
            return job
        sleep(0.025)
    raise AssertionError('The scan job did not reach the expected state')


class DualQueryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.data = self.root / 'data'
        self.weights = self.root / 'private-weights.litertlm'
        self.weights.touch()

    def library(self, app, name, indexed_by=None):
        folder = self.root / 'media' / name
        folder.mkdir(parents=True)
        (folder / 'sample.mp4').write_bytes(name.encode())
        library_id = app.catalog.add_library(str(folder))['id']
        if indexed_by is not None:
            app.catalog.scan(library_id, indexed_by)
        return library_id

    def cli(self, *args, env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ['cueback', 'serve', '--data-dir', str(self.data), *args]
        with patch.dict(os.environ), patch.object(sys, 'argv', argv), \
                patch('cueback.media.executable'), redirect_stdout(stdout), redirect_stderr(stderr):
            os.environ.pop('CUEBACK_MODEL', None)
            os.environ.pop('CUEBACK_SEPARATE_QUERY_MODEL', None)
            os.environ.update(env or {})
            code = main()
        return code, stdout.getvalue(), stderr.getvalue()

    @patch('cueback.catalog._duration_ms', return_value=2000)
    def test_http_search_finishes_while_scan_is_blocked_and_enforces_scope(self, _duration):
        scan, query = FakeEncoder(), FakeEncoder()
        config = self.root / 'team.json'
        users = [{'name': 'reader', 'token_sha256': digest('reader'), 'libraries': []},
                 {'name': 'admin', 'token_sha256': digest('admin'), 'libraries': ['*'], 'manage': True}]
        media = self.root / 'media'
        media.mkdir()
        settings = {'roots': [str(media)], 'users': users}
        config.write_text(json.dumps(settings), encoding='utf-8')
        with closing(Application(self.data, config, scan, query_encoder=query)) as app:
            ready = self.library(app, 'ready', scan)
            hidden = self.library(app, 'private', scan)
            old = self.library(app, 'old', FakeEncoder('old-weights'))
            building = self.library(app, 'building')
            users[0]['libraries'] = [ready, old]
            config.write_text(json.dumps(settings), encoding='utf-8')
            entered, release = Event(), Event()

            def hold_window(path, start, end):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('scan was never released')
                return (1.0, 0.0)

            scan.encode_clip.side_effect = hold_window
            text = '两人正在交谈'
            with team_server(app) as request:
                try:
                    job = request(f'/api/libraries/{building}/scan', {}, user='admin', status=202)
                    self.assertTrue(entered.wait(4))
                    caps = request('/api/capabilities')
                    self.assertEqual(caps['query_model_mode'], 'separate')
                    self.assertTrue(caps['model_enabled'])
                    self.assertEqual(caps['model_fingerprint'], scan.fingerprint)
                    self.assertEqual((caps['mode'], caps['protocol'], caps['can_scan']), ('team', 1, False))
                    for scope in ([hidden], [old]):
                        self.assertEqual(request('/api/search', {'query': text, 'library_ids': scope})['results'], [])
                    query.encode_query.assert_not_called()
                    result, = request('/api/search', {'query': text, 'library_ids': [ready, hidden, old]})['results']
                    self.assertEqual((result['library_id'], result['kind']), (ready, 'semantic'))
                    self.assertEqual((result['start_ms'], result['end_ms']), (0, 2000))
                    query.encode_query.assert_called_once_with(text)
                    query.encode_clip.assert_not_called()
                    scan.encode_query.assert_not_called()
                    self.assertEqual(app.scan_jobs.get(job['job_id'])['status'], 'running')
                finally:
                    release.set()
            wait_for_job(app, job['job_id'], lambda row: row['status'] == 'succeeded')
            self.assertEqual({row['id']: row['status'] for row in app.catalog.libraries()}[building], 'ready')
        scan.close.assert_called_once_with()
        query.close.assert_called_once_with()

    @patch('cueback.catalog._duration_ms', return_value=2000)
    def test_runtime_model_errors_keep_weights_path_out_of_logs(self, _duration):
        scan, query = FakeEncoder(), FakeEncoder()
        media = self.root / 'media'
        media.mkdir()
        config = self.root / 'team.json'
        config.write_text(json.dumps({'roots': [str(media)], 'users': [
            {'name': 'reader', 'token_sha256': digest('reader'), 'libraries': ['*']},
        ]}), encoding='utf-8')
        with closing(Application(self.data, config, scan, query_encoder=query)) as app:
            ready = self.library(app, 'ready', scan)
            building = self.library(app, 'building')
            failure = RuntimeError(f'native error for {self.weights}')
            scan.encode_clip.side_effect = query.encode_query.side_effect = failure
            err = io.StringIO()
            with team_server(app) as request, redirect_stderr(err):
                job = app.scan(building)
                request('/api/search', {'query': '人物对视', 'library_ids': [ready]}, status=500)
                wait_for_job(app, job['id'], lambda row: row['error'] is not None)
            self.assertIn('视频模型编码失败', err.getvalue())
            self.assertIn('语义查询模型编码失败', err.getvalue())
            self.assertNotIn(str(self.weights), err.getvalue())

    @patch('cueback.catalog._duration_ms', return_value=2000)
    def test_shared_and_separate_applications_coexist_and_reopen_existing_vectors(self, _duration):
        shared, scan, query = FakeEncoder(), FakeEncoder(), FakeEncoder()
        with closing(Application(self.data, encoder=shared)) as first:
            library = self.library(first, 'ready', shared)
            with closing(Application(self.data, encoder=scan, query_encoder=query)) as peer:
                self.assertEqual(first.query_model_mode, 'shared')
                result, = first.search('人物对视', [library], 1)
                shared.encode_query.assert_called_once_with('人物对视')
                self.assertEqual(peer.search('人物对视', [library], 1), [result])
                query.encode_query.assert_called_once_with('人物对视')
                scan.encode_query.assert_not_called()
                first.close()
                shared.close.assert_called_once_with()
                self.assertEqual(peer.search('人物对视', [library], 1), [result])
        shared.close.assert_called_once_with()
        scan.close.assert_called_once_with()
        query.close.assert_called_once_with()
        reopened = FakeEncoder()
        with closing(Application(self.data, encoder=reopened, query_encoder=reopened)) as app:
            self.assertEqual(app.query_model_mode, 'shared')
            self.assertEqual(app.search('人物对视', [library], 1), [result])
            reopened.encode_clip.assert_not_called()
        reopened.close.assert_called_once_with()

    @patch('cueback.catalog._duration_ms', return_value=2000)
    def test_concurrent_close_drains_active_search_and_scan_before_releasing_models(self, _duration):
        scan, query = FakeEncoder(), FakeEncoder()
        scan_entered, release_scan, scan_finished = Event(), Event(), Event()
        query_entered, release_query, draining = Event(), Event(), Event()

        def hold_query(text):
            query_entered.set()
            if not release_query.wait(10):
                raise TimeoutError('query was never released')
            query.close.assert_not_called()
            return (1.0, 0.0)

        def hold_scan(path, start, end):
            scan_entered.set()
            if not release_scan.wait(10):
                raise TimeoutError('scan was never released')
            scan.close.assert_not_called()
            scan_finished.set()
            return (1.0, 0.0)

        query.encode_query.side_effect = hold_query
        with closing(Application(self.data, encoder=scan, query_encoder=query)) as app, ThreadPoolExecutor(3) as pool:
            library = self.library(app, 'ready', scan)
            building = self.library(app, 'building')
            scan.encode_clip.side_effect = hold_scan
            scan.close.side_effect = lambda: self.assertTrue(scan_finished.is_set())
            wait_for = app._idle.wait_for

            def wait_for_searches(predicate):
                draining.set()
                return wait_for(predicate)

            with patch.object(app._idle, 'wait_for', side_effect=wait_for_searches):
                try:
                    app.scan(building)
                    self.assertTrue(scan_entered.wait(4))
                    search = pool.submit(app.search, '人物对视', [library], 1)
                    self.assertTrue(query_entered.wait(4))
                    first = pool.submit(app.close)
                    self.assertTrue(draining.wait(4))
                    second = pool.submit(app.close)
                    with self.assertRaises(APIError) as refused:
                        app.search('人物对视', [library], 1)
                    self.assertEqual(refused.exception.status, 503)
                    with self.assertRaises(APIError):
                        app.scan(library)
                    release_query.set()
                    self.assertEqual(search.result(timeout=4)[0]['library_id'], library)
                    scan.close.assert_not_called()
                    query.close.assert_not_called()
                finally:
                    release_query.set()
                    release_scan.set()
                first.result(timeout=4)
                second.result(timeout=4)
        scan.close.assert_called_once_with()
        query.close.assert_called_once_with()

    def test_cli_modes_and_factory_counts(self):
        for model, env_mode, flag, mode, count in [
            (False, None, False, 'none', 0), (True, None, False, 'shared', 1),
            (True, '0', False, 'shared', 1), (True, None, True, 'separate', 2),
            (True, '1', False, 'separate', 2), (True, '0', True, 'separate', 2),
            (True, '1', True, 'separate', 2),
        ]:
            with self.subTest(model=model, env_mode=env_mode, flag=flag):
                encoders = [FakeEncoder() for _ in range(count)]
                env = {} if env_mode is None else {'CUEBACK_SEPARATE_QUERY_MODEL': env_mode}
                args = ['--separate-query-model'] if flag else []
                if model and env_mode == '1':
                    env['CUEBACK_MODEL'] = str(self.weights)
                elif model:
                    args.extend(['--model', str(self.weights)])
                with patch('cueback.embedding.make_encoder', side_effect=encoders) as factory, \
                        patch.object(Server, 'serve_forever', autospec=True) as serve:
                    code, out, err = self.cli(*args, env=env)
                self.assertEqual((code, err), (0, ''))
                self.assertIn('url', json.loads(out))
                self.assertNotIn(str(self.weights), out)
                self.assertEqual(serve.call_args.args[0].app.query_model_mode, mode)
                self.assertEqual(factory.call_args_list, [call(self.weights)] * count)
                for encoder in encoders:
                    encoder.close.assert_called_once_with()

    def test_invalid_environment_and_missing_weights_fail_before_loading(self):
        with patch('cueback.embedding.make_encoder') as factory:
            for value in ('', 'true', '01', '１', '1 ', ' 1', '1\nEXTRA', '0;unexpected'):
                with self.subTest(value=value):
                    code, out, err = self.cli('--separate-query-model', '--model', str(self.weights),
                                              env={'CUEBACK_SEPARATE_QUERY_MODEL': value})
                    self.assertEqual((code, out), (1, ''))
                    self.assertEqual(err.strip(), 'CUEBACK_SEPARATE_QUERY_MODEL 仅接受 0 或 1。')
            for args, env in [(['--separate-query-model'], {}), ([], {'CUEBACK_SEPARATE_QUERY_MODEL': '1'})]:
                code, out, err = self.cli(*args, env=env)
                self.assertEqual((code, out), (1, ''))
                self.assertIn('--model', err)
            factory.assert_not_called()

    def test_model_load_failures_release_only_acquired_instances_and_hide_paths(self):
        scan, query = FakeEncoder(), FakeEncoder('other-weights')
        error = RuntimeError(f'native load failed for {self.weights}')
        missing = self.root / 'private-missing.litertlm'
        blank = FakeEncoder(' ')
        cases = [
            (missing, [], '建库模型加载失败'),
            (self.weights, [error], '建库模型加载失败'),
            (self.weights, [scan, error], '独立查询模型加载失败'),
            (self.weights, [scan, scan], '各有一个模型实例'),
            (self.weights, [scan, query], '指纹不一致'),
            (self.weights, [blank, FakeEncoder(' ')], '指纹必须是非空字符串'),
        ]
        for path, outputs, message in cases:
            with self.subTest(message=message, loads=len(outputs)):
                loaded = {obj for obj in outputs if isinstance(obj, FakeEncoder)}
                for obj in loaded:
                    obj.close.reset_mock()
                with patch('cueback.embedding.make_encoder', side_effect=outputs) as factory, \
                        patch.object(Server, 'serve_forever') as serve:
                    code, out, err = self.cli('--model', str(path), '--separate-query-model')
                self.assertEqual((code, out), (1, ''))
                self.assertNotIn(str(path), err)
                self.assertIn(message, err)
                self.assertEqual(factory.call_count, len(outputs))
                serve.assert_not_called()
                for obj in loaded:
                    obj.close.assert_called_once_with()

    def test_application_and_server_startup_failures_release_both_instances(self):
        for target in ('cueback.server.Application.favorite_db', 'cueback.server.Server.server_bind'):
            with self.subTest(target=target):
                scan, query = FakeEncoder(), FakeEncoder()
                with patch('cueback.embedding.make_encoder', side_effect=[scan, query]), \
                        patch(target, side_effect=OSError('startup failure')), patch.object(Server, 'serve_forever') as serve:
                    code, out, err = self.cli('--model', str(self.weights), '--separate-query-model')
                self.assertEqual((code, out, err.strip()), (1, '', 'startup failure'))
                serve.assert_not_called()
                scan.close.assert_called_once_with()
                query.close.assert_called_once_with()

    def test_invalid_injected_pair_and_close_failure_release_all_instances_once(self):
        query = FakeEncoder()
        with self.assertRaisesRegex(ValueError, '建库模型'):
            Application(self.data, query_encoder=query)
        query.close.assert_called_once_with()
        scan, query = FakeEncoder(), FakeEncoder('different')
        with self.assertRaisesRegex(ValueError, '指纹不一致'):
            Application(self.data, encoder=scan, query_encoder=query)
        scan.close.assert_called_once_with()
        query.close.assert_called_once_with()
        scan, query = FakeEncoder(), FakeEncoder()
        app = Application(self.data, encoder=scan, query_encoder=query)
        query.close.side_effect = RuntimeError(f'query close failed for {self.weights}')
        with self.assertRaisesRegex(RuntimeError, '^模型关闭失败。$'):
            app.close()
        app.close()
        scan.close.assert_called_once_with()
        query.close.assert_called_once_with()

    def test_stop_signals_use_normal_cleanup_and_restore_the_previous_handlers(self):
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(sig=sig):
                previous = signal.getsignal(sig)
                scan, query = FakeEncoder(), FakeEncoder()

                def stop(server, poll_interval):
                    handler = signal.getsignal(sig)
                    self.assertTrue(callable(handler))
                    handler(sig, None)
                    server.service_actions()
                    self.fail('the server should have stopped')

                with patch('cueback.embedding.make_encoder', side_effect=[scan, query]), \
                        patch.object(Server, 'serve_forever', autospec=True, side_effect=stop):
                    code, out, err = self.cli('--model', str(self.weights), '--separate-query-model')
                self.assertEqual((code, err), (0, ''))
                self.assertIn('url', json.loads(out))
                self.assertIs(signal.getsignal(sig), previous)
                scan.close.assert_called_once_with()
                query.close.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
