#!/usr/bin/env python3
"""Build and launch Zandronum mods from any editor or terminal."""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import signal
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


def find_project(file_path=None, directory=None):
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
        for platform in ('linux', 'windows', 'macos'):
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


def engine(root, name, program, args, *, preview=False):
    if not program:
        raise ValueError(f'{name} needs a program.')
    # Override the archived video setting before the first frame.
    args = [*args, '+set', 'fullscreen', '0']
    linux = sys.platform.startswith('linux')
    if linux and (re.match(r'^[A-Za-z]:[\\/]', program) or program.startswith('\\\\')):
        try:
            program = wslpath('-u', program)
        except Problem as exc:
            if not preview:
                raise
            return Launch(name, program, args, PureWindowsPath(program).parent,
                          '-zrun-' + uuid.uuid4().hex, program_error=exc)
    if '/' in program or '\\' in program:
        program = project_path(program, root)
    else:
        program = shutil.which(program) or program
    if linux and program.lower().endswith('.exe'):
        if not preview:
            args = [wslpath('-w', arg) if arg.startswith('/') else arg for arg in args]
        return Launch(name, program, args, Path(program).parent, '-zrun-' + uuid.uuid4().hex)
    return Launch(name, program, args, root)


def plan(root, profile, build_only, *, preview=False):
    platform = {'win32': 'windows', 'darwin': 'macos'}.get(sys.platform, 'linux')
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
    program = expand(profile.get('program', ''), variables)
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
            $child.Kill()
            $child.WaitForExit()
        }}
    }}
    """
    try:
        subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                       timeout=10, check=True, stdout=sys.stderr)
    except (OSError, subprocess.SubprocessError):
        print('zrun: Windows cleanup failed. Check the game window.', file=sys.stderr)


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
    parser.add_argument('--engine', default='zandronum', help='Executable path or name on PATH')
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
    job = engine(Path.cwd(), 'play', os.path.expanduser(opts.engine), params)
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


def project(args, report):
    parser = Parser(prog='zrun', description=__doc__, allow_abbrev=False,
        epilog='Default: build and launch. Use zrun play --help for standalone files.')
    parser.add_argument('action', nargs='?', help='build, run, list, check (preview), doctor (verify dependencies), play, or a profile name')
    parser.add_argument('name', nargs='?', help='Profile or compound for build, run, check or doctor')
    parser.add_argument('-C', '--directory', help='Directory to search (default: current directory)')
    parser.add_argument('--file', nargs='?', help='Search ancestors of this editor file first')
    parser.add_argument('-c', '--configuration', help='Select a profile or compound by name')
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
    if action not in ('list', 'build', 'run', 'check', 'doctor'):
        if name:
            parser.error('Unexpected second profile name.')
        action, name = None, action
    if opts.check or opts.build_only or opts.build_and_run:
        if action:
            parser.error('Use one mode at a time.')
        action = 'check' if opts.check else 'build' if opts.build_only else None
    if (name and opts.configuration) or (action == 'list' and (name or opts.configuration)):
        parser.error('Unexpected profile selection.')
    if opts.all and (action != 'doctor' or name or opts.configuration):
        parser.error('Use --all with doctor and no profile name.')
    report.data['command'] = action or 'build-and-run'
    root, path = find_project(opts.file, opts.directory or Path.cwd())
    report.data.update(project=str(root), config=str(path))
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
    sys.exit(main())
