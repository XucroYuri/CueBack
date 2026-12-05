"""CLI safety properties without invoking any external service."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class CLITests(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, '-m', 'cueback', *args], text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)

    def test_personal_service_refuses_network_binding(self):
        with TemporaryDirectory() as folder:
            proc=self.cli('serve','--data-dir',folder,'--host','0.0.0.0')
        self.assertEqual(proc.returncode,1)
        self.assertIn('回环',proc.stderr)
        self.assertEqual(proc.stdout,'')

    def test_https_parameters_cannot_silently_downgrade(self):
        with TemporaryDirectory() as folder:
            cfg=Path(folder)/'team.json';cfg.write_text('{"roots":[],"users":[]}',encoding='utf-8')
            cases=[('--cert','missing.pem'),
                   ('--team-config',str(cfg),'--host','0.0.0.0'),
                   ('--team-config',str(cfg),'--public-url','http://example.com'),
                   ('--public-url','https://example.com')]
            for args in cases:
                with self.subTest(args=args):
                    proc=self.cli('serve','--data-dir',folder,*args)
                    self.assertEqual(proc.returncode,1,proc.stdout+proc.stderr)
                    self.assertEqual(proc.stdout,'')

    def test_model_backend_is_explicit_and_rejects_unknown_values(self):
        help_text = self.cli('serve', '--help')
        self.assertEqual(help_text.returncode, 0)
        self.assertIn('--model-backend {cpu,gpu}', help_text.stdout)
        rejected = self.cli('serve', '--model-backend', 'auto')
        self.assertEqual(rejected.returncode, 2)
        self.assertIn('invalid choice', rejected.stderr)
        self.assertEqual(rejected.stdout, '')
        no_model = subprocess.run([sys.executable, '-m', 'cueback', 'serve', '--model-backend', 'gpu'],
                                  env={key: value for key, value in os.environ.items() if key != 'CUEBACK_MODEL'},
                                  capture_output=True, text=True, timeout=10)
        self.assertEqual(no_model.returncode, 1)
        self.assertIn('需要提供模型路径', no_model.stderr)

    def test_model_backend_is_forwarded_when_starting_the_service(self):
        script = '''
import json, sys
from unittest.mock import patch
import cueback.__main__ as main
class Captured(Exception):
    pass

def capture(path, **options):
    print(json.dumps({'path': str(path), **options}))
    raise Captured()

with patch('cueback.media.executable'), patch('cueback.embedding.make_encoder', side_effect=capture):
    try:
        raise SystemExit(main.main())
    except Captured:
        pass
'''
        with TemporaryDirectory() as folder:
            model = Path(folder) / 'fixture.litertlm'
            model.write_bytes(b'LITERTLMfixture')
            for backend in (None, 'cpu', 'gpu'):
                with self.subTest(backend=backend):
                    options = [] if backend is None else ['--model-backend', backend]
                    proc = subprocess.run([sys.executable, '-c', script, 'serve', '--model', str(model), *options],
                                          capture_output=True, text=True, timeout=10)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertEqual(json.loads(proc.stdout), {'path': str(model), 'backend': backend or 'cpu'})
            environment = dict(os.environ, CUEBACK_MODEL=str(model))
            proc = subprocess.run([sys.executable, '-c', script, 'serve', '--model-backend', 'gpu'], env=environment,
                                  capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), {'path': str(model), 'backend': 'gpu'})
            relative = subprocess.run([sys.executable, '-c', script, 'serve', '--model', 'fixture.litertlm'], cwd=folder,
                                      env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1])),
                                      capture_output=True, text=True, timeout=10)
            self.assertEqual(relative.returncode, 0, relative.stderr)
            self.assertEqual(json.loads(relative.stdout), {'path': str(model), 'backend': 'cpu'})
            missing = subprocess.run([sys.executable, '-c', script, 'serve', '--model', 'missing.litertlm'], cwd=folder,
                                     env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1])),
                                     capture_output=True, text=True, timeout=10)
            self.assertEqual(missing.returncode, 1)
            self.assertEqual(missing.stdout, '')

    def test_team_token_yields_verifiable_digest(self):
        import hashlib
        out=json.loads(self.cli('team-token').stdout)
        self.assertGreaterEqual(len(out['token']),32)
        self.assertEqual(hashlib.sha256(out['token'].encode()).hexdigest(),out['token_sha256'])


if __name__=='__main__': unittest.main()
