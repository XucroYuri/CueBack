// Uses the Node.js runtime already required by dsh. CLI output stays in this process.
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import { isIP } from 'node:net';
import path from 'node:path';

const [action, ...args] = process.argv.slice(2);
const root = action === 'finish' ? args[0] : process.cwd();
const privateDir = path.join(root, '.private');
const settingsFile = path.join(privateDir, 'settings.json');
const receiptFile = path.join(privateDir, 'result.json');
const reportFile = path.join(root, 'report.json');
const report = {};
let stage = action;

class CheckError extends Error {
    constructor(code, exit = 1, http) {
        super(code);
        this.detail = { stage, code, exit };
        if (Number.isInteger(http) && http >= 100 && http <= 599) this.detail.http_status = http;
    }
}
function check(condition, code) {
    if (!condition) throw new CheckError(code);
}
function saveJSON(file, data) {
    fs.writeFileSync(file, JSON.stringify(data, null, 2) + '\n', { mode: 0o600 });
}
function readJSON(file) {
    return JSON.parse(fs.readFileSync(file, 'utf8'));
}
function hashFile(file) {
    const hash = createHash('sha256');
    const fd = fs.openSync(file, 'r');
    const buffer = Buffer.alloc(128 * 1024);
    try {
        let count;
        while ((count = fs.readSync(fd, buffer)) > 0) hash.update(buffer.subarray(0, count));
    } finally {
        fs.closeSync(fd);
    }
    return hash.digest('hex');
}
function profileIn(home) {
    const directory = process.platform === 'darwin' ? path.join(home, 'Library/Application Support')
        : process.env.XDG_CONFIG_HOME || path.join(home, '.config');
    return path.join(directory, 'cueback-client', 'profile.json');
}
function isFile(file) {
    return fs.lstatSync(file, { throwIfNoEntry: false })?.isFile() === true;
}

// Match the CLI's origin spelling. A browser URL parser rewrites IPv6 and some hostnames.
const originPattern = /^(https?):\/\/(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::([0-9]+))?\/?$/i;
function origin(raw) {
    const match = typeof raw === 'string' && originPattern.exec(raw);
    check(match && !/\s/.test(raw), 'invalid_origin');
    const [, protocol, host, portText] = match;
    const scheme = protocol.toLowerCase();
    const port = Number(portText ?? 0);
    if (host.startsWith('[')) {
        check(isIP(host.slice(1, -1)) === 6, 'invalid_origin');
    } else {
        const labels = host.replace(/\.$/, '').split('.');
        check(host.length <= 253 && labels.every(label => /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/.test(label)), 'invalid_origin');
    }
    check(portText === undefined || (port >= 1 && port <= 65535), 'invalid_origin');
    const defaultPort = scheme === 'https' ? 443 : 80;
    return scheme + '://' + host.toLowerCase() + (port && port !== defaultPort ? ':' + port : '');
}
function checkTransport(server, allowLan) {
    if (server.startsWith('https:') || allowLan === 'yes') return;
    const [, , host] = originPattern.exec(server);
    const ipv6 = host.startsWith('[') ? new URL(`http://${host}`).hostname : '';
    const loopback = host === 'localhost' || (isIP(host) === 4 && host.startsWith('127.')) ||
        ipv6 === '[::1]' || /^\[::ffff:7f[0-9a-f]{2}:[0-9a-f]{1,4}\]$/.test(ipv6);
    check(loopback, 'lan_http_requires_explicit_opt_in');
    // The CLI also enforces its private/link-local IP policy before reading the token.
}

const cliErrors = new Set('invalid_url insecure_url config input interrupted unauthorized forbidden not_found busy redirect http_error timeout connection protocol file_exists prepare_failed usage local_error'.split(' '));
function runCLI(cfg, ...argv) {
    stage = argv[0];
    const env = { ...process.env, HOME: cfg.home, XDG_CONFIG_HOME: path.join(cfg.home, '.config') };
    for (const key of ['CUEBACK_URL', 'CUEBACK_TOKEN', 'CUEBACK_ALLOW_INSECURE_LAN']) delete env[key];
    const result = spawnSync(cfg.cli, argv, {
        env, encoding: 'utf8', maxBuffer: 32 * 1024 * 1024, stdio: ['ignore', 'pipe', 'pipe'],
    });
    if (result.status !== 0) {
        let error;
        try { error = JSON.parse(result.stderr).error; } catch { /* A blocked executable can have no JSON. */ }
        const code = cliErrors.has(error?.code) ? error.code : result.signal || result.error?.code || 'cli_exit';
        // Child launch errors and signals have no numeric process status.
        const exit = result.status ?? (result.signal === 'SIGKILL' ? 137 : result.signal === 'SIGTERM' ? 143 : result.signal === 'SIGINT' ? 130 : 126);
        throw new CheckError(code, exit, error?.http_status);
    }
    if (stage === '--version') {
        const match = /^cueback ([0-9]+(?:\.[0-9]+){1,3}(?:[-+][A-Za-z0-9.+-]+)?)$/.exec(result.stdout.trim());
        check(match && match[1].length <= 64, 'invalid_cli_version');
        return match[1];
    }
    let output;
    try { output = JSON.parse(result.stdout); } catch { throw new CheckError('invalid_cli_json'); }
    check(output?.schema_version === 1, 'unsupported_schema');
    return output;
}
function status(cfg) {
    const data = runCLI(cfg, 'status');
    check(origin(data.url) === cfg.server, 'wrong_service_origin');
    const caps = data.capabilities;
    check(caps?.mode === 'team' && caps.protocol === 1 && typeof caps.model_enabled === 'boolean', 'wrong_service_protocol');
    check(typeof caps.version === 'string' && /^[0-9][A-Za-z0-9.+_-]{0,63}$/.test(caps.version), 'invalid_service_version');
    Object.assign(report, { service_origin: cfg.server, service_version: caps.version, mode: 'team', protocol: 1,
        schema_version: data.schema_version, model_enabled: caps.model_enabled });
}
function authenticate() {
    const [cli, cliHash, arch, requestedServer, library, query, allowLan, reuse] = args;
    const server = origin(requestedServer);
    checkTransport(server, allowLan);
    check(library?.trim() && query?.trim() && [...query].length <= 2048, 'invalid_library_or_query');
    const home = path.join(privateDir, 'home');
    const cfg = { cli, cliHash, arch, server, library, query, home };
    fs.mkdirSync(home, { mode: 0o700 });
    if (reuse === 'yes') {
        // Take a private snapshot only with opt-in. Never replace the personal profile or contact its old origin.
        const source = profileIn(process.env.HOME);
        const info = fs.lstatSync(source, { throwIfNoEntry: false });
        check(info?.isFile() && !(info.mode & 0o077) && info.size <= 32768, 'existing_profile_unavailable');
        const saved = readJSON(source);
        check(origin(saved.url) === server, 'existing_profile_wrong_origin');
        const base = process.platform === 'darwin' ? 'Library/Application Support' : '.config';
        const directory = path.join(home, base, 'cueback-client');
        fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
        fs.writeFileSync(path.join(directory, 'profile.json'), JSON.stringify(saved), { flag: 'wx', mode: 0o600 });
    }
    stage = 'binary_sha256';
    check(hashFile(cli) === cliHash, 'cli_sha256_mismatch');
    report.cli_version = runCLI(cfg, '--version');
    if (reuse !== 'yes') {
        const login = ['login', '--url', server];
        if (allowLan === 'yes') login.push('--allow-insecure-lan');
        console.error(`请在 ${server} 的 CueBack token 隐藏提示下输入团队测试令牌。`);
        check(origin(runCLI(cfg, ...login).url) === server, 'wrong_login_origin');
    }
    status(cfg);
    saveJSON(settingsFile, cfg);
}
function matchingLibrary(libraries, selector) {
    check(Array.isArray(libraries), 'invalid_libraries');
    const byID = libraries.filter(lib => lib.id === selector);
    const choices = byID.length ? byID : libraries.filter(lib => lib.name === selector);
    check(choices.length > 0, 'library_not_authorized_or_missing');
    check(choices.length === 1, 'ambiguous_library_use_id');
    check(id(choices[0].id), 'invalid_library_id');
    return choices[0].id;
}
function id(value) {
    return typeof value === 'string' && /^[a-zA-Z0-9_-]{1,128}$/.test(value);
}
function times(hit) {
    const { play_start_ms, start_ms, end_ms, duration_ms } = hit;
    check([play_start_ms, start_ms, end_ms, duration_ms].every(Number.isSafeInteger) &&
        0 <= play_start_ms && play_start_ms <= start_ms && start_ms < end_ms && end_ms <= duration_ms, 'invalid_source_time');
    return { play_start_ms, start_ms, end_ms, duration_ms };
}
function verify() {
    check(isFile(settingsFile) && !isFile(receiptFile), 'missing_login_or_already_run');
    const cfg = readJSON(settingsFile);
    stage = 'binary_sha256';
    check(hashFile(cfg.cli) === cfg.cliHash, 'cli_sha256_mismatch');
    Object.assign(report, { checked_at: new Date().toISOString(), architecture: cfg.arch, cli_sha256: cfg.cliHash,
        cli_version: runCLI(cfg, '--version') });
    status(cfg);
    const library = matchingLibrary(runCLI(cfg, 'libraries').libraries, cfg.library);
    const { results } = runCLI(cfg, 'search', '--library', library, '--limit', '1', '--', cfg.query);
    check(Array.isArray(results), 'invalid_search_results');
    check(results.length > 0, 'empty_search');
    const hit = results[0];
    check(hit.library_id === library && id(hit.id) && id(hit.asset_id) && typeof hit.revision === 'string' && hit.revision.length > 0, 'invalid_search_identity');
    const range = times(hit);
    const { clip } = runCLI(cfg, 'clip', hit.id);
    check(clip?.id === hit.id && clip.library_id === library && clip.asset_id === hit.asset_id && clip.revision === hit.revision, 'clip_identity_or_revision_changed');
    times(clip);
    check(Object.keys(range).every(field => clip[field] === hit[field]), 'clip_time_changed');
    Object.assign(report, { library_id: library, clip_id: hit.id, asset_id: hit.asset_id,
        revision_sha256: createHash('sha256').update(hit.revision).digest('hex'), ...range,
        hit_offset_ms: hit.start_ms - hit.play_start_ms, expected_preview_ms: hit.end_ms - hit.play_start_ms });
    const ready = runCLI(cfg, 'prepare', hit.id, '--wait', '--timeout', '90');
    check(ready.id === hit.id && ready.state === 'ready', 'preview_not_ready');
    const media = path.join(privateDir, 'preview.mp4');
    const preview = runCLI(cfg, 'preview', hit.id, '--output', media);
    check(preview.id === hit.id && preview.path === media && isFile(media), 'wrong_preview_file');
    const bytes = fs.statSync(media).size;
    const sha256 = hashFile(media);
    check(bytes > 0 && preview.bytes === bytes && preview.sha256 === sha256, 'preview_receipt_mismatch');
    Object.assign(report, { prepare_state: 'ready', preview_bytes: bytes, preview_sha256: sha256 });
    stage = 'ffprobe';
    const probe = spawnSync('ffprobe', ['-v', 'error', '-protocol_whitelist', 'file', '-format_whitelist', 'mov',
        '-show_entries', 'format=duration', '-of', 'csv=p=0', media], { encoding: 'utf8', timeout: 15000 });
    if (probe.error?.code === 'ENOENT') {
        report.duration_check = 'ffprobe_unavailable';
    } else {
        check(probe.status === 0 && probe.stdout.trim(), 'ffprobe_failed');
        const duration = Math.round(Number(probe.stdout.trim()) * 1000);
        check(Number.isSafeInteger(duration) && duration > 0, 'invalid_preview_duration');
        report.measured_preview_ms = duration;
        check(Math.abs(duration - report.expected_preview_ms) <= 250, 'preview_duration_mismatch');
        report.duration_check = 'within_250_ms';
    }
    report.result = 'pass';
    saveJSON(receiptFile, report);
    console.log('CueBack CLI 验证通过。');
}
function finish() {
    const [, finalStage, launcherCode, dshCode] = args;
    let result = isFile(receiptFile) ? readJSON(receiptFile) : {};
    let exit = +launcherCode;
    if (result.result === 'fail') {
        exit = exit || result.error.exit || 1;
    } else if (!result.result || exit !== 0) {
        let code = 'stage_failed';
        if (finalStage === 'dsh') code = exit ? 'dsh_failed' : 'dsh_did_not_run_check';
        exit = exit || 1;
        result = { ...result, result: 'fail', error: { stage: finalStage, code, exit } };
    }
    if (dshCode !== '') result.dsh_exit = +dshCode;
    saveJSON(reportFile, result);
    if (result.error) console.error(`验收失败 ${JSON.stringify(result.error)}`);
    process.exitCode = exit;
}
try {
    if (action === 'auth') authenticate();
    else if (action === 'verify') verify();
    else if (action === 'finish') finish();
    else throw new CheckError('unknown_action', 2);
} catch (error) {
    const detail = error instanceof CheckError ? error.detail : { stage, code: 'local_error', exit: 1 };
    if ((action === 'auth' || action === 'verify') && !isFile(receiptFile)) saveJSON(receiptFile, { ...report, result: 'fail', error: detail });
    console.error(`CueBack 验证错误 ${JSON.stringify(detail)}`);
    process.exitCode = detail.exit;
}
