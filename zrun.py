#!/usr/bin/env python3
"""Build and launch Zandronum mods from any editor or terminal."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
import plistlib
from xml.parsers.expat import ExpatError
from pathlib import Path, PureWindowsPath
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid

LAUNCHER = Path(__file__).resolve().parent
MARKERS = ('zandronum.json', '.vscode/zandronum.json', 'cbins_config.json')


class Problem(ValueError):
    def __init__(self, status, code, message, **fields):
        super().__init__(message)
        self.status = status
        self.error = dict(code=code, message=message, **fields)


class Report:
    def __init__(self, machine=False):
        self.machine = machine
        self.data = dict(schema_version=1, command=None, errors=[])

    def info(self, message):
        if not self.machine:
            print(message, flush=True)

    def finish(self, status):
        if self.machine:
            print(json.dumps(dict(self.data, ok=status == 0, exit_code=status)))
        else:
            for error in self.data['errors']:
                where = f"[{error['profile']}] " if 'profile' in error else ''
                if 'source' in error:
                    where += f"{error['source']}:{error['line']} "
                elif 'log_line' in error:
                    where += f"log line {error['log_line']} "
                print(f"zrun: {where}{error['message']}", file=sys.stderr)
        return status

    @property
    def child_stdout(self):
        # Keep compiler and engine output out of the JSON stream.
        return sys.stderr if self.machine else None


class Parser(argparse.ArgumentParser):
    def print_help(self, file=None):
        if self.report.machine:
            self.report.data.update(command='help', help=self.format_help())
        else:
            super().print_help(file)

    def error(self, message):
        raise Problem(2, 'INVALID_ARGUMENT', message)


def parse(parser, args, report):
    parser.add_argument('--json', action='store_true', help='Write one JSON result to stdout')
    parser.report = report
    return parser.parse_args(args)


def find_project(file_path=None, directory=None, *, managed=False):
    starts = [Path(p).expanduser().resolve() for p in (file_path, directory) if p]
    if not starts:
        starts = [Path.cwd()]
    for start in starts:
        if start.is_file():
            start = start.parent
        for parent in (start, *start.parents):
            # .vscode/zandronum.json configures its parent project.
            if parent.name == '.vscode':
                continue
            for marker in MARKERS:
                candidate = parent / marker
                if candidate.is_file():
                    return parent, candidate
            # Control an existing game even during a branch switch or config edit.
            if managed and (instance_dir(parent) / 'current.json').is_file():
                return parent, None
    raise Problem(3, 'PROJECT_NOT_FOUND',
                  'No Zandronum project found. Use -C DIRECTORY or add zandronum.json.')


def read_config(path):
    if path.name == 'cbins_config.json':
        raise ValueError(f'Add zandronum.json beside {path} to specify engine and resources.')
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(config, dict):
        raise ValueError('Expected a JSON object.')
    profiles = config.get('configurations', [{'name': config.get('name', 'default')}])
    groups = config.get('compounds', [])
    if not isinstance(profiles, list) or not profiles or not isinstance(groups, list):
        raise ValueError('Expected a nonempty configurations array and optional compounds array.')
    names = set()
    for item in profiles + groups:
        name = item.get('name') if isinstance(item, dict) else None
        if not isinstance(name, str) or not name.strip() or name in names:
            raise ValueError('Profiles and compounds must have unique, nonempty names.')
        names.add(name)
    entries = {}
    for profile in profiles:
        entry = {**config, **profile}
        for platform in ('linux', 'windows', 'macos', 'wsl'):
            base = config.get(platform, {})
            local = profile.get(platform, {})
            if not isinstance(base, dict) or not isinstance(local, dict):
                raise ValueError(f'{platform} must be an object.')
            entry[platform] = {**base, **local}
        entries[profile['name']] = entry
    pairs = {}
    for group in groups:
        members = group.get('configurations')
        if (not isinstance(members, list) or len(members) != 2
                or not all(isinstance(m, str) and m in entries for m in members)
                or members[0] == members[1]):
            raise ValueError(f"{group['name']} needs two distinct profiles (host, client).")
        pairs[group['name']] = members
    default = config.get('defaultConfiguration', profiles[0]['name'] if len(names) == 1 else None)
    if default is not None and (not isinstance(default, str) or default not in names):
        raise ValueError('Unknown defaultConfiguration.')
    return entries, pairs, default


def expand(value, variables):
    if not isinstance(value, str):
        raise ValueError('Command arguments and paths must be strings.')
    def replacement(match):
        key = match.group(1)
        if key not in variables:
            raise ValueError(f'Unsupported variable: ${{{key}}}')
        return variables[key]
    return os.path.expanduser(re.sub(r'\$\{([^}]+)\}', replacement, value))


def argv(value, variables, field):
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f'{field} must be an array of strings; use separate elements for arguments.')
    return [expand(v, variables) for v in value]


def project_path(value, root):
    # Windows drive paths remain intact; WSL conversion occurs at the engine boundary.
    if re.match(r'^[A-Za-z]:[\\/]', value):
        return value
    return str((root / value).resolve())


@dataclass
class Launch:
    name: str
    program: str
    args: list[str]
    cwd: Path | PureWindowsPath
    windows_tag: str = ''
    required_tools: tuple[str, ...] = ()
    program_error: Problem | None = None


def wslpath(flag, path):
    try:
        result = subprocess.run(['wslpath', flag, path], text=True, capture_output=True)
    except OSError as exc:
        raise Problem(4, 'WSL_UNAVAILABLE', 'Cannot run wslpath. Check WSL interoperability.') from exc
    if result.returncode or not result.stdout.strip():
        raise Problem(4, 'PATH_CONVERSION_FAILED', 'WSL could not convert an engine path.')
    return result.stdout.rstrip('\r\n')


def host_platform():
    if sys.platform == 'win32':
        return 'windows'
    if sys.platform == 'darwin':
        return 'macos'
    if sys.platform.startswith('linux') and (
            os.environ.get('WSL_INTEROP') or os.environ.get('WSL_DISTRO_NAME')
            or 'microsoft' in os.uname().release.lower()):
        return 'wsl'
    return 'linux'


def bundle_program(bundle):
    # Run the bundle executable directly so the supervisor owns the game.
    if not bundle.exists():
        raise Problem(4, 'MISSING_ENGINE', f'Cannot find {bundle}', path=str(bundle))
    try:
        with (bundle / 'Contents' / 'Info.plist').open('rb') as stream:
            info = plistlib.load(stream)
        name = info.get('CFBundleExecutable') if isinstance(info, dict) else None
        if (not isinstance(name, str) or not name or name in ('.', '..')
                or '/' in name or '\\' in name or '\0' in name):
            raise ValueError
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException, LookupError) as exc:
        raise Problem(4, 'INVALID_BUNDLE', f'Cannot read CFBundleExecutable in {bundle}',
                      path=str(bundle)) from exc
    program = bundle / 'Contents' / 'MacOS' / name
    if not program.is_file() or not os.access(program, os.X_OK):
        raise Problem(4, 'MISSING_ENGINE', f'Cannot execute {program}', path=str(program))
    return program


def install_candidates(platform):
    if platform == 'windows':
        for key in ('ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432', 'LOCALAPPDATA'):
            folder = os.environ.get(key)
            if folder:
                base = Path(folder)
                if key == 'LOCALAPPDATA':
                    base /= 'Programs'
                yield base / 'Zandronum' / 'zandronum.exe'
        drive = os.environ.get('SystemDrive', 'C:')
        yield Path(drive + '/Games/Zandronum/zandronum.exe')
        yield Path(drive + '/Zandronum/zandronum.exe')
    elif platform == 'macos':
        for folder in (Path.home() / 'Applications', Path('/Applications')):
            yield folder / 'Zandronum.app'
            yield folder / 'Zandronum' / 'Zandronum.app'
        yield Path('/opt/homebrew/bin/zandronum')
        yield Path('/usr/local/bin/zandronum')
    else:
        yield Path.home() / '.local/bin/zandronum'
        for folder in ('/usr/local/bin', '/usr/bin', '/usr/local/games', '/usr/games', '/opt/zandronum'):
            yield Path(folder) / 'zandronum'
        if platform == 'wsl':
            for folder in ('Program Files', 'Program Files (x86)', 'Games', ''):
                yield Path('/mnt/c') / folder / 'Zandronum/zandronum.exe'


def discover_engine(platform):
    names = ('zandronum', 'zandronum.exe') if platform == 'wsl' else ('zandronum',)
    for name in names:
        found = shutil.which(name)
        if found:
            return str(Path(found).absolute())
    for path in install_candidates(platform):
        if path.suffix.lower() == '.app':
            try:
                path = bundle_program(path)
            except Problem:
                continue
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def engine(root, name, program, args, *, preview=False):
    platform = host_platform()
    if program is None:
        program = os.path.expanduser(os.environ.get('ZRUN_ENGINE') or 'zandronum')
    if not program:
        raise ValueError(f'{name} needs a program.')
    if program == 'zandronum':
        found = discover_engine(platform)
        if not found and not preview:
            raise Problem(4, 'MISSING_ENGINE', 'Cannot find Zandronum. Set program or ZRUN_ENGINE.')
        program = found or program
    if platform == 'macos' and Path(program).suffix.lower() == '.app':
        bundle = root / program
        try:
            program = str(bundle_program(bundle))
        except Problem as exc:
            if not preview:
                raise
            return Launch(name, str(bundle), args, root, program_error=exc)
    # Override the archived video setting before the first frame.
    args = [*args, '+set', 'fullscreen', '0']
    if platform == 'wsl' and (re.match(r'^[A-Za-z]:[\\/]', program) or program.startswith('\\\\')):
        try:
            program = wslpath('-u', program)
        except Problem as exc:
            if not preview:
                raise
            return Launch(name, program, args, PureWindowsPath(program).parent,
                          '-zrun-' + uuid.uuid4().hex, program_error=exc)
    if '/' in program or '\\' in program:
        program = project_path(program, root)
    elif program != 'zandronum':
        program = shutil.which(program) or program
    if platform == 'wsl' and program.lower().endswith('.exe'):
        if not preview:
            args = [wslpath('-w', arg) if arg.startswith('/') else arg for arg in args]
        return Launch(name, program, args, Path(program).parent, '-zrun-' + uuid.uuid4().hex)
    return Launch(name, program, args, root)


def plan(root, profile, build_only, *, preview=False, engine_override=None):
    platform = host_platform()
    if platform == 'wsl':
        profile = {**profile, **profile.get('linux', {}), **profile.get('wsl', {})}
    else:
        profile = {**profile, **profile.get(platform, {})}
    variables = {'workspaceFolder': str(root), 'projectRoot': str(root),
                 'launcherRoot': str(LAUNCHER), 'python': sys.executable}
    output = project_path(expand(profile.get('buildOutput', 'out/build.pk3'), variables), root)
    variables['buildOutput'] = output
    commands = profile.get('build', [])
    if not isinstance(commands, list):
        raise ValueError('build must be an array of command arrays.')
    commands = [argv(c, variables, 'build command') for c in commands]
    if any(not c or not c[0] for c in commands):
        raise ValueError('Build commands cannot be empty.')
    if build_only:
        return Path(output), commands, None
    if 'args' in profile:
        args = argv(profile['args'], variables, 'args')
    else:
        args = [*argv(profile.get('preArgs', []), variables, 'preArgs'),
                '-file', output, *argv(profile.get('postArgs', []), variables, 'postArgs')]
    program = engine_override or None
    if program is None and 'program' in profile:
        program = expand(profile['program'], variables)
    job = engine(root, profile['name'], program, args, preview=preview)
    job.required_tools = tuple(argv(profile.get('requiredTools', []), variables, 'requiredTools'))
    return Path(output), commands, job


def stop_windows(tag):
    # Killing the Linux interop process alone can leave a Windows GUI running.
    # Only the random trailing switch is interpolated, never project arguments.
    if not re.fullmatch(r'-zrun-[0-9a-f]{32}', tag):
        raise ValueError('Invalid session marker.')
    script = f"""
    $ErrorActionPreference = 'Stop'
    $matchesForSession = @(Get-CimInstance Win32_Process | Where-Object {{
        $_.CommandLine -and $_.CommandLine.TrimEnd().EndsWith(' {tag}')
    }})
    if ($matchesForSession.Count -gt 1) {{ throw 'Ambiguous session marker' }}
    foreach ($entry in $matchesForSession) {{
        $child = Get-Process -Id $entry.ProcessId -ErrorAction SilentlyContinue
        if ($child -and $child.StartTime -le $entry.CreationDate.AddMilliseconds(1)) {{
            try {{ $child.Kill() }} catch {{ if (!$child.HasExited) {{ throw }} }}
            $child.WaitForExit()
        }}
    }}
    """
    try:
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                       timeout=10, check=True, stdout=sys.stderr)
    except (OSError, subprocess.SubprocessError):
        print('zrun: Windows cleanup failed. Check the game window.', file=sys.stderr)
        return False
    return True


def stop_build_group(process):
    # A wrapper can exit before its compiler. Give the entire private group
    # one grace period, reaping the wrapper as soon as it exits.
    deadline = time.monotonic() + 3
    try:
        os.killpg(process.pid, signal.SIGTERM)
        while time.monotonic() < deadline:
            process.poll()
            os.killpg(process.pid, 0)
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def launch(jobs, delay, report, *, build_step=None):
    processes = []
    # Build scripts often start a compiler or packer. Forward cancellation
    # to their private process group without signalling the editor.
    build_group = build_step is not None and os.name == 'posix'
    # Defer cancellation during Popen until the child is registered. During
    # cleanup subsequent stop requests must not interrupt reaping either child.
    stopped = 0
    deferred = True

    def request_stop(signum, frame):
        nonlocal stopped
        if not stopped:
            stopped = 128 + signum
            if not deferred:
                raise SystemExit(stopped)

    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, 'SIGHUP'):
        signals.append(signal.SIGHUP)
    previous = {}
    try:
        for sig in signals:
            previous[sig] = signal.signal(sig, request_stop)
        deferred = False
        for job in jobs:
            if processes:
                try:
                    code = processes[0].wait(timeout=delay)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    raise Problem(6, 'HOST_EXITED', f'Host exited before client startup (status {code}).',
                                  profile=jobs[0].name, child_exit_code=code)
            if build_step is None:
                report.info(f'Starting {job.name}')
            deferred = True
            if not stopped:
                command = [job.program, *job.args]
                if job.windows_tag:
                    command.append(job.windows_tag)
                try:
                    processes.append(subprocess.Popen(command, cwd=job.cwd, stdout=report.child_stdout,
                                                      start_new_session=build_group))
                except OSError as exc:
                    if build_step is not None:
                        raise Problem(5, 'BUILD_START_FAILED', f'Cannot start build step {build_step}: {exc.strerror}',
                                      step=build_step, path=job.program) from exc
                    raise Problem(6, 'LAUNCH_FAILED', f'Cannot start {job.program}: {exc.strerror}',
                                  profile=job.name, path=job.program) from exc
            deferred = False
            if stopped:
                raise SystemExit(stopped)
        if len(processes) == 1:
            return processes[0].wait()
        host, client = processes
        while client.poll() is None:
            if host.poll() is not None:
                raise Problem(6, 'HOST_EXITED', f'Host exited during the session (status {host.returncode}).',
                              profile=jobs[0].name, child_exit_code=host.returncode)
            time.sleep(0.1)
        return client.returncode
    finally:
        deferred = True
        try:
            for job, process in zip(jobs, processes):
                if job.windows_tag and (stopped or process.poll() is None):
                    stop_windows(job.windows_tag)
            for process in reversed(processes):
                if build_group and stopped:
                    stop_build_group(process)
                elif process.poll() is None:
                    process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def executable(root, name):
    if '/' in name or '\\' in name:
        return shutil.which(str(root / name))
    return shutil.which(name)


def resources(args):
    """Yield only file operands. Other arguments may include credentials."""
    group = None
    seen = False
    for value in [*args, '+']:
        if value.startswith(('-', '+')):
            if group and not seen:
                raise ValueError(f'{group} needs a filename.')
            group = value.lower() if value.lower() in ('-iwad', '-file', '-deh', '-bex', '-exec') else None
            seen = False
        elif group:
            if not value:
                raise ValueError(f'{group} needs a filename.')
            yield group, value
            seen = True
            if group == '-iwad':
                group = None


def doctor(report, root, output, commands, jobs, *, brief=False):
    checks = report.data.setdefault('checks', [])
    errors = report.data['errors']

    def check(profile, kind, path, ok, code, message):
        item = dict(profile=profile, kind=kind, path=str(path))
        checks.append(dict(item, ok=ok))
        if ok and not brief:
            report.info(f'  OK  {kind}: {path}')
        if not ok:
            errors.append(dict(item, code=code, message=f'{message}: {path}'))

    for job in jobs:
        name = job.name
        before = len(errors)
        if not brief:
            report.info(f'Checking {name}')
        if job.program_error:
            check(name, 'engine', job.program, False, job.program_error.error['code'], str(job.program_error))
        else:
            check(name, 'engine', job.program, bool(executable(root, job.program)),
                  'MISSING_ENGINE', 'Check the engine path and execute permission')
        if job.windows_tag:
            check(name, 'WSL cleanup', 'powershell.exe', bool(shutil.which('powershell.exe')),
                  'MISSING_TOOL', 'Add the Windows cleanup tool to PATH')
        for tool in job.required_tools:
            check(name, 'required tool', tool, bool(executable(root, tool)),
                  'MISSING_TOOL', 'Check requiredTools and PATH')
        for step, command in enumerate(commands, 1):
            program = command[0]
            check(name, f'build step {step}', program, bool(executable(root, program)),
                  'MISSING_BUILD_TOOL', 'Check the build command and PATH')
            # Inspect direct script invocations only. Never evaluate shell code.
            if (re.fullmatch(r'(?:sh|bash|node|python(?:3(?:[.]\d+)?)?)(?:[.]exe)?',
                             Path(program).name, re.I)
                    and len(command) > 1 and not command[1].startswith('-')):
                script = root / command[1]
                check(name, 'script', script, script.is_file(),
                      'MISSING_SCRIPT', 'Check the build script path')
        for flag, value in resources(job.args):
            try:
                if job.windows_tag and value.startswith('/'):
                    # Check the conversion used at launch, then inspect the original file.
                    wslpath('-w', value)
                    path = Path(value)
                elif job.windows_tag and (job.program_error or PureWindowsPath(value).is_absolute()):
                    path = Path(wslpath('-u', str(job.cwd / value) if job.program_error else value))
                else:
                    path = job.cwd / (value.replace('\\', '/') if job.windows_tag else value)
            except Problem as exc:
                check(name, flag, value, False, exc.error['code'], str(exc))
                continue
            path = path.resolve()
            if flag == '-file' and path == output:
                continue
            valid = path.is_file() or (flag == '-file' and path.is_dir())
            check(name, flag, path, valid, 'MISSING_RESOURCE', f'Missing {flag} resource, check its path')
        ready = output.is_file() and output.stat().st_size > 0
        if commands and not output.exists():
            if not brief:
                report.info(f'  Pending build: {output}')
            checks.append(dict(profile=name, kind='output', path=str(output), ok=None))
        else:
            check(name, 'output', output, ready, 'MISSING_OUTPUT', 'Build output missing or empty')
        if brief:
            count = len(errors) - before
            state = f'{count} failed' if count else ('OK' if ready else 'OK, pending build')
            report.info(f'  {name}: {state}')


def run_engine(jobs, delay, report):
    code = launch(jobs, delay, report)
    report.data['child_exit_code'] = code
    if code:
        raise Problem(6, 'ENGINE_EXITED', f'Engine exited with status {code}.',
                      profile=jobs[-1].name, child_exit_code=code)
    return 0


def play(args, report=None):
    report = report or Report()
    report.data['command'] = 'play'
    parser = Parser(prog='zrun play', description='Launch existing files in load order.',
                    allow_abbrev=False)
    parser.add_argument('--engine', help='Executable path, macOS .app or name on PATH')
    parser.add_argument('--iwad', required=True, type=Path)
    parser.add_argument('--map')
    parser.add_argument('files', nargs='+', type=Path)
    opts = parse(parser, args, report)
    files = [p.expanduser().resolve() for p in [opts.iwad, *opts.files]]
    for path in files:
        if not path.is_file():
            raise Problem(4, 'MISSING_RESOURCE', f'Missing file: {path}', path=str(path))
    params = ['-iwad', str(files[0]), '-file', *map(str, files[1:])]
    if opts.map:
        params.extend(['+map', opts.map])
    job = engine(Path.cwd(), 'play', os.path.expanduser(opts.engine) if opts.engine is not None else None, params)
    return run_engine([job], 0, report)


def select_plan(root, profiles, pairs, name, build_only, *, preview=False):
    plans = [plan(root, profiles[key], build_only, preview=preview) for key in pairs.get(name, [name])]
    output, commands, _ = plans[0]
    if any(p[:2] != plans[0][:2] for p in plans):
        raise Problem(3, 'COMPOUND_MISMATCH', 'Host and client must share the same build and output.')
    return output, commands, [job for _, _, job in plans if job]


def build(root, commands, report):
    if not commands:
        raise Problem(3, 'NO_BUILD', 'No build steps. Use zrun run for an existing package.')
    for index, command in enumerate(commands, 1):
        report.info(f'Build {index}/{len(commands)}')
        job = Launch(f'Build {index}', command[0], command[1:], root)
        code = launch([job], 0, report, build_step=index)
        if code:
            raise Problem(5, 'BUILD_FAILED', f'Build step {index} failed (status {code}).',
                          step=index, child_exit_code=code)


# Each project has a private directory with one current instance. The supervisor
# owns the child handle. Control commands never send signals to saved PIDs.
INSTANCE_COMMANDS = ('start', 'status', 'logs', 'stop', 'restart', 'diagnose', 'console', 'screenshot')
ACTIVE = ('starting', 'running', 'stopping')


def instance_dir(root):
    base = os.environ.get('ZRUN_STATE_DIR')
    if not base:
        data = os.environ.get('LOCALAPPDATA' if os.name == 'nt' else 'XDG_STATE_HOME')
        base = (Path(data) if data else Path.home() / '.local' / 'state') / 'zrun'
    key = uuid.uuid5(uuid.NAMESPACE_URL, os.path.normcase(str(root))).hex
    return Path(base).expanduser().resolve() / key


@contextmanager
def locked(path):
    # The OS releases this lock even if the CLI or supervisor crashes.
    with path.open('a+b') as stream:
        try:
            if os.name == 'nt':
                import msvcrt
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        except PermissionError:
            if os.name != 'nt':
                raise
            yield False
        else:
            yield True


def state_io(operation, *args, **kwargs):
    # A native Windows reader can briefly prevent an atomic replacement.
    for attempt in range(21):
        try:
            return operation(*args, **kwargs)
        except PermissionError:
            if attempt == 20:
                raise
            time.sleep(0.025)


def read_state(path):
    return json.loads(state_io(path.read_text, encoding='utf-8'))


def save_state(path, data):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data), encoding='utf-8')
    state_io(temp.replace, path)


def instance_state(folder):
    state = read_state(folder / 'state.json')
    if state['state'] in ACTIVE:
        with locked(folder / 'owner') as free:
            if free:
                # The supervisor may just have written its final state and exited.
                state = read_state(folder / 'state.json')
                if state['state'] in ACTIVE:
                    state['state'] = 'lost'
    return state


def terminate_game(child, tag):
    if child.poll() is not None:
        return True
    if tag:
        # Wait for the Windows process to exit through WSL interop. Killing
        # only the Linux proxy would leave a window with no owner.
        if not stop_windows(tag):
            return child.poll() is not None
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            return False
    else:
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
    return True


def supervise():
    # This private entry point receives expanded arguments only over stdin.
    packet = json.load(sys.stdin)
    folder = Path(packet['folder'])
    path = folder / 'state.json'
    with locked(folder / 'owner') as owner:
        if not owner:
            return 1
        state = read_state(path)
        tag = packet['tag']
        command = packet['command']
        if tag or os.name == 'nt':
            command.append('-stdout')
            marker = tag or '-zrun-' + uuid.uuid4().hex
            (folder / 'windows.tag').write_text(marker, encoding='ascii')
            command.append(marker)
        child = None
        try:
            if (folder / 'stop').exists():
                state.update(state='stopped')
                return 0
            env = os.environ.copy()
            if state['bridge']:
                with socket.socket() as port:
                    port.bind(('127.0.0.1', 0))
                    state['bridge_port'] = port.getsockname()[1]
                env.update(ZANDRONUM_BRIDGE_PORT=str(state['bridge_port']),
                           ZANDRONUM_BRIDGE_PARENT_PID=str(os.getpid()))
            try:
                child = subprocess.Popen(command, cwd=packet['cwd'], env=env, stdin=subprocess.DEVNULL,
                                         stdout=sys.stdout, stderr=sys.stderr)
            except (OSError, ValueError) as exc:
                state.update(state='failed', launch_error=getattr(exc, 'strerror', None) or 'Invalid launch')
                return 1
            state.update(state='running', pid=child.pid)
            save_state(path, state)
            while child.poll() is None:
                if (folder / 'stop').exists():
                    state.pop('stop_failed', None)
                    state.update(state='stopping')
                    save_state(path, state)
                    if terminate_game(child, tag):
                        state.update(state='stopped', child_exit_code=child.returncode)
                        return 0
                    (folder / 'stop').unlink(missing_ok=True)
                    state.update(state='running', stop_failed=True)
                    save_state(path, state)
                time.sleep(0.1)
            state.pop('stop_failed', None)
            state.update(state='exited' if child.returncode == 0 else 'failed',
                         child_exit_code=child.returncode)
        except OSError:
            state.update(state='failed', supervisor_error='Cannot update instance state.')
        finally:
            if child is not None and child.poll() is None:
                if not terminate_game(child, tag):
                    state.update(state='lost')
            save_state(path, state)
    return 0


def missing_resources(job):
    # The engine can silently skip a missing -file. Check explicit absolute
    # operands at launch, before a user edits the profile or restores a file.
    missing = []
    for flag, value in resources(job.args):
        if any(char in value for char in '*?'):
            continue
        path = Path(value)
        if job.windows_tag and PureWindowsPath(value).is_absolute():
            try:
                path = Path(wslpath('-u', value))
            except Problem:
                missing.append(dict(kind=flag, path=value))
                continue
        if path.is_absolute() and not (path.is_file() or (flag == '-file' and path.is_dir())):
            missing.append(dict(kind=flag, path=value))
    return missing


def start_instance(base, job, report, *, bridge=False):
    missing = missing_resources(job)
    key = uuid.uuid4().hex
    folder = base / key
    folder.mkdir(mode=0o700)
    if missing:
        save_state(folder / 'missing.json', missing)
    state = dict(instance_id=key, profile=job.name, state='starting', bridge=bridge)
    save_state(folder / 'state.json', state)
    packet = dict(folder=str(folder), command=[job.program, *job.args], cwd=str(job.cwd),
                  tag=job.windows_tag)
    flags = dict(start_new_session=True) if os.name == 'posix' else dict(
        creationflags=subprocess.CREATE_NO_WINDOW)
    report.data.update(state)
    try:
        with (folder / 'engine.log').open('ab') as log:
            worker = subprocess.Popen([sys.executable, '-I', str(Path(__file__).resolve()), '__supervise'],
                                      stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, **flags)
        save_state(base / 'current.json', key)
        with worker.stdin:
            worker.stdin.write(json.dumps(packet).encode('ascii'))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            state = read_state(folder / 'state.json')
            if state['state'] != 'starting':
                break
            if worker.poll() is not None:
                state = instance_state(folder)
                if state['state'] == 'lost':
                    report.data.update(state)
                    raise Problem(6, 'SUPERVISOR_FAILED', 'Instance supervisor exited during startup.')
                break
            time.sleep(0.05)
        else:
            raise Problem(6, 'START_TIMEOUT', 'Timed out waiting for game startup.')
    except BaseException:
        (folder / 'stop').touch()
        raise
    report.data.update(state)
    if 'supervisor_error' in state:
        raise Problem(6, 'SUPERVISOR_FAILED', state['supervisor_error'])
    if state['state'] != 'running':
        raise Problem(6, 'LAUNCH_FAILED' if 'launch_error' in state else 'ENGINE_EXITED',
                      state.get('launch_error', 'Game exited during startup. Check zrun logs.'))
    return state


def stop_instance(folder, state, report):
    if state['state'] == 'lost':
        report.data.update(state)
        raise Problem(6, 'INSTANCE_LOST', 'Supervisor unavailable. Check the game window manually.')
    if state['state'] not in ACTIVE:
        return state
    request = folder / 'stop'
    request.touch()
    deadline = time.monotonic() + 16
    while time.monotonic() < deadline:
        state = instance_state(folder)
        if state['state'] == 'lost' or (state.get('stop_failed') and not request.exists()):
            report.data.update(state)
            raise Problem(6, 'STOP_FAILED', 'Cannot confirm game exit. Check the game window.')
        if state['state'] not in ACTIVE:
            return state
        time.sleep(0.1)
    report.data.update(state)
    raise Problem(6, 'STOP_TIMEOUT', 'Still waiting for the game to exit. Check zrun status.')


WINDOWS_TARGET = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$matchesForSession = @(Get-CimInstance Win32_Process -Filter "CommandLine LIKE '% MARKER'")
if ($matchesForSession.Count -gt 1) { throw 'Ambiguous session marker' }
foreach ($entry in $matchesForSession) {
if (!$entry.CommandLine.TrimEnd().EndsWith(' MARKER')) { continue }
$p = Get-Process -Id $entry.ProcessId -ErrorAction SilentlyContinue
if (!$p -or $p.StartTime -gt $entry.CreationDate.AddMilliseconds(1)) { continue }
"""


def windows_fatal(marker, timeout):
    # Zandronum ShowErrorPane appends fatal details to a RichEdit control
    # without writing them to -stdout. Read only the matching game's pane.
    if not re.fullmatch(r'-zrun-[0-9a-f]{32}', marker):
        return None
    script = WINDOWS_TARGET + r"""
if ($p.MainWindowTitle -notlike 'Fatal Error - ZANDRONUM*') { continue }
$window = $p.MainWindowHandle
if ($p.HasExited -or $window -eq [IntPtr]::Zero) { continue }
'Execution could not continue.'
Add-Type -TypeDefinition @'
using System;
using System.Text;
using System.Runtime.InteropServices;
public static class ZrunPane {
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    public static extern IntPtr FindWindowEx(IntPtr parent, IntPtr after, string cls, string title);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    public static extern IntPtr SendMessageTimeout(IntPtr hwnd, uint msg, UIntPtr size, StringBuilder text, uint flags, uint timeout, out UIntPtr result);
}
'@
$view = [ZrunPane]::FindWindowEx($window, [IntPtr]::Zero, 'RichEdit20W', $null)
if ($view -ne [IntPtr]::Zero) {
    $text = New-Object Text.StringBuilder 262144
    $n = [UIntPtr]::Zero
    $null = [ZrunPane]::SendMessageTimeout($view, 13, [UIntPtr][uint32]262144, $text, 2, 1000, [ref]$n)
    $msg = $text.ToString()
    $i = $msg.LastIndexOf('Execution could not continue.')
    if ($i -ge 0) { $msg.Substring($i + 'Execution could not continue.'.Length) }
}
}
"""
    try:
        result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                                 script.replace('MARKER', marker)], capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode and not result.stdout:
        return None
    return result.stdout.decode('utf-8-sig', errors='replace').strip()


def log_tail(folder, count):
    with (folder / 'engine.log').open('rb') as log:
        size = log.seek(0, os.SEEK_END)
        start = max(0, size - 1024 * 1024)
        log.seek(start)
        lines = log.read(1024 * 1024).decode('utf-8', errors='replace').splitlines()
    return lines[-count:], bool(start or len(lines) > count)


SCRIPT_HEADER = re.compile(r'Script (error|warning), "(.+)" line (\d{1,9}):\s*(.*)', re.I)
DIAGNOSTICS = [
    ('ACS_ERROR', re.compile(
        r'Could not find (?:autoloaded )?ACS (?:function|library) |'
        r'Not all the libraries used by .+ could be found\.|'
        r'(?:P_StartScript|P_DoDeferredScripts): Unknown script |'
        r'(?:Runaway|Divide by zero in|Modulus by zero in|Out of stack space in) script |'
        r'Unknown P-Code \d+ in script |Function \d+ in script .+ out of range|'
        r'ACS: (?:I don.t know what .+ is\.|.+ is not an inventory item\.)|'
        r'(?:ExecuteClientScript|SendNetworkString|RequestScriptPuke): Script .+ (?:doesn.t exist|must be )|'
        r'Corrupted stack pointer in ACS VM|Bad script definition encountered', re.I)),
    ('DECORATE_ERROR', re.compile(r'\d+ errors? (?:during actor postprocessing|while parsing DECORATE scripts)|Unknown actor type:', re.I)),
    ('RESOURCE_ERROR', re.compile(
        r"Can't find (?:'|map )|Cannot find |Could not (?:stat |find script lump |open (?:file |IWAD ))|"
        r'Cannot load (?:file |map )|W_AddFile: |IWAD not found|No IWAD found', re.I)),
    ('RESOURCE_WARNING', re.compile(r'Unknown (?:(?:top|bottom|upper|lower|middle|floor|ceiling) )?texture[: ]|'
                                    r'Missing texture |Unknown patch .+ in texture |Invalid data encountered for texture ', re.I)),
    ('ACS_WARNING', re.compile(r'Warning: ACS ', re.I)),
    ('ENGINE_WARNING', re.compile(r'Warning:\s', re.I)),
]
FATAL = re.compile(r'(?:Execution could not continue\.|\*+ DIED WITH FATAL ERROR:|Fatal error(?:\:|$))\s*(.*)', re.I)
MAP_TITLE = re.compile(r'([A-Za-z0-9_+-]{1,8}) - (.+)')
SERVER_TITLE = re.compile(r'\*\*\* ([A-Za-z0-9_+-]{1,8}): (.+) \*\*\*')


class Diagnostics:
    def __init__(self):
        self.errors = []
        self.warnings = []
        self.counts = dict(error_count=0, warning_count=0)
        self.map = None
        self.banner = False
        self.entered = None
        self.pending = None
        self.number = 0
        self.skip_rest = False

    def add(self, code, text, location, **fields):
        warning = code.endswith('_WARNING')
        entries = self.warnings if warning else self.errors
        self.counts['warning_count' if warning else 'error_count'] += 1
        entry = dict(code=code, message=text[:1024], **location, **fields)
        if len(entries) < 50:
            entries.append(entry)
        return entry

    def line(self, raw, *, pane=False):
        if not pane:
            self.number += 1
        location = dict(origin='windows_pane') if pane else dict(origin='log', log_line=self.number)
        text = re.sub(r'\x1c(?:\[[^]]*\]|.)|\x1b\[[0-9;]*m', '', raw).strip(' \t\r\n')
        if not text:
            return
        if text.startswith('\x1d\x1e'):
            self.banner = True
            return
        # G_DoLoadLevel prints the banner before P_SetupLevel. Require a
        # subsequent player/bot event before claiming the map was playable.
        title = MAP_TITLE.fullmatch(text)
        if title and not self.banner and not re.fullmatch(r'MAP\d+|E\d+M\d+|MM[A-Z0-9_]+', title[1], re.I):
            title = None
        self.banner = False
        title = title or SERVER_TITLE.fullmatch(text)
        if title:
            self.map = dict(name=title[1], title=title[2][:256], **location)
            self.entered = self.pending = None
            return
        if self.map and re.fullmatch(r'[^:]{1,128} (?:entered|joined) the game\.', text):
            self.entered = self.entered or self.number
            self.pending = None
            return
        header = SCRIPT_HEADER.fullmatch(text)
        fatal = FATAL.fullmatch(text)
        code = next((code for code, pattern in DIAGNOSTICS if pattern.match(text)), None)
        if self.pending:
            wrapper = self.pending['code'] == 'FATAL_ERROR'
            if wrapper and ((header and header[1].lower() == 'error') or (code and code.endswith('_ERROR'))):
                # The generic fatal heading and its specific cause are one error.
                self.counts['error_count'] -= 1
                if self.errors and self.errors[-1] is self.pending:
                    self.errors.pop()
            elif not (header or fatal or code):
                self.pending['message'] = text[:1024]
                self.pending = None
                return
            self.pending = None
        if header:
            severity, source, line, detail = header.groups()
            if re.search(r'(?:^|[:/\\])decorate(?:\..*)?$|\.dec$|[:/\\]actors[/\\]', source, re.I):
                kind = 'DECORATE'
            elif source.lower().endswith('.acs'):
                kind = 'ACS'
            else:
                kind = 'SCRIPT'
            issue = self.add(f'{kind}_{severity.upper()}', detail or text, location,
                             source=source[:512], line=int(line))
            if not detail:
                self.pending = issue
        elif fatal:
            issue = self.add('FATAL_ERROR', fatal[1] or text, location)
            if not fatal[1]:
                self.pending = issue
        elif code:
            self.add(code, text, location)

    def read(self, stream, live):
        # Read a finite snapshot even for a noisy running game. Revisit a
        # partial last line on the next poll, including split UTF-8 sequences.
        end = os.fstat(stream.fileno()).st_size
        while stream.tell() < end:
            start = stream.tell()
            raw = stream.readline(min(65536, end - start))
            if not raw:
                break
            complete = raw.endswith(b'\n')
            if self.skip_rest:
                self.skip_rest = not complete
                continue
            if live and not complete and len(raw) < 65536:
                stream.seek(start)
                break
            # Do not interpret the middle of a long line as a new message.
            self.skip_rest = not complete
            self.line(raw.decode('utf-8', errors='replace'))


def diagnose(folder, wait, report):
    scan = Diagnostics()
    deadline = time.monotonic() + wait
    marker = folder / 'windows.tag'
    probe_at = 0
    missing = folder / 'missing.json'
    if missing.is_file():
        for item in json.loads(missing.read_text(encoding='utf-8')):
            scan.add('RESOURCE_ERROR', f"Missing {item['kind']} at launch: {item['path']}",
                     dict(origin='launch'), **item)
    with (folder / 'engine.log').open('rb') as stream:
        while True:
            state = instance_state(folder)
            live = state['state'] in ACTIVE
            scan.read(stream, live)
            now = time.monotonic()
            if live and marker.is_file() and now >= probe_at and (not wait or now < deadline):
                timeout = min(5, max(0.1, deadline - now)) if wait else 5
                pane = windows_fatal(marker.read_text(encoding='ascii'), timeout)
                report.data['windows_pane'] = 'unavailable' if pane is None else 'fatal' if pane else 'clear'
                if pane:
                    scan.pending = None
                    for line in pane.splitlines():
                        scan.line(line, pane=True)
                    scan.pending = None
                probe_at = time.monotonic() + 3
                state = instance_state(folder)
                live = state['state'] in ACTIVE
                scan.read(stream, live)
            remaining = deadline - time.monotonic()
            if scan.errors or scan.entered or not live or state['state'] == 'stopping' or remaining <= 0:
                break
            time.sleep(min(0.25, remaining))
    ready = bool(scan.entered and state['state'] == 'running' and not scan.errors)
    report.data.update(state, map=scan.map, map_loaded=bool(scan.entered), ready=ready,
                       entered_log_line=scan.entered, warnings=scan.warnings, **scan.counts,
                       diagnostics_truncated=any(n > 50 for n in scan.counts.values()))
    report.data['errors'].extend(scan.errors)
    label = scan.map['name'] if scan.map else 'no map observed'
    report.info(f"{state['profile']}  {state['state']}  {label}  ready={ready}")
    report.info(f"{scan.counts['error_count']} errors, {scan.counts['warning_count']} warnings")
    for warning in scan.warnings:
        where = (f"{warning['source']}:{warning['line']}" if 'source' in warning
                 else f"log line {warning['log_line']}" if 'log_line' in warning else warning['origin'])
        report.info(f"  {warning['code']}  {where}  {warning['message']}")
    if scan.errors:
        return 7
    if state['state'] == 'lost':
        raise Problem(6, 'INSTANCE_LOST', 'Supervisor unavailable. Check the game window manually.')
    if state['state'] == 'failed':
        if 'supervisor_error' in state:
            raise Problem(6, 'SUPERVISOR_FAILED', state['supervisor_error'])
        if 'launch_error' in state:
            raise Problem(6, 'LAUNCH_FAILED', state['launch_error'])
        raise Problem(6, 'ENGINE_EXITED', 'Engine exited with an error.')
    if wait and not ready:
        if not live or state['state'] == 'stopping':
            raise Problem(8, 'GAME_ENDED', 'The game is no longer running.')
        raise Problem(8, 'READY_TIMEOUT', 'No confirmed map entry before the deadline.')
    return 0


def require_running(folder):
    state = instance_state(folder)
    if state['state'] != 'running':
        raise Problem(6, 'INSTANCE_NOT_RUNNING', 'The selected instance is not running.')
    return state


def bridge_command(folder, state, command, wait, *, capture=False):
    """Use the hooks engine's loopback protocol. Never replay a sent command."""
    if not state.get('bridge'):
        raise Problem(6, 'BRIDGE_DISABLED', 'Start a native hooks engine with zrun start --bridge.')
    port = state['bridge_port']
    deadline = time.monotonic() + wait

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError
        return seconds

    def messages(sock):
        buffer = bytearray()
        while True:
            sock.settimeout(remaining())
            chunk = sock.recv(65536)
            if not chunk:
                raise ConnectionError
            buffer.extend(chunk)
            if len(buffer) > 1024 * 1024:
                raise ValueError
            while b'\n' in buffer:
                end = buffer.index(10)
                item = json.loads(buffer[:end].decode('utf-8', errors='replace'))
                del buffer[:end + 1]
                if not isinstance(item, dict):
                    raise ValueError
                yield item

    sent = False
    try:
        while True:
            require_running(folder)
            try:
                sock = socket.create_connection(('127.0.0.1', port), timeout=remaining())
                break
            except ConnectionRefusedError:
                time.sleep(min(0.2, remaining()))
        with sock:
            replies = messages(sock)
            hello = next(replies)
            if (hello.get('v') != 1 or hello.get('t') != 'hello' or hello.get('engine') != 'zandronum'
                    or hello.get('pid') != state['pid'] or not isinstance(hello.get('caps'), list)
                    or 'cmd' not in hello['caps']):
                raise Problem(6, 'BRIDGE_MISMATCH', 'Bridge did not identify the expected game process.')
            require_running(folder)
            nonce = uuid.uuid4().hex
            start, end = f'ZRUN_BEGIN_{nonce}', f'ZRUN_END_{nonce}'
            # A screenshot acknowledges itself by writing a complete PNG.
            # Echo markers would otherwise be rendered on top of the HUD.
            text = command if capture else f'echo {start}; {command}; echo {end}'
            packet = dict(v=1, t='cmd', text=text)
            sock.settimeout(remaining())
            sent = True
            sock.sendall((json.dumps(packet, ensure_ascii=False, separators=(',', ':')) + '\n').encode())
            if capture:
                return []
            output = []
            size = 0
            collecting = False
            for reply in replies:
                remaining()
                text = reply.get('text')
                if reply.get('t') != 'out' or not isinstance(text, str):
                    continue
                if text.strip() == start:
                    collecting = True
                elif collecting and text.strip() == end:
                    return ''.join(output).splitlines()
                elif collecting:
                    size += len(text)
                    if size > 1024 * 1024:
                        raise Problem(6, 'REPLY_TOO_LARGE', 'Console output exceeded the response limit.')
                    output.append(text)
    except Problem:
        raise
    except (OSError, ValueError, TypeError) as exc:
        if sent:
            raise Problem(6, 'COMMAND_UNCONFIRMED', 'No complete reply. The command may have run.') from exc
        raise Problem(6, 'BRIDGE_UNAVAILABLE', 'Check the hooks engine and startup logs, or increase --wait.') from exc


def windows_capture(marker, timeout):
    if not re.fullmatch(r'-zrun-[0-9a-f]{32}', marker):
        raise Problem(6, 'INVALID_MARKER', 'Invalid game instance marker.')
    # PrintWindow can return the startup console after rendering has begun.
    # Request a fresh frame of just the matched window, never the desktop.
    script = WINDOWS_TARGET + r"""
if ($p.MainWindowTitle -like 'Fatal Error - ZANDRONUM*') { throw 'Check zrun diagnose' }
$window = $p.MainWindowHandle
if ($p.HasExited -or $window -eq [IntPtr]::Zero) { continue }
$metadata = "$env:SystemRoot\System32\WinMetadata"
$null = [Reflection.Assembly]::LoadWithPartialName("System.Runtime.WindowsRuntime")
$refs = @("System.Runtime.WindowsRuntime.dll", "System.Runtime.dll",
          "System.Runtime.InteropServices.WindowsRuntime.dll",
          "$metadata\Windows.Graphics.winmd", "$metadata\Windows.Foundation.winmd",
          "$metadata\Windows.Storage.winmd")
$source = @'
using System;
using System.Runtime.InteropServices;
using System.Runtime.InteropServices.WindowsRuntime;
using Windows.Graphics.Capture;
using Windows.Graphics.DirectX;
using Windows.Graphics.DirectX.Direct3D11;
using Windows.Graphics.Imaging;
using Windows.Storage.Streams;

public static class ZrunCapture {
    [ComImport, Guid("3628E81B-3CAC-4C60-B7F4-23CE0E0C3356"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface CaptureInterop {
        IntPtr CreateForWindow(IntPtr window, ref Guid iid);
    }
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("d3d11.dll")] static extern int D3D11CreateDevice(IntPtr adapter, int driver, IntPtr software,
        uint flags, IntPtr levels, uint count, uint sdk, out IntPtr device, IntPtr level, IntPtr context);
    [DllImport("d3d11.dll")] static extern int CreateDirect3D11DeviceFromDXGIDevice(IntPtr dxgi, out IntPtr device);

    static IDirect3DDevice Device() {
        IntPtr d3d, dxgi, device;
        Guid iid = new Guid("54EC77FA-1377-44E6-8C32-88FD5F44C84C");
        Marshal.ThrowExceptionForHR(D3D11CreateDevice(IntPtr.Zero, 1, IntPtr.Zero, 32, IntPtr.Zero, 0, 7,
                                                    out d3d, IntPtr.Zero, IntPtr.Zero));
        Marshal.ThrowExceptionForHR(Marshal.QueryInterface(d3d, ref iid, out dxgi));
        Marshal.ThrowExceptionForHR(CreateDirect3D11DeviceFromDXGIDevice(dxgi, out device));
        return (IDirect3DDevice)Marshal.GetObjectForIUnknown(device);
    }

    static void Await(Windows.Foundation.IAsyncInfo op) {
        while (op.Status == Windows.Foundation.AsyncStatus.Started) System.Threading.Thread.Sleep(5);
    }
    public static byte[] Capture(IntPtr hwnd, uint pid) {
        uint owner;
        var factory = (CaptureInterop)WindowsRuntimeMarshal.GetActivationFactory(typeof(GraphicsCaptureItem));
        var iid = new Guid("79C3F95B-31F7-4EC2-A464-632EF5D30760");
        if (IsIconic(hwnd) || GetWindowThreadProcessId(hwnd, out owner) == 0 || owner != pid)
            throw new Exception("No game window");
        var item = (GraphicsCaptureItem)Marshal.GetObjectForIUnknown(factory.CreateForWindow(hwnd, ref iid));
        using (var device = Device())
        using (var pool = Direct3D11CaptureFramePool.CreateFreeThreaded(device, DirectXPixelFormat.B8G8R8A8UIntNormalized, 2, item.Size))
        using (var session = pool.CreateCaptureSession(item)) {
            session.StartCapture();
            bool warm = false;
            for (int i = 0; i < 120; i++) {
                System.Threading.Thread.Sleep(20);
                using (var frame = pool.TryGetNextFrame()) {
                    if (frame == null) continue;
                    if (!warm) { warm = true; continue; }
                    var copy = SoftwareBitmap.CreateCopyFromSurfaceAsync(frame.Surface);
                    Await(copy);
                    using (var bitmap = copy.GetResults())
                    using (var stream = new InMemoryRandomAccessStream()) {
                        var create = BitmapEncoder.CreateAsync(BitmapEncoder.PngEncoderId, stream);
                        Await(create);
                        var encoder = create.GetResults();
                        encoder.SetSoftwareBitmap(bitmap);
                        var flush = encoder.FlushAsync();
                        Await(flush);
                        flush.GetResults();
                        using (var reader = new DataReader(stream.GetInputStreamAt(0))) {
                            var load = reader.LoadAsync((uint)stream.Size);
                            Await(load);
                            byte[] data = new byte[load.GetResults()];
                            reader.ReadBytes(data);
                            return data;
                        }
                    }
                }
            }
        }
        throw new TimeoutException();
    }
}
'@
$cp = New-Object System.CodeDom.Compiler.CompilerParameters
$cp.GenerateInMemory = $true
$cp.ReferencedAssemblies.AddRange([string[]]$refs)
$provider = New-Object Microsoft.CSharp.CSharpCodeProvider
$result = $provider.CompileAssemblyFromSource($cp, $source)
if ($result.Errors.HasErrors) { throw ($result.Errors | Out-String) }
$capture = $result.CompiledAssembly.GetType("ZrunCapture")
if ($p.HasExited) { throw 'Game ended' }
$data = $capture::Capture($window, $p.Id)
if ($p.HasExited) { throw 'Game ended' }
[Console]::OpenStandardOutput().Write($data,0,$data.Length)
}
"""
    try:
        result = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                                 script.replace('MARKER', marker)], capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Problem(6, 'CAPTURE_FAILED', 'Windows Graphics Capture did not respond.') from exc
    if result.returncode or not result.stdout:
        raise Problem(6, 'CAPTURE_FAILED', 'No fresh game frame. Check the desktop, window and capture support.')
    return result.stdout


def png_size(path):
    if not path.is_file() or path.stat().st_size < 45:
        return None
    with path.open('rb') as image:
        header = image.read(24)
        image.seek(-12, os.SEEK_END)
        if (header[:16] == b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'
                and image.read() == b'\x00\x00\x00\x00IEND\xaeB\x60\x82'):
            return int.from_bytes(header[16:20], 'big'), int.from_bytes(header[20:24], 'big')
    return None


def screenshot(folder, state, wait, report):
    path = folder / f'shot-{uuid.uuid4().hex}.png'
    if state.get('bridge'):
        target = path.as_posix()
        if re.search(r'[";\x00-\x1f]', target):
            raise Problem(6, 'CAPTURE_FAILED', 'Use a simple ZRUN_STATE_DIR for engine screenshots.')
        deadline = time.monotonic() + wait
        bridge_command(folder, state, f'screenshot "{target}"', wait, capture=True)
        while not png_size(path) and time.monotonic() < deadline:
            require_running(folder)
            time.sleep(0.05)
    elif (folder / 'windows.tag').is_file():
        marker = (folder / 'windows.tag').read_text(encoding='ascii')
        data = windows_capture(marker, wait)
        require_running(folder)
        with path.open('xb') as image:
            image.write(data)
    else:
        raise Problem(6, 'CAPTURE_UNSUPPORTED', 'Use a Windows game or a native --bridge instance.')
    size = png_size(path)
    if not size:
        raise Problem(6, 'CAPTURE_FAILED', 'No complete PNG received. Check screenshot_type and engine logs.')
    report.data.update(path=str(path), width=size[0], height=size[1])
    report.info(str(path))
    return 0


def runtime_action(folder, opts, report):
    state = require_running(folder)
    report.data.update(state)
    with locked(folder / 'interaction') as free:
        if not free:
            raise Problem(6, 'INSTANCE_BUSY', 'Another runtime request is in progress.')
        if opts.action == 'console':
            lines = bridge_command(folder, state, opts.name.strip(), opts.wait or 10)
            report.data['lines'] = lines
            for line in lines:
                report.info(line)
            if any(line.startswith(('Unknown command "', 'No map ')) for line in lines):
                raise Problem(6, 'COMMAND_REJECTED', 'Engine rejected the command. Check the reply.')
            return 0
        return screenshot(folder, state, opts.wait or 10, report)


def manage(action, name, opts, root, path, report):
    base = instance_dir(root)
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked(base / 'command') as acquired:
        if not acquired:
            raise Problem(6, 'INSTANCE_BUSY', 'Another instance operation is in progress.')
        current = base / 'current.json'
        latest = json.loads(current.read_text(encoding='utf-8')) if current.exists() else None
        key = latest if action == 'start' else name or latest
        if key is not None and (not isinstance(key, str) or not re.fullmatch('[a-f0-9]{32}', key)
                                or not (base / key / 'state.json').is_file()):
            raise Problem(6, 'UNKNOWN_INSTANCE', 'Unknown instance ID for this project.')
        if not key and action != 'start':
            if action == 'status':
                report.data.update(state='none', instance_id=None)
                report.info('No managed instance.')
                return 0
            raise Problem(6, 'UNKNOWN_INSTANCE', 'No managed instance for this project.')
        folder = base / key if key else None
        if action not in ('diagnose', 'console', 'screenshot'):
            return control_instance(action, name, opts, root, path, report, folder, key == latest)
    # Pin the requested instance before polling. Never block stop or restart.
    if action == 'diagnose':
        return diagnose(folder, opts.wait or 0, report)
    return runtime_action(folder, opts, report)


def control_instance(action, name, opts, root, path, report, folder, current):
    state = instance_state(folder) if folder else {}
    if action == 'start':
        if state.get('state') in ACTIVE:
            report.data.update(state)
            raise Problem(6, 'ALREADY_RUNNING', 'A game is already running. Use zrun restart.')
    if action == 'logs':
        report.data.update(state)
        lines, truncated = log_tail(folder, opts.tail or 100)
        report.data.update(lines=lines, truncated=truncated)
        for line in lines:
            report.info(line)
        return 0
    if action == 'stop':
        state = stop_instance(folder, state, report)
    if action in ('start', 'restart'):
        if action == 'restart' and not current:
            raise Problem(6, 'NOT_CURRENT', 'Only the latest instance can be restarted.')
        profiles, pairs, default = read_config(path)
        profile = state['profile'] if action == 'restart' else name or default
        if profile in pairs:
            raise Problem(3, 'COMPOUND_UNSUPPORTED', 'Use a single profile for background sessions.')
        if profile not in profiles:
            raise Problem(3, 'UNKNOWN_PROFILE' if profile else 'PROFILE_REQUIRED',
                          'Choose an available profile. See zrun list.')
        bridge = opts.bridge or (action == 'restart' and state.get('bridge', False))
        override = os.environ.get('ZANDRONUM_EXE') if bridge else None
        output, commands, job = plan(root, profiles[profile], False, engine_override=override)
        if bridge and job.windows_tag:
            raise Problem(4, 'BRIDGE_PLATFORM', 'Use a native hooks engine via ZANDRONUM_EXE for --bridge.')
        if job.windows_tag and not shutil.which('powershell.exe'):
            raise Problem(4, 'MISSING_TOOL', 'WSL needs powershell.exe to stop the Windows game.')
        if action == 'restart' and not executable(root, job.program):
            raise Problem(4, 'MISSING_ENGINE', 'Check the engine path and execute permission', path=job.program)
        if opts.build and not commands:
            raise Problem(3, 'NO_BUILD', 'No build steps configured.')
        if not opts.build and (not output.is_file() or not output.stat().st_size):
            raise Problem(4, 'MISSING_OUTPUT', f'Build output missing or empty: {output}', path=str(output))
        if action == 'restart':
            stop_instance(folder, state, report)
            report.data['previous_instance_id'] = folder.name
        report.data.update(profile=profile, built=False)
        if opts.build:
            build(root, commands, report)
            if not output.is_file() or not output.stat().st_size:
                raise Problem(5, 'MISSING_OUTPUT', f'Build output missing or empty: {output}', path=str(output))
            report.data['built'] = True
        state = start_instance(instance_dir(root), job, report, bridge=bridge)
    report.data.update(state)
    report.info(f"{state['instance_id']}  {state['profile']}  {state['state']}")
    return 0


def project(args, report):
    parser = Parser(prog='zrun', description=__doc__, allow_abbrev=False,
        epilog='Default: build and launch. Use zrun play --help for standalone files.')
    parser.add_argument('action', nargs='?', help='build, run, list, which (find engine), check (preview), doctor, play, start, status, logs, stop, restart, diagnose, console, screenshot, or a profile name')
    parser.add_argument('name', nargs='?', help='Profile, instance ID or quoted console command')
    parser.add_argument('-C', '--directory', help='Directory to search (default: current directory)')
    parser.add_argument('--file', nargs='?', help='Search ancestors of this editor file first')
    parser.add_argument('-c', '--configuration', help='Select a profile or compound by name')
    parser.add_argument('--bridge', action='store_true', help='Use a native Zandronum MCP hooks engine for runtime commands')
    parser.add_argument('--build', action='store_true', help='Build before start or restart')
    parser.add_argument('--id', help='Target a specific instance with console')
    parser.add_argument('--wait', type=float, help='Timeout for diagnose, console or screenshot, in seconds')
    parser.add_argument('--tail', type=int, help='Lines to show with logs (default 100)')
    parser.add_argument('--all', action='store_true', help='Check every profile with doctor')
    parser.add_argument('--delay', type=float, default=2, help='Host startup delay in seconds')
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument('--check', action='store_true', help='Preview without building or launching')
    flags.add_argument('--build-only', action='store_true')
    flags.add_argument('--build-and-run', action='store_true')
    opts = parse(parser, args, report)
    if not 0 <= opts.delay <= 300:
        parser.error('--delay must be between 0 and 300')
    action = opts.action
    name = opts.name
    if action not in ('list', 'which', 'build', 'run', 'check', 'doctor', *INSTANCE_COMMANDS):
        if name:
            parser.error('Unexpected second profile name.')
        action, name = None, action
    if opts.check or opts.build_only or opts.build_and_run:
        if action:
            parser.error('Use one mode at a time.')
        action = 'check' if opts.check else 'build' if opts.build_only else None
    if (name and opts.configuration) or (action in ('list', 'which') and (name or opts.configuration)):
        parser.error('Unexpected profile selection.')
    if opts.all and (action != 'doctor' or name or opts.configuration):
        parser.error('Use --all with doctor and no profile name.')
    if opts.bridge and action not in ('start', 'restart'):
        parser.error('Use --bridge with start or restart.')
    if opts.build and action not in ('start', 'restart'):
        parser.error('Use --build with start or restart.')
    if opts.wait is not None and (action not in ('diagnose', 'console', 'screenshot') or not 0 < opts.wait <= 3600):
        parser.error('Use --wait with diagnose, console or screenshot and a timeout up to 3600 seconds.')
    if action in INSTANCE_COMMANDS and name == '':
        parser.error('Use a nonempty instance ID, profile or command.')
    if action == 'console':
        if (not name or not name.strip() or len(name.encode()) > 1024 or '//' in name
                or re.search(r'[\x00-\x1f;]', name) or name.count('"') % 2):
            parser.error('Pass a single quoted console command without comments or separators.')
        if opts.id is not None and not opts.id:
            parser.error('Use a nonempty instance ID.')
        name = opts.id
    elif opts.id is not None:
        parser.error('Use --id with console.')
    if opts.tail is not None and (action != 'logs' or not 1 <= opts.tail <= 10000):
        parser.error('Use logs --tail with a count between 1 and 10000.')
    if opts.configuration and action in INSTANCE_COMMANDS and action != 'start':
        parser.error('Use an instance ID instead of a profile.')
    report.data['command'] = action or 'build-and-run'
    if action == 'which':
        root = Path(opts.directory or Path.cwd()).expanduser().resolve()
        job = engine(root, 'which', None, [])
        if not executable(root, job.program):
            raise Problem(4, 'MISSING_ENGINE', f'Cannot execute {job.program}', path=job.program)
        report.data.update(program=job.program)
        report.info(job.program)
        return 0
    root, path = find_project(opts.file, opts.directory or Path.cwd(), managed=action in INSTANCE_COMMANDS)
    report.data.update(project=str(root), config=str(path) if path else None)
    if path is None and action in ('start', 'restart'):
        raise Problem(3, 'PROJECT_NOT_FOUND', 'Restore the project configuration before launching.')
    if action in INSTANCE_COMMANDS:
        return manage(action, name or opts.configuration, opts, root, path, report)
    profiles, pairs, default = read_config(path)
    report.info(f'Project: {root}\nConfig: {path}')
    if action == 'list':
        report.data.update(default=default, profiles=list(profiles), compounds=pairs)
        for key in [*profiles, *pairs]:
            suffix = ' -> ' + ' + '.join(pairs[key]) if key in pairs else ''
            report.info(('* ' if key == default else '  ') + key + suffix)
        return 0
    if opts.all:
        status = 0
        builds = {}
        for key in profiles:
            try:
                output, commands, jobs = select_plan(root, profiles, pairs, key, False, preview=True)
                builds[key] = output, commands
                doctor(report, root, output, commands, jobs, brief=True)
            except Problem as exc:
                report.data['errors'].append(dict(exc.error, profile=key))
                status = status or exc.status
            except (ValueError, OSError) as exc:
                report.data['errors'].append(dict(code='INVALID_CONFIG', profile=key, message=str(exc)))
                status = 3
        for key, (host, client) in pairs.items():
            if host in builds and client in builds and builds[host] != builds[client]:
                report.data['errors'].append(dict(code='COMPOUND_MISMATCH', profile=key,
                    message='Host and client must share the same build and output.'))
                status = 3
        return status or (4 if report.data['errors'] else 0)
    name = name or opts.configuration or default
    if not name:
        raise Problem(3, 'PROFILE_REQUIRED', 'Select a profile with -c NAME. See zrun list.')
    report.data['profile'] = name
    if name not in profiles and name not in pairs:
        raise Problem(3, 'UNKNOWN_PROFILE', f'Unknown profile {name}. See zrun list.')
    output, commands, jobs = select_plan(root, profiles, pairs, name, action == 'build',
                                         preview=action in ('check', 'doctor'))
    report.data.update(output=str(output), build_steps=len(commands))
    report.info(f'Output: {output}')
    if action == 'doctor':
        doctor(report, root, output, commands, jobs)
        return 4 if report.data['errors'] else 0
    if action == 'check':
        report.data['dependencies_checked'] = False
        report.info('Preview only. Use zrun doctor to check dependencies.')
        report.data['engines'] = [dict(profile=j.name, program=j.program, cwd=str(j.cwd)) for j in jobs]
        report.info(f'Build steps: {len(commands)}')
        for job in jobs:
            report.info(f'{job.name}: {job.program} (cwd {job.cwd})')
        return 0
    if action != 'run':
        build(root, commands, report)
    if not output.is_file() or not output.stat().st_size:
        raise Problem(4 if action == 'run' else 5, 'MISSING_OUTPUT',
                      f'Build output missing or empty: {output}', path=str(output))
    report.data['built'] = action != 'run'
    return run_engine(jobs, opts.delay, report) if jobs else 0


def main():
    args = sys.argv[1:]
    split = args.index('--') if '--' in args else len(args)
    report = Report('--json' in args[:split])
    report.data['platform'] = host_platform()
    args = [arg for arg in args[:split] if arg != '--json'] + args[split:]
    try:
        status = play(args[1:], report) if args[:1] == ['play'] else project(args, report)
    except Problem as exc:
        report.data['errors'].append(exc.error)
        status = exc.status
    except (ValueError, OSError) as exc:
        report.data['errors'].append(dict(code='INVALID_CONFIG', message=str(exc)))
        status = 3
    except (KeyboardInterrupt, SystemExit) as exc:
        if isinstance(exc, SystemExit) and not exc.code:
            return report.finish(0)
        status = exc.code if isinstance(exc, SystemExit) else 130
        report.data['errors'].append(dict(code='INTERRUPTED', message='Session interrupted.'))
    return report.finish(status)


if __name__ == '__main__':
    sys.exit(supervise() if sys.argv[1:] == ['__supervise'] else main())
