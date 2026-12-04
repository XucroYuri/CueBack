"""Measure authenticated CLI search and preview delivery from a workstation to its team server."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic


def cli(binary, *args):
    result = subprocess.run([binary, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=130)
    if result.returncode:
        try:
            code = json.loads(result.stderr)['error']['code']
        except (ValueError, KeyError, TypeError):
            code = 'cli_failed'
        raise RuntimeError(f'{args[0]} failed ({code}, exit {result.returncode})')
    obj = json.loads(result.stdout)
    if obj.get('schema_version') != 1:
        raise ValueError('Unsupported CLI result schema')
    return obj


def exercise(args):
    status = cli(args.cli, 'status')
    caps = status['capabilities']
    if status['url'].rstrip('/') != args.server.rstrip('/'):
        raise ValueError('The CLI profile points to another server. Select the intended profile first.')
    if caps.get('mode') != 'team' or not caps.get('model_enabled') or not caps.get('model_fingerprint'):
        raise ValueError('An authenticated, model-enabled team service is required.')
    matches = [lib for lib in cli(args.cli, 'libraries')['libraries']
               if args.library in (lib['id'], lib['name'])]
    if len(matches) != 1 or matches[0]['status'] != 'ready':
        raise ValueError('Specify one ready, accessible library by its ID or unique name.')
    lib = matches[0]

    def query(_):
        start = monotonic()
        hits = cli(args.cli, 'search', args.query, '--library', lib['id'], '--limit', '5')['results']
        elapsed = monotonic() - start
        if not hits or any(hit['library_id'] != lib['id'] for hit in hits):
            raise ValueError('No results or unexpected result scope')
        semantic = next((hit for hit in hits if hit['kind'] == 'semantic'), None)
        if semantic is None:
            raise ValueError('No semantic candidate in the first five results. Try a scene description.')
        return round(elapsed, 3), semantic

    first_seconds, hit = query(0)
    detail = cli(args.cli, 'clip', hit['id'])['clip']
    if any(detail[key] != hit[key] for key in ('id', 'revision', 'asset_id', 'library_id', 'start_ms', 'end_ms', 'play_start_ms')):
        raise ValueError('The source clip or time range changed during the test.')
    if not 0 <= hit['play_start_ms'] <= hit['start_ms'] < hit['end_ms'] <= hit['duration_ms']:
        raise ValueError('Invalid source time range')
    with ThreadPoolExecutor(args.clients) as workers:
        times = [seconds for seconds, _ in workers.map(query, range(args.clients * args.rounds))]
    with TemporaryDirectory(prefix='cueback-lan-verify-') as tmp:
        preview = Path(tmp) / 'preview.mp4'
        start = monotonic()
        cli(args.cli, 'prepare', hit['id'], '--wait')
        ready_seconds = monotonic() - start
        start = monotonic()
        download = cli(args.cli, 'preview', hit['id'], '--output', str(preview))
        delivery_seconds = monotonic() - start
        digest = sha256()
        with preview.open('rb') as source:
            for chunk in iter(lambda: source.read(1 << 20), b''):
                digest.update(chunk)
        if digest.hexdigest() != download['sha256'] or preview.stat().st_size != download['bytes']:
            raise ValueError('Preview integrity check failed')
        probe = json.loads(subprocess.check_output([args.ffprobe, '-v', 'error', '-show_entries',
            'stream=codec_type,codec_name:format=duration', '-of', 'json', str(preview)], timeout=30))
        seconds = float(probe['format']['duration'])
        if abs(seconds - (hit['end_ms'] - hit['play_start_ms']) / 1000) > .15:
            raise ValueError('Preview duration differs from the requested source interval')
        if not any(s.get('codec_name') == 'h264' for s in probe['streams']):
            raise ValueError('No H.264 video in the prepared preview')
    return {'model_enabled': True, 'library_asset_count': lib['asset_count'], 'result_kind': hit['kind'],
            'start_ms': hit['start_ms'], 'end_ms': hit['end_ms'], 'play_start_ms': hit['play_start_ms'],
            'first_search_seconds': first_seconds, 'concurrent_clients': args.clients,
            'concurrent_search_seconds': times, 'prepare_seconds': round(ready_seconds, 3),
            'preview_download_seconds': round(delivery_seconds, 3), 'preview_bytes': download['bytes'],
            'preview_duration_seconds': seconds}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server', required=True, help='expected team origin, e.g. https://cueback.example.org')
    parser.add_argument('--library', required=True, help='library ID or exact name')
    parser.add_argument('--query', required=True)
    parser.add_argument('--clients', type=int, choices=range(1, 9), default=2)
    parser.add_argument('--rounds', type=int, choices=range(1, 11), default=2)
    parser.add_argument('--cli', default='cueback')
    parser.add_argument('--ffprobe', default='ffprobe')
    print(json.dumps(exercise(parser.parse_args()), ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
