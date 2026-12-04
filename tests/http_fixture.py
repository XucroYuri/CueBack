"""Loopback HTTP fixtures for the server and client integration tests."""

from contextlib import ExitStack, closing, contextmanager
from http.cookiejar import CookieJar
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from cueback.server import Application, Server


@contextmanager
def running(server):
    with server:
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def serving(app):
    with closing(app), running(Server(('127.0.0.1', 0), app)) as server:
        yield server


class LocalServerTest(unittest.TestCase):
    request_timeout = 15

    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.root = Path(self.resources.enter_context(TemporaryDirectory())).resolve()

    def start_server(self, config=None, **app_options):
        self.app = Application(self.root / 'data', config, **app_options)
        self.url = self.resources.enter_context(serving(self.app)).public_url
        if config is None:
            self.client = build_opener(HTTPCookieProcessor(CookieJar()))
            with self.req('/launch?' + urlencode({'ticket': self.app.access.ticket})) as response:
                response.read()

    def req(self, route, method='GET', body=None, headers=None, client=None):
        data = json.dumps(body).encode() if body is not None else None
        fields = {'Content-Type': 'application/json'} if data else {}
        fields.update(headers or {})
        request = Request(self.url + route, data=data, method=method, headers=fields)
        return (client or self.client).open(request, timeout=self.request_timeout)
