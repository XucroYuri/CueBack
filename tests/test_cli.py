"""CLI safety properties without invoking any external service."""
import json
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

    def test_team_token_yields_verifiable_digest(self):
        import hashlib
        out=json.loads(self.cli('team-token').stdout)
        self.assertGreaterEqual(len(out['token']),32)
        self.assertEqual(hashlib.sha256(out['token'].encode()).hexdigest(),out['token_sha256'])


if __name__=='__main__': unittest.main()
