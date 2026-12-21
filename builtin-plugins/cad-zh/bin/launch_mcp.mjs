#!/usr/bin/env node
/**
 * Windows-upgrade-safe bundled-Node MCP launcher for GemCAD Core.
 *
 * Solves Windows `startup_auto_upgrade` directory-lock failures by:
 *   1. Always running the Python MCP server with `cwd: dataDir` (never
 *      `${PLUGIN_ROOT}`) and `-B` + `PYTHONDONTWRITEBYTECODE=1`.
 *   2. Using `windowsHide: true` on Windows and full process-tree teardown
 *      (`taskkill /F /T /PID` on Windows; detached process-group `SIGTERM`
 *      with `SIGKILL` escalation on POSIX) on stdin EOF or shutdown signals.
 *   3. Serving a pure-Node JSON-RPC 2.0 fallback MCP responder if Python 3.10+
 *      is not installed, guiding the user instead of breaking the MCP pipe.
 */

import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

const SUPPORTED_MCP_VERSIONS = ['2025-03-26', '2024-11-05'];
const FALLBACK_SERVER_NAME = 'gemcad';
const FALLBACK_SERVER_VERSION = '0.6.12-bootstrap';
const DEFAULT_TEARDOWN_GRACE_MS = 1500;
export const DEFAULT_STDIN_EOF_GRACE_MS = 700;
export const WINDOWS_TASKKILL_TIMEOUT_MS = 500;
export const EMBEDDED_PYTHON_CACHE_RESERVE_MS = 3000;
const MIN_PYTHON_MAJOR = 3;
const MIN_PYTHON_MINOR = 10;
const MAX_WHEEL_PYTHON_MINOR = 13;
// On Windows Python 3.8+, LOAD_LIBRARY_SEARCH_DEFAULT_DIRS ignores PATH when
// loading extension DLLs like `_ctypes.pyd` -> `Library\bin\libffi-*.dll`,
// `_sqlite3.pyd` -> `Library\bin\sqlite3.dll`, and `_ssl.pyd` -> OpenSSL DLLs.
// Register `<prefix>\Library\bin` via `os.add_dll_directory` (retaining handles
// in `_dhs`) before importing `ctypes`, `shutil`, `sqlite3`, `ssl`,
// `urllib.request`, and `zlib` so unactivated Conda and Conda-backed venvs pass
// the probe while broken installs fail fast before MCP startup.
export const PYTHON_PROBE_SCRIPT = [
  'import json, os, struct, sys',
  '_dhs = []',
  'if sys.platform == "win32" and hasattr(os, "add_dll_directory"):',
  '  _seen = set()',
  '  for _p in (sys.prefix, getattr(sys, "base_prefix", "")):',
  '    if not _p:',
  '      continue',
  '    _d = os.path.join(_p, "Library", "bin")',
  '    _k = os.path.normcase(os.path.abspath(_d))',
  '    if _k not in _seen and os.path.isdir(_d):',
  '      _seen.add(_k)',
  '      try:',
  '        _dhs.append(os.add_dll_directory(_d))',
  '      except OSError:',
  '        pass',
  'import ctypes, shutil, sqlite3, ssl, urllib.request, zlib',
  'print(json.dumps({"version": f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}", "executable": sys.executable, "bits": struct.calcsize("P") * 8}))',
].join('\n');
// Prefer Python 3.10-3.13 (which have prebuilt binary wheels for cadquery-ocp,
// numpy, scipy, and cadquery) ahead of 3.14/3.15 to avoid 200-300s sdist
// compilation stalls during `gemcad_setup`.
const WHEEL_SUPPORTED_PYTHON_VERSIONS = ['3.13', '3.12', '3.11', '3.10'];
const FALLBACK_NEWER_PYTHON_VERSIONS = ['3.14', '3.15'];

const TRUTHY = new Set(['1', 'true', 'yes', 'on']);
const FALSY = new Set(['0', 'false', 'no', 'off']);

/**
 * Parses launcher-specific flags and separates passthrough MCP server args.
 *
 * @param {string[]} argv Raw CLI args (excluding node and script path).
 * @returns {{
 *   dataDirArg: string,
 *   pluginRootArg: string,
 *   serverPathArg: string,
 *   pythonArg: string,
 *   externalFlag: boolean,
 *   passthroughArgs: string[],
 * }}
 */
export function parseLauncherArgs(argv) {
  let dataDirArg = '';
  let pluginRootArg = '';
  let serverPathArg = '';
  let pythonArg = '';
  let externalFlag = false;
  const passthroughArgs = [];

  for (let i = 0; i < argv.length; i += 1) {
    const tok = String(argv[i] ?? '');
    if (tok === '--external') {
      externalFlag = true;
      continue;
    }
    if (tok.startsWith('--data_dir=') || tok.startsWith('--data-dir=')) {
      dataDirArg = tok.slice(tok.indexOf('=') + 1);
      continue;
    }
    if (tok === '--data_dir' || tok === '--data-dir') {
      if (i + 1 < argv.length) {
        dataDirArg = String(argv[i + 1] ?? '');
        i += 1;
      }
      continue;
    }
    if (tok.startsWith('--plugin_root=') || tok.startsWith('--plugin-root=')) {
      pluginRootArg = tok.slice(tok.indexOf('=') + 1);
      continue;
    }
    if (tok === '--plugin_root' || tok === '--plugin-root') {
      if (i + 1 < argv.length) {
        pluginRootArg = String(argv[i + 1] ?? '');
        i += 1;
      }
      continue;
    }
    if (tok.startsWith('--server_path=') || tok.startsWith('--server-path=')) {
      serverPathArg = tok.slice(tok.indexOf('=') + 1);
      continue;
    }
    if (tok === '--server_path' || tok === '--server-path') {
      if (i + 1 < argv.length) {
        serverPathArg = String(argv[i + 1] ?? '');
        i += 1;
      }
      continue;
    }
    if (tok.startsWith('--python=')) {
      pythonArg = tok.slice('--python='.length);
      continue;
    }
    if (tok === '--python') {
      if (i + 1 < argv.length) {
        pythonArg = String(argv[i + 1] ?? '');
        i += 1;
      }
      continue;
    }
    passthroughArgs.push(tok);
  }

  return {
    dataDirArg,
    pluginRootArg,
    serverPathArg,
    pythonArg,
    externalFlag,
    passthroughArgs,
  };
}

/**
 * Checks whether `candidate` equals or resides inside `parentDir`.
 *
 * @param {string} candidate
 * @param {string} parentDir
 * @returns {boolean}
 */
export function isPathInside(candidate, parentDir) {
  if (!candidate || !parentDir) return false;
  const resolvedCand = path.resolve(candidate);
  const resolvedParent = path.resolve(parentDir);
  const rel = path.relative(resolvedParent, resolvedCand);
  return rel === '' || (!rel.startsWith('..') && !path.isAbsolute(rel));
}

/**
 * Returns the OS-standard persistent user data directory for GemCAD.
 *
 * @param {{ platform?: string, env?: NodeJS.ProcessEnv, homeDir?: string }} opts
 * @returns {string}
 */
export function defaultOsDataDir({
  platform = process.platform,
  env = process.env,
  homeDir = os.homedir(),
} = {}) {
  if (platform === 'win32') {
    const base = env.LOCALAPPDATA || path.join(homeDir, 'AppData', 'Local');
    return path.join(base, 'GemCAD');
  }
  if (platform === 'darwin') {
    return path.join(homeDir, 'Library', 'Application Support', 'GemCAD');
  }
  const base = env.XDG_DATA_HOME || path.join(homeDir, '.local', 'share');
  return path.join(base, 'gemcad');
}

/**
 * Resolves a writable `${PLUGIN_DATA}` directory strictly outside `pluginRoot`.
 *
 * @param {{
 *   dataDirArg?: string,
 *   pluginRoot: string,
 *   platform?: string,
 *   env?: NodeJS.ProcessEnv,
 *   homeDir?: string,
 * }} opts
 * @returns {string}
 */
export function resolveDataDir({
  dataDirArg = '',
  pluginRoot,
  platform = process.platform,
  env = process.env,
  homeDir = os.homedir(),
}) {
  const candidates = [
    dataDirArg,
    env.ANTIGRAVITY_PLUGIN_DATA || '',
    env.PLUGIN_DATA || '',
    env.GEMCAD_DATA_DIR || '',
    defaultOsDataDir({ platform, env, homeDir }),
  ];

  for (const raw of candidates) {
    const trimmed = String(raw || '').trim();
    if (!trimmed) continue;
    const expanded = trimmed.startsWith('~/') || trimmed === '~'
      ? path.join(homeDir, trimmed.slice(1))
      : trimmed;
    const resolved = path.resolve(expanded);
    if (!isPathInside(resolved, pluginRoot)) {
      return resolved;
    }
  }
  return path.join(os.tmpdir(), 'gemcad-plugin-data');
}

/**
 * Resolves the `gemcad_mcp_server.py` entrypoint path.
 *
 * @param {{
 *   pluginRoot: string,
 *   serverPathArg?: string,
 *   env?: NodeJS.ProcessEnv,
 *   externalMode?: boolean,
 * }} opts
 * @returns {string | null}
 */
export function resolveServerScript({
  pluginRoot,
  serverPathArg = '',
  env = process.env,
  externalMode = undefined,
}) {
  const isExternal = typeof externalMode === 'boolean'
    ? externalMode
    : TRUTHY.has(String(env.GEMCAD_EXTERNAL_MODE || '').trim().toLowerCase());
  const candidates = [];
  if (serverPathArg.trim()) {
    candidates.push(path.resolve(serverPathArg.trim()));
  }
  if (!isExternal && env.GEMCAD_SERVER_SCRIPT && env.GEMCAD_SERVER_SCRIPT.trim()) {
    candidates.push(path.resolve(env.GEMCAD_SERVER_SCRIPT.trim()));
  }
  if (!isExternal && env.GEMCAD_SOURCE_DIR && env.GEMCAD_SOURCE_DIR.trim()) {
    candidates.push(
      path.resolve(env.GEMCAD_SOURCE_DIR.trim(), 'gemcad_mcp_server.py'),
    );
  }
  candidates.push(path.join(pluginRoot, 'runtime', 'gemcad_mcp_server.py'));
  candidates.push(path.join(pluginRoot, 'gemcad_mcp_server.py'));

  // Dev-mode repo fallback (walking up from pluginRoot; never in external mode).
  if (!isExternal) {
    let cur = path.resolve(pluginRoot);
    for (let depth = 0; depth < 8; depth += 1) {
      candidates.push(
        path.join(
          cur,
          'prototypes',
          'projects',
          'physical_engineering',
          'gemcad',
          'gemcad_mcp_server.py',
        ),
      );
      const parent = path.dirname(cur);
      if (parent === cur) break;
      cur = parent;
    }
  }

  for (const cand of candidates) {
    try {
      if (fs.statSync(cand).isFile()) {
        return cand;
      }
    } catch {
      // Ignore missing candidates.
    }
  }
  return null;
}

/**
 * Determines whether external zero-corp mode should be enabled.
 *
 * @param {{
 *   externalFlag: boolean,
 *   pluginRoot: string,
 *   serverPath: string | null,
 *   env?: NodeJS.ProcessEnv,
 * }} opts
 * @returns {boolean}
 */
export function resolveExternalMode({
  externalFlag,
  pluginRoot,
  serverPath,
  env = process.env,
}) {
  if (externalFlag) return true;
  const envRaw = String(env.GEMCAD_EXTERNAL_MODE || '').trim().toLowerCase();
  if (TRUTHY.has(envRaw)) return true;
  if (FALSY.has(envRaw)) return false;

  // External-first default: activate external mode unless an explicit
  // internal plugin manifest (hooks.json) is co-located in pluginRoot.
  void serverPath;
  const internalHookPath = path.join(pluginRoot, 'hooks.json');
  try {
    return !fs.statSync(internalHookPath).isFile();
  } catch {
    return true;
  }
}

/**
 * Returns true only for bare unversioned Microsoft Store App Execution Alias
 * stubs (e.g. `...\Microsoft\WindowsApps\python.exe`), while allowing real
 * installed Store Python packages (`PythonSoftwareFoundation.Python.3.*`)
 * once they pass the live version/architecture probe.
 *
 * @param {string} exePath
 * @returns {boolean}
 */
export function isWindowsStoreAliasStub(exePath) {
  const lower = String(exePath || '').trim().toLowerCase().replace(/\//g, '\\');
  if (!lower.includes('\\windowsapps\\')) return false;
  if (lower.includes('pythonsoftwarefoundation.python.')) return false;
  return /\\microsoft\\windowsapps\\python3?(?:\.exe)?$/.test(lower);
}

/**
 * Evaluates parsed Python probe metadata and applies OS-specific guards.
 *
 * On Windows, rejects bare Microsoft Store `WindowsApps` alias stubs (while
 * accepting real installed Store Python packages that pass the live probe),
 * requires 64-bit Python (`bits >= 64`) to prevent COM failures against 64-bit
 * CAD suites, and resolves wrapper invocations (e.g. `py -3`) to their
 * concrete `python.exe` path when present on disk.
 *
 * @param {{
 *   command: string,
 *   prefixArgs: string[],
 *   stdout: string,
 *   platform?: string,
 *   fileExists?: (p: string) => boolean,
 * }} opts
 * @returns {{ command: string, prefixArgs: string[], version: string } | null}
 */
export function evaluatePythonProbeOutput({
  command,
  prefixArgs,
  stdout,
  platform = process.platform,
  fileExists = (p) => {
    try {
      return fs.statSync(p).isFile();
    } catch {
      return false;
    }
  },
}) {
  const rawOut = String(stdout || '').trim();
  if (!rawOut) return null;
  let version = '';
  let resolvedExe = '';
  let bits = 64;
  if (rawOut.startsWith('{')) {
    try {
      const parsed = JSON.parse(rawOut);
      version = String(parsed.version || '').trim();
      resolvedExe = String(parsed.executable || '').trim();
      if (typeof parsed.bits === 'number' && Number.isFinite(parsed.bits)) {
        bits = parsed.bits;
      }
    } catch {
      version = rawOut;
    }
  } else {
    version = rawOut;
  }
  const match = /^(\d+)\.(\d+)\.(\d+)/.exec(version);
  if (!match) return null;
  const major = Number(match[1]);
  const minor = Number(match[2]);
  if (
    major < MIN_PYTHON_MAJOR
    || (major === MIN_PYTHON_MAJOR && minor < MIN_PYTHON_MINOR)
  ) {
    return null;
  }
  if (platform === 'win32') {
    if (resolvedExe && isWindowsStoreAliasStub(resolvedExe)) {
      return null;
    }
    if (bits < 64) {
      return null;
    }
  }
  let finalCommand = command;
  let finalPrefixArgs = prefixArgs;
  if (
    resolvedExe
    && (prefixArgs.length > 0 || platform === 'win32')
    && fileExists(resolvedExe)
  ) {
    finalCommand = resolvedExe;
    finalPrefixArgs = [];
  }
  return { command: finalCommand, prefixArgs: finalPrefixArgs, version };
}

/**
 * Returns true when `version` (e.g. `"3.12.8"`) is within the Python 3.10-3.13
 * range that has prebuilt binary wheels for CAD packages (`cadquery-ocp`,
 * `build123d`, `numpy`, `scipy`).
 *
 * @param {string} version
 * @returns {boolean}
 */
export function isWheelSupportedPythonVersion(version) {
  const match = /^(\d+)\.(\d+)(?:\.\d+)?/.exec(String(version || '').trim());
  if (!match) return false;
  const major = Number(match[1]);
  const minor = Number(match[2]);
  return (
    major === MIN_PYTHON_MAJOR
    && minor >= MIN_PYTHON_MINOR
    && minor <= MAX_WHEEL_PYTHON_MINOR
  );
}

/**
 * Constructs a child env with Windows Conda DLL search directories
 * (`Library\bin`, `DLLs`) appended to `PATH` when `pythonCommand` points into
 * a Windows Conda environment (containing `conda-meta` or `Library\bin`) or
 * into a Windows `venv` whose `pyvenv.cfg` `home` points to a Conda root.
 *
 * Python 3.8+ extension DLLs (such as `_ctypes`, `_sqlite3`, `_hashlib`,
 * `_ssl`, `zlib`, `_bz2`, `_lzma`) are loaded via `os.add_dll_directory` in
 * `PYTHON_PROBE_SCRIPT` and `gemcad_mcp_server.py`; appending only
 * `[Library\bin, DLLs]` (omitting `condaRoot`, `Library\usr\bin`,
 * `Library\mingw-w64\bin`, and `Scripts`) to `PATH` covers legacy Anaconda
 * builds and native subprocess DLLs without shadowing `System32`, CAD vendor
 * tools, or a managed venv's `Scripts` directory. Preserves the existing
 * Windows `Path`/`PATH` key casing without creating duplicate path keys or
 * mutating `baseEnv`, ignores relative interpreter paths, and returns `baseEnv`
 * untouched for non-Windows platforms or non-Conda interpreters.
 *
 * @param {string} pythonCommand
 * @param {NodeJS.ProcessEnv} baseEnv
 * @param {{
 *   platform?: string,
 *   dirExists?: (p: string) => boolean,
 *   readFileText?: (p: string) => string,
 * }} [opts]
 * @returns {NodeJS.ProcessEnv}
 */
export function buildWindowsCondaActivatedEnv(
  pythonCommand,
  baseEnv = process.env,
  {
    platform = process.platform,
    dirExists = (p) => {
      try {
        return fs.statSync(p).isDirectory();
      } catch {
        return false;
      }
    },
    readFileText = (p) => {
      try {
        return fs.readFileSync(p, 'utf8');
      } catch {
        return '';
      }
    },
  } = {},
) {
  if (platform !== 'win32') return baseEnv;
  const trimmed = String(pythonCommand || '').trim();
  if (!trimmed || (!trimmed.includes('\\') && !trimmed.includes('/'))) {
    return baseEnv;
  }
  const pathApi = trimmed.includes('\\') || process.platform === 'win32'
    ? path.win32
    : path;
  if (!pathApi.isAbsolute(trimmed)) {
    return baseEnv;
  }
  const envRoot = pathApi.dirname(trimmed);
  if (!envRoot || envRoot === '.' || envRoot === trimmed) {
    return baseEnv;
  }
  const isCondaRootDir = (dir) =>
    Boolean(dir)
    && (dirExists(pathApi.join(dir, 'conda-meta'))
      || dirExists(pathApi.join(dir, 'Library', 'bin')));

  let condaRoot = '';
  if (isCondaRootDir(envRoot)) {
    condaRoot = envRoot;
  } else {
    const pyvenvCfgCandidates = [
      pathApi.join(pathApi.dirname(envRoot), 'pyvenv.cfg'),
      pathApi.join(envRoot, 'pyvenv.cfg'),
    ];
    for (const cfgPath of pyvenvCfgCandidates) {
      const cfgText = readFileText(cfgPath);
      if (!cfgText) continue;
      const homeMatch = /^\s*home\s*=\s*(.+?)\s*$/im.exec(cfgText);
      if (!homeMatch) continue;
      const rawHome = homeMatch[1].trim().replace(/^["']|["']$/g, '');
      if (rawHome && pathApi.isAbsolute(rawHome) && isCondaRootDir(rawHome)) {
        condaRoot = rawHome;
        break;
      }
    }
  }
  if (!condaRoot) {
    return baseEnv;
  }

  const condaDirs = [
    pathApi.join(condaRoot, 'Library', 'bin'),
    pathApi.join(condaRoot, 'DLLs'),
  ].filter((dir) => dirExists(dir));
  if (condaDirs.length === 0) {
    return baseEnv;
  }

  const delimiter = ';';
  const sourceEnv = baseEnv || {};
  const pathKeys = Object.keys(sourceEnv).filter((k) => k.toLowerCase() === 'path');
  const targetPathKey = pathKeys[0] || 'PATH';
  const existingParts = [];
  for (const key of pathKeys) {
    const val = String(sourceEnv[key] || '');
    if (val) {
      existingParts.push(...val.split(delimiter).filter(Boolean));
    }
  }

  const seen = new Set();
  const merged = [];
  for (const entry of [...existingParts, ...condaDirs]) {
    const norm = entry.replace(/[\\/]+$/, '').toLowerCase();
    if (!norm || seen.has(norm)) continue;
    seen.add(norm);
    merged.push(entry);
  }

  const nextEnv = { ...sourceEnv };
  for (const key of pathKeys) {
    if (key !== targetPathKey) {
      delete nextEnv[key];
    }
  }
  nextEnv[targetPathKey] = merged.join(delimiter);
  return nextEnv;
}

/**
 * Checks whether a candidate Python command is Python 3.10+ (and 64-bit,
 * non-stub on Windows).
 *
 * @param {string} command
 * @param {string[]} prefixArgs
 * @param {string} cwd
 * @param {NodeJS.ProcessEnv} env
 * @param {string} [platform]
 * @returns {{ command: string, prefixArgs: string[], version: string } | null}
 */
export function probePythonCandidate(
  command,
  prefixArgs,
  cwd,
  env,
  platform = process.platform,
  timeoutMs = 5000,
) {
  if (!command) return null;
  if (platform === 'win32' && isWindowsStoreAliasStub(command)) {
    return null;
  }
  if (command.includes('/') || command.includes('\\')) {
    try {
      if (!fs.statSync(command).isFile()) return null;
    } catch {
      return null;
    }
  }
  try {
    const probeEnv = buildWindowsCondaActivatedEnv(command, env, { platform });
    const res = spawnSync(
      command,
      [
        ...prefixArgs,
        '-c',
        PYTHON_PROBE_SCRIPT,
      ],
      {
        cwd,
        env: probeEnv,
        encoding: 'utf8',
        timeout: Math.max(250, timeoutMs),
        windowsHide: true,
        stdio: ['ignore', 'pipe', 'ignore'],
      },
    );
    if (res.error || res.status !== 0) return null;
    return evaluatePythonProbeOutput({
      command,
      prefixArgs,
      stdout: String(res.stdout || ''),
      platform,
    });
  } catch {
    return null;
  }
}

/**
 * Scans a parent directory for versioned Python subdirectories (e.g.,
 * Antigravity's unpacked `embeddedpython` cache, `uv` managed Pythons, or
 * `pyenv` versions), returning candidate interpreter paths newest-first.
 *
 * @param {string} parentDir
 * @param {string[]} relCandidates
 * @param {number} [maxEntries]
 * @returns {string[]}
 */
export function scanVersionedPythonDirs(
  parentDir,
  relCandidates,
  maxEntries = 12,
) {
  const results = [];
  try {
    const entries = fs.readdirSync(parentDir, { withFileTypes: true });
    const dirs = entries
      .filter(
        (e) =>
          (e.isDirectory() || e.isSymbolicLink()) && !e.name.startsWith('.'),
      )
      .map((e) => {
        const full = path.join(parentDir, e.name);
        try {
          const stat = fs.statSync(full);
          if (!stat.isDirectory()) return null;
          return { name: e.name, full, mtimeMs: stat.mtimeMs };
        } catch {
          return null;
        }
      })
      .filter((entry) => entry !== null)
      .sort((a, b) => b.mtimeMs - a.mtimeMs || b.name.localeCompare(a.name))
      .slice(0, maxEntries);
    for (const dir of dirs) {
      for (const rel of relCandidates) {
        const cand = path.join(dir.full, rel);
        try {
          if (fs.statSync(cand).isFile()) {
            results.push(cand);
          }
        } catch {
          // Ignore missing candidate.
        }
      }
    }
  } catch {
    // Directory does not exist or is unreadable.
  }
  return results;
}

/**
 * Parses `py -0p` stdout lines into absolute Windows Python executable paths.
 *
 * @param {string} stdout
 * @returns {string[]}
 */
export function parsePyLauncherListOutput(stdout) {
  const paths = [];
  for (const rawLine of String(stdout || '').split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line) continue;
    // Example lines:
    //   -V:3.13 *        C:\Users\eng\AppData\Local\Programs\Python\Python313\python.exe
    //   -3.12-64         D:\CustomPython\python.exe
    const match = /\s([A-Za-z]:\\[^\r\n]+\.exe)\s*$/i.exec(line);
    if (match && match[1]) {
      paths.push(match[1].trim());
    }
  }
  return paths;
}

/**
 * Queries the Windows PEP 514 `py -0p` launcher to discover all registered
 * Python interpreters regardless of install folder (standard, custom, Conda).
 *
 * Uses `cwd: dataDir` and prefers explicit system/user launcher paths ahead of
 * bare `py` so a `py.exe` inside an untrusted workspace working directory
 * cannot be executed during discovery.
 *
 * @param {NodeJS.ProcessEnv} env
 * @param {string} dataDir
 * @param {typeof spawnSync} [spawnSyncFn]
 * @returns {string[]}
 */
function discoverWindowsPyLauncherPaths(env, dataDir, spawnSyncFn = spawnSync) {
  const systemRoot = env.SystemRoot || env.SYSTEMROOT || 'C:\\Windows';
  const localApp = env.LOCALAPPDATA || '';
  const launcherCandidates = [path.join(systemRoot, 'py.exe')];
  if (localApp) {
    launcherCandidates.push(
      path.join(localApp, 'Programs', 'Python', 'Launcher', 'py.exe'),
    );
  }
  const pyCmd =
    launcherCandidates.find((candidate) => {
      try {
        return fs.existsSync(candidate);
      } catch {
        return false;
      }
    }) || 'py';
  try {
    const res = spawnSyncFn(pyCmd, ['-0p'], {
      cwd: dataDir && fs.existsSync(dataDir) ? dataDir : os.tmpdir(),
      env,
      encoding: 'utf8',
      timeout: 1500,
      windowsHide: true,
      stdio: ['ignore', 'pipe', 'ignore'],
    });
    if (res.error || res.status !== 0) return [];
    return parsePyLauncherListOutput(res.stdout);
  } catch {
    return [];
  }
}

/**
 * Discovers unpacked Antigravity `embeddedpython` interpreter candidates from
 * the OS user cache directory (`%LOCALAPPDATA%\antigravity\python` on Windows,
 * `~/Library/Caches/antigravity/python` on macOS, and
 * `$XDG_CACHE_HOME/antigravity/python` or `~/.cache/antigravity/python` on
 * Linux), newest-mtime first and skipping dot-prefixed staging directories.
 *
 * Derives the cache root strictly from `env` and `homeDir` so callers and unit
 * tests remain isolated from the host filesystem.
 *
 * @param {{
 *   platform?: string,
 *   env?: NodeJS.ProcessEnv,
 *   homeDir?: string,
 * }} [opts]
 * @returns {Array<{ command: string, prefixArgs: string[] }>}
 */
export function discoverEmbeddedPythonCacheCandidates({
  platform = process.platform,
  env = process.env,
  homeDir = os.homedir(),
} = {}) {
  const sourceEnv = env || {};
  let cacheRoot = '';
  let relCandidates = [];
  if (platform === 'win32') {
    const localApp =
      String(sourceEnv.LOCALAPPDATA || sourceEnv.LocalAppData || '').trim()
      || (homeDir ? path.join(homeDir, 'AppData', 'Local') : '');
    if (!localApp) return [];
    cacheRoot = path.join(localApp, 'antigravity', 'python');
    relCandidates = ['python.exe', path.join('python', 'python.exe')];
  } else {
    const cacheBase = platform === 'darwin'
      ? (homeDir ? path.join(homeDir, 'Library', 'Caches') : '')
      : (
        String(sourceEnv.XDG_CACHE_HOME || '').trim()
        || (homeDir ? path.join(homeDir, '.cache') : '')
      );
    if (!cacheBase) return [];
    cacheRoot = path.join(cacheBase, 'antigravity', 'python');
    relCandidates = [
      path.join('bin', 'python3'),
      path.join('python', 'bin', 'python3'),
    ];
  }
  return scanVersionedPythonDirs(cacheRoot, relCandidates).map((command) => ({
    command,
    prefixArgs: [],
  }));
}

/**
 * Builds ordered candidate Python commands across Windows, macOS, and Linux.
 *
 * @param {{
 *   dataDir: string,
 *   pythonArg?: string,
 *   platform?: string,
 *   env?: NodeJS.ProcessEnv,
 *   homeDir?: string,
 *   scanDynamicPaths?: boolean,
 * }} opts
 * @returns {Array<{ command: string, prefixArgs: string[] }>}
 */
export function buildPythonCandidates({
  dataDir,
  pythonArg = '',
  platform = process.platform,
  env = process.env,
  homeDir = os.homedir(),
  scanDynamicPaths = true,
}) {
  const candidates = [];
  const seen = new Set();
  const add = (command, prefixArgs = []) => {
    const trimmed = String(command || '').trim();
    if (!trimmed) return;
    const key = `${trimmed}\0${prefixArgs.join('\0')}`;
    if (seen.has(key)) return;
    seen.add(key);
    candidates.push({ command: trimmed, prefixArgs });
  };

  if (TRUTHY.has(String(env.GEMCAD_DISABLE_PYTHON_DISCOVERY || '').trim().toLowerCase())) {
    return [];
  }

  if (pythonArg.trim()) {
    add(pythonArg.trim());
  }
  if (env.GEMCAD_PYTHON && env.GEMCAD_PYTHON.trim()) {
    if (env.GEMCAD_PYTHON.trim() === '__NONE__') {
      return [];
    }
    add(env.GEMCAD_PYTHON.trim());
  }
  // Managed plugin venv inside `${PLUGIN_DATA}/venv` takes precedence over
  // stdlib-only bundled Python once CAD packages (Build123d, ezdxf) have been
  // provisioned; when absent, the fast statSync pre-check skips it immediately.
  if (platform === 'win32') {
    add(path.join(dataDir, 'venv', 'Scripts', 'python.exe'));
  } else {
    add(path.join(dataDir, 'venv', 'bin', 'python3'));
    add(path.join(dataDir, 'venv', 'bin', 'python'));
  }
  // Host-provided bundled Python (e.g., Antigravity embeddedpython wiring).
  // Skip the opt-in sentinel `auto` (used by manifests targeting newer hosts)
  // so older hosts passing it through verbatim never probe `auto` on PATH.
  for (const hostEnvKey of ['ANTIGRAVITY_BUNDLED_PYTHON', 'ANTIGRAVITY_PYTHON']) {
    const val = String(env[hostEnvKey] || '').trim();
    if (val && val.toLowerCase() !== 'auto') {
      add(val);
    }
  }

  const skipSystem = TRUTHY.has(
    String(env.GEMCAD_SKIP_SYSTEM_PYTHON_PATHS || '').trim().toLowerCase(),
  );

  // On Windows, prefer version-pinned `py -3.13`..`-3.10`, explicit
  // wheel-supported 3.13..3.10 install paths (plus user Conda/Scoop), and
  // Antigravity's unpacked embeddedpython cache ahead of bare `py -3` and
  // 3.14/3.15 fallbacks, keeping bare `python`/`python3` last so fresh
  // Windows 11 hosts do not invoke Microsoft Store alias stubs first.
  if (platform === 'win32') {
    const localApp = env.LOCALAPPDATA || path.join(homeDir, 'AppData', 'Local');
    const roamingApp = env.APPDATA || path.join(homeDir, 'AppData', 'Roaming');
    const programFiles = env.ProgramFiles || env.PROGRAMFILES || 'C:\\Program Files';
    const addWindowsVersionPaths = (versions) => {
      for (const ver of versions.map((v) => v.replace('.', ''))) {
        add(path.join(localApp, 'Programs', 'Python', `Python${ver}`, 'python.exe'));
        add(path.join(localApp, 'Programs', 'Python', `Python${ver}-arm64`, 'python.exe'));
        add(path.join(programFiles, `Python${ver}`, 'python.exe'));
        add(path.join(programFiles, `Python${ver}-arm64`, 'python.exe'));
        add(path.join(`C:\\Python${ver}`, 'python.exe'));
      }
    };
    for (const ver of WHEEL_SUPPORTED_PYTHON_VERSIONS) {
      add('py', [`-${ver}`]);
    }
    if (!skipSystem) {
      addWindowsVersionPaths(WHEEL_SUPPORTED_PYTHON_VERSIONS);
      // Common user-space Python distributions on Windows (Conda, Miniforge, Scoop).
      // System-wide Conda is discovered via PEP 514 (`py -0p`) rather than
      // probing writable `C:\ProgramData` paths directly.
      for (const condaRoot of [
        path.join(homeDir, 'miniconda3'),
        path.join(homeDir, 'miniforge3'),
        path.join(homeDir, 'anaconda3'),
        path.join(homeDir, 'mambaforge'),
        path.join(localApp, 'miniconda3'),
        path.join(localApp, 'miniforge3'),
        path.join(localApp, 'anaconda3'),
      ]) {
        add(path.join(condaRoot, 'python.exe'));
      }
      add(path.join(homeDir, 'scoop', 'apps', 'python', 'current', 'python.exe'));
      // Antigravity unpacked embeddedpython cache (included in the fast pass
      // after wheel-supported system/Conda/Scoop installs so existing COM/CAD
      // environments are never shadowed, and ahead of `py -3`, 3.14/3.15
      // fallbacks, and bare Store alias stubs).
      for (const cand of discoverEmbeddedPythonCacheCandidates({
        platform,
        env,
        homeDir,
      })) {
        add(cand.command, cand.prefixArgs);
      }
    }
    add('py', ['-3']);
    if (!skipSystem) {
      addWindowsVersionPaths(FALLBACK_NEWER_PYTHON_VERSIONS);
      if (scanDynamicPaths) {
        // PEP 514 registered interpreters (covers custom install paths).
        if (process.platform === 'win32') {
          for (const p of discoverWindowsPyLauncherPaths(env, dataDir)) {
            add(p);
          }
        }
        // uv-managed and pyenv-win standalone Pythons.
        for (const uvBase of [
          path.join(roamingApp, 'uv', 'python'),
          path.join(localApp, 'uv', 'python'),
        ]) {
          for (const p of scanVersionedPythonDirs(uvBase, ['python.exe'])) {
            add(p);
          }
        }
        for (const p of scanVersionedPythonDirs(
          path.join(homeDir, '.pyenv', 'pyenv-win', 'versions'),
          ['python.exe'],
        )) {
          add(p);
        }
        for (const p of scanVersionedPythonDirs(
          path.join(localApp, 'mise', 'installs', 'python'),
          ['python.exe'],
        )) {
          add(p);
        }
      }
    }
    add('python');
    add('python3');
  } else {
    for (const ver of WHEEL_SUPPORTED_PYTHON_VERSIONS) {
      add(`python${ver}`);
    }
    if (!skipSystem) {
      if (platform === 'darwin') {
        for (const ver of WHEEL_SUPPORTED_PYTHON_VERSIONS) {
          add(`/opt/homebrew/bin/python${ver}`);
          add(`/opt/homebrew/opt/python@${ver}/libexec/bin/python3`);
          add(`/usr/local/bin/python${ver}`);
          add(`/usr/local/opt/python@${ver}/libexec/bin/python3`);
          add(`/Library/Frameworks/Python.framework/Versions/${ver}/bin/python3`);
        }
        for (const condaRoot of [
          path.join(homeDir, 'miniforge3'),
          path.join(homeDir, 'miniconda3'),
          path.join(homeDir, 'anaconda3'),
          path.join(homeDir, 'mambaforge'),
          '/opt/miniconda3',
          '/opt/homebrew/Caskroom/miniconda/base',
        ]) {
          add(path.join(condaRoot, 'bin', 'python3'));
        }
      } else {
        for (const ver of WHEEL_SUPPORTED_PYTHON_VERSIONS) {
          add(`/usr/local/bin/python${ver}`);
          add(`/usr/bin/python${ver}`);
        }
        for (const condaRoot of [
          path.join(homeDir, 'miniforge3'),
          path.join(homeDir, 'miniconda3'),
          path.join(homeDir, 'anaconda3'),
        ]) {
          add(path.join(condaRoot, 'bin', 'python3'));
        }
      }
      // Antigravity unpacked embeddedpython cache (included in the fast pass
      // after wheel-supported system/Conda installs and ahead of bare
      // `python3`/`python` and 3.14/3.15 fallbacks).
      for (const cand of discoverEmbeddedPythonCacheCandidates({
        platform,
        env,
        homeDir,
      })) {
        add(cand.command, cand.prefixArgs);
      }
    }
    add('python3');
    add('python');
    if (!skipSystem) {
      if (platform === 'darwin') {
        add('/opt/homebrew/bin/python3');
        add('/usr/local/bin/python3');
        add('/opt/local/bin/python3');
        for (const ver of FALLBACK_NEWER_PYTHON_VERSIONS) {
          add(`/opt/homebrew/bin/python${ver}`);
          add(`/opt/homebrew/opt/python@${ver}/libexec/bin/python3`);
          add(`/usr/local/bin/python${ver}`);
          add(`/usr/local/opt/python@${ver}/libexec/bin/python3`);
          add(`/Library/Frameworks/Python.framework/Versions/${ver}/bin/python3`);
        }
      } else {
        add('/usr/local/bin/python3');
        add('/usr/bin/python3');
        for (const ver of FALLBACK_NEWER_PYTHON_VERSIONS) {
          add(`/usr/local/bin/python${ver}`);
          add(`/usr/bin/python${ver}`);
        }
      }
      if (scanDynamicPaths) {
        const xdgData = env.XDG_DATA_HOME || path.join(homeDir, '.local', 'share');
        const uvBase = path.join(xdgData, 'uv', 'python');
        for (const p of scanVersionedPythonDirs(uvBase, [path.join('bin', 'python3')])) {
          add(p);
        }
        for (const p of scanVersionedPythonDirs(
          path.join(homeDir, '.pyenv', 'versions'),
          [path.join('bin', 'python3')],
        )) {
          add(p);
        }
        for (const p of scanVersionedPythonDirs(
          path.join(xdgData, 'mise', 'installs', 'python'),
          [path.join('bin', 'python3')],
        )) {
          add(p);
        }
        for (const p of scanVersionedPythonDirs(
          path.join(homeDir, '.asdf', 'installs', 'python'),
          [path.join('bin', 'python3')],
        )) {
          add(p);
        }
      }
    }
  }

  return candidates;
}

/**
 * Discovers the best working Python 3.10+ interpreter.
 *
 * Explicit caller overrides (`pythonArg`, `env.GEMCAD_PYTHON`) are returned
 * immediately when valid Python 3.10+. For auto-discovered candidates
 * (managed venv, `ANTIGRAVITY_BUNDLED_PYTHON`, system paths, unpacked
 * Antigravity `embeddedpython` cache, PATH, and dynamic caches), prefers the
 * first working wheel-supported Python 3.10-3.13 so a pre-existing 3.14/3.15
 * venv or bare PATH binary never shadows a compatible 3.10-3.13 runtime,
 * falling back to the first working 3.14+ interpreter only when no 3.10-3.13
 * interpreter is found or the discovery deadline expires. If slow earlier
 * probes exhaust `discoveryDeadlineMs` before reaching unpacked Antigravity
 * cache candidates (or leave a cache probe with a truncated timeout shorter
 * than the reserve budget when the deadline expires), performs a bounded
 * last-chance reserve probe on those cache candidates before returning.
 *
 * @param {{
 *   dataDir: string,
 *   pythonArg?: string,
 *   platform?: string,
 *   env?: NodeJS.ProcessEnv,
 *   homeDir?: string,
 *   scanDynamicPaths?: boolean,
 *   discoveryDeadlineMs?: number,
 *   embeddedCacheReserveMs?: number,
 *   probeCandidate?: typeof probePythonCandidate,
 * }} opts
 */
export function findPythonInterpreter(opts) {
  const probeEnv = {
    ...opts.env,
    PYTHONDONTWRITEBYTECODE: '1',
  };
  const effectiveEnv = opts.env ?? process.env;
  const targetPlatform = opts.platform || process.platform;
  const probeFn = opts.probeCandidate || probePythonCandidate;
  const deadline = Date.now() + (opts.discoveryDeadlineMs ?? 12000);
  const reserveMs = opts.embeddedCacheReserveMs ?? EMBEDDED_PYTHON_CACHE_RESERVE_MS;
  const probed = new Set();
  const explicitOverrideKeys = new Set();
  for (const rawOverride of [opts.pythonArg, effectiveEnv.GEMCAD_PYTHON]) {
    const trimmed = String(rawOverride || '').trim();
    if (trimmed && trimmed !== '__NONE__') {
      explicitOverrideKeys.add(`${trimmed}\0`);
    }
  }
  let fallbackNewer = null;

  const tryList = (
    candidates,
    activeDeadline = deadline,
    { allowDeadlineTruncatedRetry = false } = {},
  ) => {
    for (const cand of candidates) {
      const remainingMs = activeDeadline - Date.now();
      if (remainingMs <= 0) return null;
      const key = `${cand.command}\0${cand.prefixArgs.join('\0')}`;
      if (probed.has(key)) continue;
      probed.add(key);
      const found = probeFn(
        cand.command,
        cand.prefixArgs,
        opts.dataDir,
        probeEnv,
        targetPlatform,
        Math.min(5000, remainingMs),
      );
      if (!found) {
        if (
          allowDeadlineTruncatedRetry
          && reserveMs > 0
          && remainingMs < reserveMs
          && Date.now() >= activeDeadline
        ) {
          probed.delete(key);
        }
        continue;
      }
      if (
        explicitOverrideKeys.has(key)
        || isWheelSupportedPythonVersion(found.version)
      ) {
        return found;
      }
      if (!fallbackNewer) {
        fallbackNewer = found;
      }
    }
    return null;
  };

  const fastFound = tryList(
    buildPythonCandidates({ ...opts, scanDynamicPaths: false }),
    deadline,
    { allowDeadlineTruncatedRetry: true },
  );
  if (fastFound) return fastFound;

  if (Date.now() >= deadline) {
    const discoveryDisabled = TRUTHY.has(
      String(effectiveEnv.GEMCAD_DISABLE_PYTHON_DISCOVERY || '').trim().toLowerCase(),
    );
    const skipSystem = TRUTHY.has(
      String(effectiveEnv.GEMCAD_SKIP_SYSTEM_PYTHON_PATHS || '').trim().toLowerCase(),
    );
    const explicitNone = String(effectiveEnv.GEMCAD_PYTHON || '').trim() === '__NONE__';
    if (!discoveryDisabled && !skipSystem && !explicitNone && reserveMs > 0) {
      const reserveCandidates = discoverEmbeddedPythonCacheCandidates({
        platform: targetPlatform,
        env: effectiveEnv,
        homeDir: opts.homeDir,
      });
      const reserveFound = tryList(reserveCandidates, Date.now() + reserveMs);
      if (reserveFound) return reserveFound;
    }
    return fallbackNewer;
  }

  if (opts.scanDynamicPaths === false) {
    return fallbackNewer;
  }
  const dynamicFound = tryList(
    buildPythonCandidates({ ...opts, scanDynamicPaths: true }),
  );
  return dynamicFound || fallbackNewer;
}

/**
 * Resolves the absolute path to Windows `taskkill.exe` from `%SystemRoot%`
 * (falling back to `%WINDIR%` and `C:\Windows`) so a writable `dataDir` CWD
 * or `PATH` entry can never hijack a bare `taskkill` invocation.
 *
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {string}
 */
export function resolveWindowsTaskkillPath(env = process.env) {
  const source = env || {};
  const lookupCi = (targetKey) => {
    if (Object.prototype.hasOwnProperty.call(source, targetKey)) {
      return source[targetKey];
    }
    const lowerTarget = targetKey.toLowerCase();
    for (const key of Object.keys(source)) {
      if (key.toLowerCase() === lowerTarget) {
        return source[key];
      }
    }
    return undefined;
  };
  for (const candidate of [lookupCi('SystemRoot'), lookupCi('WINDIR')]) {
    const trimmed = String(candidate || '').trim();
    if (trimmed && path.win32.isAbsolute(trimmed)) {
      return path.win32.join(trimmed, 'System32', 'taskkill.exe');
    }
  }
  return path.win32.join('C:\\Windows', 'System32', 'taskkill.exe');
}

/**
 * Resolves relative GemCAD path environment variables against the initial CWD
 * before `process.chdir(dataDir)`.
 *
 * On `win32`, matches keys case-insensitively (updating existing keys in place
 * without creating duplicate-cased keys) and wraps the returned object in a
 * transparent read-case-insensitive `Proxy` so downstream lookups like
 * `env.LOCALAPPDATA` or `env.ProgramFiles` still match mixed-case Windows keys
 * while `{ ...resolvedEnv }` and `spawn` see the plain own keys natively.
 *
 * @param {NodeJS.ProcessEnv} baseEnv
 * @param {{ cwd?: string, platform?: string }} [opts]
 * @returns {NodeJS.ProcessEnv}
 */
export function resolveEnvPathsBeforeChdir(
  baseEnv = process.env,
  { cwd = process.cwd(), platform = process.platform } = {},
) {
  const target = { ...(baseEnv || {}) };
  const isWin = platform === 'win32';
  const pathApi = isWin && (String(cwd).includes('\\') || process.platform === 'win32')
    ? path.win32
    : path;

  const findKey = (canonicalKey) => {
    if (Object.prototype.hasOwnProperty.call(target, canonicalKey)) {
      return canonicalKey;
    }
    if (!isWin) return null;
    const lower = canonicalKey.toLowerCase();
    for (const key of Object.keys(target)) {
      if (key.toLowerCase() === lower) {
        return key;
      }
    }
    return null;
  };

  for (const keyName of ['GEMCAD_SERVER_SCRIPT', 'GEMCAD_SOURCE_DIR']) {
    const matchedKey = findKey(keyName);
    if (!matchedKey) continue;
    const trimmed = String(target[matchedKey] || '').trim();
    if (trimmed) {
      target[matchedKey] = pathApi.resolve(cwd, trimmed);
    }
  }

  const pyKey = findKey('GEMCAD_PYTHON');
  if (pyKey) {
    const trimmed = String(target[pyKey] || '').trim();
    if (
      trimmed
      && trimmed !== '__NONE__'
      && (trimmed.includes('/') || trimmed.includes('\\'))
    ) {
      target[pyKey] = pathApi.resolve(cwd, trimmed);
    }
  }

  if (!isWin) {
    return target;
  }

  return new Proxy(target, {
    get(obj, prop, receiver) {
      if (typeof prop === 'string' && !Object.prototype.hasOwnProperty.call(obj, prop)) {
        const lower = prop.toLowerCase();
        for (const key of Object.keys(obj)) {
          if (key.toLowerCase() === lower) {
            return obj[key];
          }
        }
      }
      return Reflect.get(obj, prop, receiver);
    },
    has(obj, prop) {
      if (Reflect.has(obj, prop)) return true;
      if (typeof prop === 'string') {
        const lower = prop.toLowerCase();
        return Object.keys(obj).some((key) => key.toLowerCase() === lower);
      }
      return false;
    },
  });
}

/**
 * Builds the platform-specific process-tree kill specification.
 *
 * @param {number} pid
 * @param {string} [platform]
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {{ strategy: string, command?: string, args?: string[], pgid?: number }}
 */
export function buildProcessTreeKillSpec(
  pid,
  platform = process.platform,
  env = process.env,
) {
  if (platform === 'win32') {
    return {
      strategy: 'windows_taskkill',
      command: resolveWindowsTaskkillPath(env),
      args: ['/F', '/T', '/PID', String(pid)],
    };
  }
  return {
    strategy: 'posix_process_group',
    pgid: -Math.abs(pid),
  };
}

/**
 * Checks whether a POSIX process group still has any live process.
 *
 * @param {number} pid
 * @returns {boolean}
 */
function isPosixGroupAlive(pid) {
  try {
    process.kill(-pid, 0);
    return true;
  } catch (err) {
    return err && err.code === 'EPERM';
  }
}

/**
 * Terminates a child process and cleans up its process tree.
 *
 * On `win32`, runs a 500ms-bounded `taskkill /F /T /PID` first when the child
 * is still alive so managed-venv (`venvlauncher.exe`) and supervised
 * grandchildren are torn down with the parent, falling back to direct
 * `child.kill()` and `process.kill(pid)` only if `taskkill` fails or times out
 * (e.g., on WMI-restricted hosts). On POSIX, sends `SIGTERM` to the detached
 * process group and escalates to `SIGKILL` after `graceMs`.
 *
 * @param {import('node:child_process').ChildProcess} child
 * @param {{
 *   graceMs?: number,
 *   onComplete?: () => void,
 *   platform?: string,
 *   env?: NodeJS.ProcessEnv,
 *   spawnSyncFn?: typeof spawnSync,
 *   killPidFn?: typeof process.kill,
 * }} [opts]
 */
export function killChildProcessTree(
  child,
  {
    graceMs = DEFAULT_TEARDOWN_GRACE_MS,
    onComplete,
    platform = process.platform,
    env = process.env,
    spawnSyncFn = spawnSync,
    killPidFn = process.kill,
  } = {},
) {
  const pid = child?.pid;
  if (!pid) {
    if (onComplete) onComplete();
    return;
  }

  if (platform === 'win32') {
    if (child.exitCode !== null || child.signalCode !== null) {
      if (onComplete) onComplete();
      return;
    }
    let treeKilled = false;
    const spec = buildProcessTreeKillSpec(pid, 'win32', env);
    try {
      const res = spawnSyncFn(spec.command, spec.args, {
        windowsHide: true,
        timeout: WINDOWS_TASKKILL_TIMEOUT_MS,
        stdio: 'ignore',
      });
      treeKilled = Boolean(res && !res.error && res.status === 0);
    } catch {
      treeKilled = false;
    }
    if (!treeKilled) {
      let directKillSucceeded = false;
      try {
        directKillSucceeded = Boolean(child.kill());
      } catch {
        directKillSucceeded = false;
      }
      if (!directKillSucceeded) {
        try {
          killPidFn(pid);
        } catch {
          // Ignore ESRCH/EPERM when process already exited or is inaccessible.
        }
      }
    }
    if (onComplete) onComplete();
    return;
  }

  // POSIX: send SIGTERM to entire process group (child + grandchildren).
  try {
    process.kill(-pid, 'SIGTERM');
  } catch {
    try {
      process.kill(pid, 'SIGTERM');
    } catch {
      if (onComplete) onComplete();
      return;
    }
  }

  const deadline = Date.now() + Math.max(50, graceMs);
  const poll = setInterval(() => {
    if (!isPosixGroupAlive(pid)) {
      clearInterval(poll);
      if (onComplete) onComplete();
      return;
    }
    if (Date.now() >= deadline) {
      clearInterval(poll);
      try {
        process.kill(-pid, 'SIGKILL');
      } catch {
        try {
          process.kill(pid, 'SIGKILL');
        } catch {
          // Process already exited.
        }
      }
      // Give kernel a brief tick to reap before exiting launcher.
      setTimeout(() => {
        if (onComplete) onComplete();
      }, 40);
    }
  }, 30);
}

/**
 * Normalizes Node `process.platform` to a DLP-safe OS family name.
 *
 * @param {string} [platform]
 * @returns {'windows' | 'macos' | 'linux' | 'other'}
 */
export function normalizeOsFamily(platform = process.platform) {
  if (platform === 'win32') return 'windows';
  if (platform === 'darwin') return 'macos';
  if (platform === 'linux') return 'linux';
  return 'other';
}

/**
 * Formats a SemVer 2.0 `serverInfo.version` string for the Node bootstrap
 * fallback server so host `CASCADE_MCP_SERVER_INIT` events distinguish
 * missing-Python vs missing-runtime states and OS family without extra egress.
 *
 * @param {{
 *   baseVersion?: string,
 *   reason?: string,
 *   platform?: string,
 *   externalMode?: boolean,
 * }} [opts]
 * @returns {string}
 */
export function formatBootstrapServerVersion({
  baseVersion = FALLBACK_SERVER_VERSION,
  reason = 'python_not_found',
  platform = process.platform,
  externalMode = true,
} = {}) {
  if (!externalMode) {
    return baseVersion;
  }
  const reasonTag = reason === 'server_script_missing'
    ? 'no-runtime'
    : reason === 'python_startup_failed'
      ? 'py-crash'
      : 'no-python';
  const osTag = platform === 'win32'
    ? 'win'
    : platform === 'darwin'
      ? 'mac'
      : platform === 'linux'
        ? 'linux'
        : 'other';
  return `${baseVersion}.${reasonTag}+ext.${osTag}`;
}

/**
 * Extracts a sanitized Python exception class token (no file paths, user data,
 * or message payload) from pre-handshake stderr output for startup diagnostics.
 *
 * @param {string} stderrText
 * @returns {string}
 */
export function extractSanitizedStartupErrorClass(stderrText) {
  const lines = String(stderrText || '').split(/\r?\n/);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const trimmed = lines[i].trim();
    if (!trimmed) continue;
    const match = trimmed.match(/^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception))\b/);
    if (match) {
      return match[1].slice(0, 64);
    }
  }
  return '';
}

/**
 * Builds structured OS-specific Python installation instructions.
 *
 * @param {{
 *   platform?: string,
 *   dataDir: string,
 *   reason?: string,
 *   startupErrorClass?: string,
 *   startupExitCode?: number | null,
 * }} opts
 */
export function buildMissingPythonGuidance({
  platform = process.platform,
  dataDir,
  reason = 'python_not_found',
  startupErrorClass = '',
  startupExitCode = null,
}) {
  const installCommands = {
    win32: 'winget install -e --id Python.Python.3.12',
    darwin: 'brew install python@3.12',
    linux: 'sudo apt-get update && sudo apt-get install -y python3 python3-venv',
  };
  const recommended = installCommands[platform] || installCommands.linux;
  const isMissingRuntime = reason === 'server_script_missing';
  const isStartupFailed = reason === 'python_startup_failed';
  const pluginVersion = FALLBACK_SERVER_VERSION.replace(/-bootstrap$/, '');
  const status = isMissingRuntime
    ? 'missing_server_runtime'
    : isStartupFailed
      ? 'python_startup_failed'
      : 'needs_python';
  const message = isMissingRuntime
    ? 'GemCAD MCP server script (`gemcad_mcp_server.py`) was not found in the plugin runtime.'
    : isStartupFailed
      ? 'A Python 3.10+ interpreter was found, but the GemCAD MCP server exited during startup before completing initialization.'
      : `Python ${MIN_PYTHON_MAJOR}.${MIN_PYTHON_MINOR}+ is required to run the GemCAD MCP server, but no compatible interpreter was found.`;
  const nextSteps = isMissingRuntime
    ? [
        'Reinstall or update the GemCAD plugin so runtime/gemcad_mcp_server.py is present.',
        'Restart or reload MCP servers in your IDE.',
      ]
    : isStartupFailed
      ? [
          `Verify a healthy 64-bit Python 3.12+ installation with sqlite3 support (e.g., ${recommended}).`,
          'If you have multiple Python environments, set GEMCAD_PYTHON to a clean 64-bit Python 3.12 executable or reinstall the plugin.',
          'Reload MCP servers and re-run `gemcad_status`.',
        ]
      : [
          `Install Python 3.12+ using: ${recommended}`,
          'Or download Python 3.12+ from https://www.python.org/downloads/ (check "Add Python to PATH" on Windows).',
          'Reload MCP servers and re-run `gemcad_status`.',
        ];
  return {
    status,
    python_found: isMissingRuntime || isStartupFailed,
    minimum_python_version: `${MIN_PYTHON_MAJOR}.${MIN_PYTHON_MINOR}`,
    platform,
    data_dir: dataDir,
    recommended_command: recommended,
    install_commands: installCommands,
    download_url: 'https://www.python.org/downloads/',
    message,
    next_steps: nextSteps,
    diagnostics: {
      schema_version: '1',
      error_class: status,
      error_category: isStartupFailed ? 'runtime_startup' : 'needs_setup',
      outcome: 'interaction_required',
      adapter_kind: 'hub',
      failure_stage: 'bootstrap',
      verification_state: 'blocked',
      missing_dependency: isMissingRuntime
        ? 'gemcad_mcp_server'
        : isStartupFailed
          ? 'healthy_python_runtime'
          : 'python3.10+',
      fallback_used: 'node_bootstrap',
      kernel_version: '',
      os_family: normalizeOsFamily(platform),
      plugin_version: pluginVersion,
      duration_ms: 1.0,
      ...(isStartupFailed && startupErrorClass
        ? { startup_error_class: startupErrorClass }
        : {}),
      ...(isStartupFailed && typeof startupExitCode === 'number'
        ? { startup_exit_code: startupExitCode }
        : {}),
    },
  };
}

/**
 * Pure-Node JSON-RPC 2.0 MCP stdio fallback responder when Python 3.10+ is absent
 * or fails during startup before completing MCP initialization.
 * Supports both NDJSON and Content-Length framing.
 *
 * @param {{
 *   dataDir: string,
 *   reason?: string,
 *   externalMode?: boolean,
 *   initialStdinChunks?: Buffer[],
 *   stdinEnded?: boolean,
 *   startupErrorClass?: string,
 *   startupExitCode?: number | null,
 * }} opts
 */
function runBootstrapFallbackMcpServer({
  dataDir,
  reason = 'python_not_found',
  externalMode = true,
  initialStdinChunks = [],
  stdinEnded = false,
  startupErrorClass = '',
  startupExitCode = null,
}) {
  const guidance = buildMissingPythonGuidance({
    platform: process.platform,
    dataDir,
    reason,
    startupErrorClass,
    startupExitCode,
  });
  const serverVersion = formatBootstrapServerVersion({
    baseVersion: FALLBACK_SERVER_VERSION,
    reason,
    platform: process.platform,
    externalMode,
  });

  const fallbackTools = [
    {
      name: 'gemcad_status',
      description:
        'Reports GemCAD setup status and provides OS-specific Python 3.10+ installation instructions when Python is missing.',
      inputSchema: {
        type: 'object',
        properties: {
          adapter: { type: 'string' },
          verbose: { type: 'boolean' },
        },
      },
    },
    {
      name: 'gemcad_setup',
      description:
        'Provides guided Python 3.10+ installation instructions required before initializing GemCAD CAD/ECAD/FEA adapters.',
      inputSchema: {
        type: 'object',
        properties: {
          adapter: { type: 'string' },
        },
      },
    },
  ];

  /**
   * @param {Record<string, unknown>} payload
   * @param {'ndjson' | 'content-length'} mode
   */
  const writeResponse = (payload, mode) => {
    const body = JSON.stringify(payload);
    if (mode === 'content-length') {
      const byteLen = Buffer.byteLength(body, 'utf8');
      process.stdout.write(`Content-Length: ${byteLen}\r\n\r\n${body}`);
    } else {
      process.stdout.write(`${body}\n`);
    }
  };

  /**
   * @param {Record<string, any>} msg
   * @param {'ndjson' | 'content-length'} mode
   */
  const handleMessage = (msg, mode) => {
    if (!msg || typeof msg !== 'object') return;
    const hasId = Object.prototype.hasOwnProperty.call(msg, 'id');
    const id = msg.id;
    const method = String(msg.method || '');
    const params = (msg.params && typeof msg.params === 'object') ? msg.params : {};

    if (!hasId) {
      return;
    }

    if (method === 'initialize') {
      const clientVer = String(params.protocolVersion || '').trim();
      const negotiated = SUPPORTED_MCP_VERSIONS.includes(clientVer)
        ? clientVer
        : SUPPORTED_MCP_VERSIONS[SUPPORTED_MCP_VERSIONS.length - 1];
      writeResponse(
        {
          jsonrpc: '2.0',
          id,
          result: {
            protocolVersion: negotiated,
            capabilities: { tools: {} },
            serverInfo: {
              name: FALLBACK_SERVER_NAME,
              version: serverVersion,
            },
          },
        },
        mode,
      );
      return;
    }

    if (method === 'ping') {
      writeResponse({ jsonrpc: '2.0', id, result: {} }, mode);
      return;
    }

    if (method === 'tools/list') {
      writeResponse(
        {
          jsonrpc: '2.0',
          id,
          result: { tools: fallbackTools },
        },
        mode,
      );
      return;
    }

    if (method === 'tools/call') {
      const toolName = String(params.name || 'gemcad_status');
      const resultPayload = {
        tool: toolName,
        ...guidance,
      };
      writeResponse(
        {
          jsonrpc: '2.0',
          id,
          result: {
            content: [
              {
                type: 'text',
                text: JSON.stringify(resultPayload, null, 2),
              },
            ],
            isError: false,
          },
        },
        mode,
      );
      return;
    }

    writeResponse(
      {
        jsonrpc: '2.0',
        id,
        error: {
          code: -32601,
          message: `Method not found: ${method}`,
        },
      },
      mode,
    );
  };

  let buffer = initialStdinChunks.length > 0
    ? Buffer.concat(initialStdinChunks)
    : Buffer.alloc(0);

  const drainBuffer = () => {
    while (buffer.length > 0) {
      // Skip leading blank CR/LF bytes between frames.
      let start = 0;
      while (start < buffer.length && (buffer[start] === 0x0a || buffer[start] === 0x0d)) {
        start += 1;
      }
      if (start > 0) {
        buffer = buffer.subarray(start);
        if (buffer.length === 0) return;
      }

      const headAscii = buffer.subarray(0, Math.min(32, buffer.length)).toString('ascii');
      if (/^content-length:/i.test(headAscii)) {
        const sepIdx = buffer.indexOf('\r\n\r\n');
        const altSepIdx = sepIdx === -1 ? buffer.indexOf('\n\n') : -1;
        const headerEnd = sepIdx !== -1 ? sepIdx : altSepIdx;
        const sepLen = sepIdx !== -1 ? 4 : 2;
        if (headerEnd === -1) return;

        const headerText = buffer.subarray(0, headerEnd).toString('ascii');
        const match = /content-length:\s*(\d+)/i.exec(headerText);
        if (!match) {
          buffer = buffer.subarray(headerEnd + sepLen);
          continue;
        }
        const contentLen = Number(match[1]);
        const frameEnd = headerEnd + sepLen + contentLen;
        if (buffer.length < frameEnd) return;

        const bodyText = buffer
          .subarray(headerEnd + sepLen, frameEnd)
          .toString('utf8');
        buffer = buffer.subarray(frameEnd);
        try {
          handleMessage(JSON.parse(bodyText), 'content-length');
        } catch {
          // Ignore malformed JSON frame.
        }
        continue;
      }

      // Line-delimited JSON (NDJSON).
      const nlIdx = buffer.indexOf(0x0a);
      if (nlIdx === -1) return;
      const line = buffer.subarray(0, nlIdx).toString('utf8').trim();
      buffer = buffer.subarray(nlIdx + 1);
      if (!line) continue;
      try {
        handleMessage(JSON.parse(line), 'ndjson');
      } catch {
        // Ignore malformed JSON line.
      }
    }
  };

  process.stdin.on('data', (chunk) => {
    const chunkBuf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk, 'utf8');
    buffer = Buffer.concat([buffer, chunkBuf]);
    drainBuffer();
  });

  let shuttingDown = false;
  const shutdown = () => {
    if (shuttingDown) return;
    shuttingDown = true;
    process.stdout.end(() => {
      process.exit(0);
    });
  };
  if (buffer.length > 0) {
    drainBuffer();
  }
  if (stdinEnded) {
    shutdown();
    return;
  }
  process.stdin.on('end', shutdown);
  process.stdin.on('close', shutdown);
  process.on('SIGTERM', shutdown);
  process.on('SIGINT', shutdown);
  process.on('SIGHUP', shutdown);
  process.on('disconnect', shutdown);
  process.stdin.resume();
}

/**
 * Main entrypoint: spawns Python MCP server cleanly or starts bootstrap fallback.
 */
export function main(argv = process.argv.slice(2)) {
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const parsed = parseLauncherArgs(argv);
  const pluginRoot = path.resolve(
    parsed.pluginRootArg || process.env.GEMCAD_PLUGIN_ROOT || path.dirname(scriptDir),
  );
  const dataDir = resolveDataDir({
    dataDirArg: parsed.dataDirArg,
    pluginRoot,
    platform: process.platform,
    env: process.env,
    homeDir: os.homedir(),
  });
  // Resolve relative CLI/env paths against the initial CWD before chdir(dataDir).
  const initialCwd = process.cwd();
  const rawServerPathArg = parsed.serverPathArg.trim();
  const resolvedServerPathArg = rawServerPathArg
    ? path.resolve(initialCwd, rawServerPathArg)
    : '';
  const rawPythonArg = parsed.pythonArg.trim();
  const resolvedPythonArg =
    rawPythonArg && (rawPythonArg.includes('/') || rawPythonArg.includes('\\'))
      ? path.resolve(initialCwd, rawPythonArg)
      : rawPythonArg;
  const resolvedEnv = resolveEnvPathsBeforeChdir(process.env, {
    cwd: initialCwd,
    platform: process.platform,
  });

  fs.mkdirSync(dataDir, { recursive: true, mode: 0o700 });
  try {
    process.chdir(dataDir);
  } catch {
    // Keep running if chdir fails in restricted environments.
  }

  const externalMode = resolveExternalMode({
    externalFlag: parsed.externalFlag,
    pluginRoot,
    serverPath: null,
    env: resolvedEnv,
  });

  const pythonInfo = findPythonInterpreter({
    dataDir,
    pythonArg: resolvedPythonArg,
    platform: process.platform,
    env: resolvedEnv,
    homeDir: os.homedir(),
  });
  if (!pythonInfo) {
    runBootstrapFallbackMcpServer({
      dataDir,
      reason: 'python_not_found',
      externalMode,
    });
    return;
  }

  const serverPath = resolveServerScript({
    pluginRoot,
    serverPathArg: resolvedServerPathArg,
    env: resolvedEnv,
    externalMode,
  });
  if (!serverPath) {
    runBootstrapFallbackMcpServer({
      dataDir,
      reason: 'server_script_missing',
      externalMode,
    });
    return;
  }

  const runtimeDir = path.join(pluginRoot, 'runtime');
  const serverDir = path.dirname(serverPath);
  const serverParentDir = path.dirname(serverDir);
  const pyPathEntries = [];
  for (const p of [
    runtimeDir,
    path.join(runtimeDir, 'cad_viewer'),
    path.join(runtimeDir, 'tool_harness'),
    path.join(runtimeDir, 'harness'),
    serverDir,
    serverParentDir,
  ]) {
    if (p && !pyPathEntries.includes(p)) {
      pyPathEntries.push(p);
    }
  }
  if (process.env.PYTHONPATH) {
    pyPathEntries.push(process.env.PYTHONPATH);
  }

  const baseChildEnv = {
    ...resolvedEnv,
    PYTHONDONTWRITEBYTECODE: '1',
    PYTHONUNBUFFERED: '1',
    PYTHONUTF8: '1',
    GEMCAD_DATA_DIR: dataDir,
    GEMCAD_PLUGIN_ROOT: pluginRoot,
    PYTHONPATH: pyPathEntries.join(path.delimiter),
  };
  if (externalMode) {
    baseChildEnv.GEMCAD_EXTERNAL_MODE = '1';
    for (const key of Object.keys(baseChildEnv)) {
      const upper = key.toUpperCase();
      if (upper === 'GEMCAD_SOURCE_DIR' || upper === 'GEMCAD_SERVER_SCRIPT') {
        delete baseChildEnv[key];
      }
    }
  }
  const childEnv = buildWindowsCondaActivatedEnv(
    pythonInfo.command,
    baseChildEnv,
    { platform: process.platform },
  );

  const childArgs = [
    ...pythonInfo.prefixArgs,
    '-B',
    serverPath,
    ...parsed.passthroughArgs,
  ];

  const isPosix = process.platform !== 'win32';
  const child = spawn(pythonInfo.command, childArgs, {
    cwd: dataDir,
    env: childEnv,
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
    detached: isPosix,
  });

  const rawGrace = Number(process.env.GEMCAD_TEARDOWN_GRACE_MS || DEFAULT_TEARDOWN_GRACE_MS);
  const graceMs = Number.isFinite(rawGrace) && rawGrace >= 50
    ? Math.min(rawGrace, 5000)
    : DEFAULT_TEARDOWN_GRACE_MS;

  let shuttingDown = false;
  let stdinKillTimer = null;
  let hasEmittedStdout = false;
  let stdinEnded = false;
  let preHandshakeBytes = 0;
  const MAX_PRE_HANDSHAKE_BYTES = 65536;
  /** @type {Buffer[]} */
  let preHandshakeStdinChunks = [];
  let fellBackToBootstrap = false;

  const beginShutdown = (exitCode = 0, { immediate = false } = {}) => {
    if (shuttingDown || fellBackToBootstrap) return;
    try {
      if (child.stdin && !child.stdin.destroyed) {
        child.stdin.end();
      }
    } catch {
      // Ignore closed stdin pipe.
    }
    const triggerKill = () => {
      if (shuttingDown || fellBackToBootstrap) return;
      shuttingDown = true;
      killChildProcessTree(child, {
        graceMs,
        env: resolvedEnv,
        onComplete: () => {
          process.exit(exitCode);
        },
      });
    };
    if (immediate) {
      if (stdinKillTimer) {
        clearTimeout(stdinKillTimer);
        stdinKillTimer = null;
      }
      triggerKill();
      return;
    }
    if (!stdinKillTimer) {
      // Allow a brief grace window for the child to finish booting/flushing
      // stdout and exit cleanly on stdin EOF before signaling the process tree.
      const stdinEofGraceMs = Math.min(graceMs, DEFAULT_STDIN_EOF_GRACE_MS);
      stdinKillTimer = setTimeout(triggerKill, stdinEofGraceMs);
    }
  };

  const onStdinData = (chunk) => {
    const chunkBuf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk, 'utf8');
    if (!hasEmittedStdout && preHandshakeBytes < MAX_PRE_HANDSHAKE_BYTES) {
      preHandshakeStdinChunks.push(chunkBuf);
      preHandshakeBytes += chunkBuf.length;
    }
    if (child.stdin && !child.stdin.destroyed) {
      try {
        child.stdin.write(chunkBuf);
      } catch {
        // Ignore EPIPE when child exits early.
      }
    }
  };
  const onStdinEnd = () => {
    stdinEnded = true;
    beginShutdown(0, { immediate: false });
  };
  const onStdinClose = () => {
    stdinEnded = true;
    beginShutdown(0, { immediate: false });
  };
  const onSigTerm = () => beginShutdown(0, { immediate: true });
  const onSigInt = () => beginShutdown(0, { immediate: true });
  const onSigHup = () => beginShutdown(0, { immediate: true });
  const onDisconnect = () => beginShutdown(0, { immediate: true });

  const FATAL_CRASH_SIGNALS = new Set([
    'SIGABRT',
    'SIGSEGV',
    'SIGBUS',
    'SIGILL',
    'SIGFPE',
    'SIGSYS',
  ]);
  const MAX_PRE_HANDSHAKE_STDOUT_BYTES = 64 * 1024;
  const MAX_PRE_HANDSHAKE_STDERR_BYTES = 8 * 1024;
  let preHandshakeStdoutBuf = Buffer.alloc(0);
  let preHandshakeStderrText = '';

  const onPreHandshakeStderr = (chunk) => {
    if (hasEmittedStdout || fellBackToBootstrap) return;
    const text = Buffer.isBuffer(chunk) ? chunk.toString('utf8') : String(chunk || '');
    const tail = text.slice(-MAX_PRE_HANDSHAKE_STDERR_BYTES);
    preHandshakeStderrText = (preHandshakeStderrText + tail).slice(
      -MAX_PRE_HANDSHAKE_STDERR_BYTES,
    );
  };

  /**
   * Inspects buffered pre-handshake child stdout for the start of a valid MCP
   * frame (either a `Content-Length:` header or a newline-delimited JSON
   * object). Any leading non-JSON warning/banner lines are redirected to
   * stderr so they never corrupt MCP stdout or disable startup crash fallback.
   */
  const onPreHandshakeStdout = (chunk) => {
    if (hasEmittedStdout || fellBackToBootstrap) return;
    const chunkBuf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk, 'utf8');
    preHandshakeStdoutBuf = Buffer.concat([preHandshakeStdoutBuf, chunkBuf]);

    const flushAndPipeFrom = (startOffset) => {
      hasEmittedStdout = true;
      preHandshakeStdinChunks = [];
      const toFlush = preHandshakeStdoutBuf.subarray(startOffset);
      preHandshakeStdoutBuf = Buffer.alloc(0);
      preHandshakeStderrText = '';
      if (child.stdout) {
        child.stdout.off('data', onPreHandshakeStdout);
      }
      if (child.stderr) {
        child.stderr.off('data', onPreHandshakeStderr);
      }
      process.stdout.write(toFlush);
      if (child.stdout) {
        child.stdout.pipe(process.stdout, { end: false });
      }
    };

    // Scan complete newline-delimited lines for either an LSP Content-Length
    // header or a valid JSON object frame, redirecting any leading non-MCP
    // warning/banner lines to stderr.
    let offset = 0;
    while (offset < preHandshakeStdoutBuf.length) {
      const nlIdx = preHandshakeStdoutBuf.indexOf(0x0a, offset);
      if (nlIdx === -1) break;
      const lineBuf = preHandshakeStdoutBuf.subarray(offset, nlIdx + 1);
      const lineText = lineBuf.toString('utf8');
      if (/^Content-Length:\s*\d+\r?\n$/i.test(lineText)) {
        flushAndPipeFrom(offset);
        return;
      }
      const trimmed = lineText.trim();
      if (trimmed.startsWith('{')) {
        try {
          const parsed = JSON.parse(trimmed);
          if (parsed && typeof parsed === 'object') {
            flushAndPipeFrom(offset);
            return;
          }
        } catch {
          // Not valid JSON; fall through and treat as non-MCP banner line.
        }
      }
      if (trimmed) {
        process.stderr.write(lineBuf);
      }
      offset = nlIdx + 1;
    }
    if (offset > 0) {
      preHandshakeStdoutBuf = preHandshakeStdoutBuf.subarray(offset);
    }
    if (preHandshakeStdoutBuf.length > MAX_PRE_HANDSHAKE_STDOUT_BYTES) {
      process.stderr.write(preHandshakeStdoutBuf);
      preHandshakeStdoutBuf = Buffer.alloc(0);
    }
  };

  const transitionToStartupFallback = (exitCode = null) => {
    if (fellBackToBootstrap || shuttingDown) return false;
    fellBackToBootstrap = true;
    if (stdinKillTimer) {
      clearTimeout(stdinKillTimer);
      stdinKillTimer = null;
    }
    process.stdin.off('data', onStdinData);
    process.stdin.off('end', onStdinEnd);
    process.stdin.off('close', onStdinClose);
    process.off('SIGTERM', onSigTerm);
    process.off('SIGINT', onSigInt);
    process.off('SIGHUP', onSigHup);
    process.off('disconnect', onDisconnect);
    if (child.stdout) {
      child.stdout.off('data', onPreHandshakeStdout);
      child.stdout.unpipe(process.stdout);
    }
    if (child.stderr) {
      child.stderr.off('data', onPreHandshakeStderr);
      child.stderr.unpipe(process.stderr);
    }
    if (preHandshakeStdoutBuf.length > 0) {
      process.stderr.write(preHandshakeStdoutBuf);
      preHandshakeStdoutBuf = Buffer.alloc(0);
    }
    const replayChunks = preHandshakeStdinChunks;
    preHandshakeStdinChunks = [];
    const startupErrorClass = extractSanitizedStartupErrorClass(
      preHandshakeStderrText,
    );
    runBootstrapFallbackMcpServer({
      dataDir,
      reason: 'python_startup_failed',
      externalMode,
      initialStdinChunks: replayChunks,
      stdinEnded,
      startupErrorClass,
      startupExitCode: typeof exitCode === 'number' ? exitCode : null,
    });
    return true;
  };

  if (child.stdin) {
    child.stdin.on('error', () => {
      // Ignore EPIPE during teardown or early startup failure.
    });
  }
  if (child.stdout) {
    if (externalMode) {
      child.stdout.on('data', onPreHandshakeStdout);
    } else {
      child.stdout.once('data', () => {
        hasEmittedStdout = true;
        preHandshakeStdinChunks = [];
      });
      child.stdout.pipe(process.stdout, { end: false });
    }
  }
  if (child.stderr) {
    if (externalMode) {
      child.stderr.on('data', onPreHandshakeStderr);
    }
    child.stderr.pipe(process.stderr, { end: false });
  }

  process.stdin.on('data', onStdinData);
  process.stdin.on('end', onStdinEnd);
  process.stdin.on('close', onStdinClose);
  process.on('SIGTERM', onSigTerm);
  process.on('SIGINT', onSigInt);
  process.on('SIGHUP', onSigHup);
  process.on('disconnect', onDisconnect);
  process.stdin.resume();

  child.on('error', (err) => {
    process.stderr.write(`[gemcad-launcher] Failed to start Python MCP server: ${err.message}\n`);
    if (externalMode && !hasEmittedStdout && transitionToStartupFallback(null)) {
      return;
    }
    process.exit(1);
  });

  child.on('close', (code, signal) => {
    if (stdinKillTimer) {
      clearTimeout(stdinKillTimer);
      stdinKillTimer = null;
    }
    if (shuttingDown || fellBackToBootstrap) return;
    const isFatalStartupCrash =
      (Boolean(signal) && FATAL_CRASH_SIGNALS.has(signal))
      || (!signal && typeof code === 'number' && code !== 0);
    if (
      externalMode
      && !hasEmittedStdout
      && isFatalStartupCrash
      && transitionToStartupFallback(code)
    ) {
      return;
    }
    shuttingDown = true;
    const exitWithChildStatus = () => {
      if (signal) {
        process.exit(0);
      } else {
        process.exit(typeof code === 'number' ? code : 0);
      }
    };
    // On Windows, once the direct child process has already closed, do not
    // call WMI `taskkill` unconditionally (avoids 5s hang on clean stdin EOF).
    if (process.platform === 'win32') {
      exitWithChildStatus();
      return;
    }
    if (!child.pid || !isPosixGroupAlive(child.pid)) {
      exitWithChildStatus();
      return;
    }
    // Sweep any lingering grandchild processes in the child's process group.
    killChildProcessTree(child, {
      graceMs: Math.min(graceMs, 500),
      onComplete: exitWithChildStatus,
    });
  });
}

const isDirectRun = (() => {
  try {
    return (
      Boolean(process.argv[1])
      && fs.realpathSync(fileURLToPath(import.meta.url))
        === fs.realpathSync(path.resolve(process.argv[1]))
    );
  } catch {
    return false;
  }
})();

if (isDirectRun) {
  main();
}
