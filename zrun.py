#!/usr/bin/env python3
"""Build and launch Zandronum mods from any editor or terminal."""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid

LAUNCHER = Path(__file__).resolve().parent
MARKERS = ('zandronum.json', '.vscode/zandronum.json', 'cbins_config.json')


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
    raise ValueError('No Zandronum project found. Open a file inside the mod, or add zandronum.json to its root.')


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
    cwd: Path
    windows_tag: str = ""


def wslpath(flag, path):
    result = subprocess.run(['wslpath', flag, path], text=True, capture_output=True)
    if result.returncode or not result.stdout.strip():
        raise ValueError(f'WSL could not convert path: {path}')
    return result.stdout.rstrip('\r\n')


def engine(root, name, program, args):
    if not program:
        raise ValueError(f'{name} needs a program.')
    # Override the archived video setting before the first frame.
    args = [*args, '+set', 'fullscreen', '0']
    linux = sys.platform.startswith('linux')
    if linux and re.match(r'^[A-Za-z]:[\\/]', program):
        program = wslpath('-u', program)
    if '/' in program or '\\' in program:
        program = project_path(program, root)
    else:
        program = shutil.which(program) or program
    if linux and program.lower().endswith('.exe'):
        args = [wslpath('-w', arg) if arg.startswith('/') else arg for arg in args]
        return Launch(name, program, args, Path(program).parent, '-zrun-' + uuid.uuid4().hex)
    return Launch(name, program, args, root)


def plan(root, profile, build_only):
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
    return Path(output), commands, engine(root, profile['name'], program, args)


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
                       timeout=10, check=True)
    except (OSError, subprocess.SubprocessError):
        print('zrun: Windows cleanup failed. Check the game window.', file=sys.stderr)


def launch(jobs, delay):
    processes = []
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
                    raise ValueError(f'Host exited before client startup (status {code}).')
            print(f'Starting {job.name}', flush=True)
            deferred = True
            if not stopped:
                command = [job.program, *job.args]
                if job.windows_tag:
                    command.append(job.windows_tag)
                processes.append(subprocess.Popen(command, cwd=job.cwd))
            deferred = False
            if stopped:
                return stopped
        if len(processes) == 1:
            return processes[0].wait()
        host, client = processes
        while client.poll() is None:
            if host.poll() is not None:
                raise ValueError(f'Host exited during the session (status {host.returncode}).')
            time.sleep(0.1)
        return client.returncode
    finally:
        deferred = True
        try:
            for job, process in zip(jobs, processes):
                if job.windows_tag and (stopped or process.poll() is None):
                    stop_windows(job.windows_tag)
            for process in reversed(processes):
                if process.poll() is None:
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


def play(args):
    parser = argparse.ArgumentParser(prog='zrun play', description='Launch existing files in load order.')
    parser.add_argument('--engine', default='zandronum', help='Executable path or name on PATH')
    parser.add_argument('--iwad', required=True, type=Path)
    parser.add_argument('--map')
    parser.add_argument('files', nargs='+', type=Path)
    opts = parser.parse_args(args)
    files = [p.expanduser().resolve() for p in [opts.iwad, *opts.files]]
    for path in files:
        if not path.is_file():
            raise ValueError(f'Missing file: {path}')
    params = ['-iwad', str(files[0]), '-file', *map(str, files[1:])]
    if opts.map:
        params.extend(['+map', opts.map])
    return launch([engine(Path.cwd(), 'play', os.path.expanduser(opts.engine), params)], 0)


def project(args):
    parser = argparse.ArgumentParser(prog='zrun', description=__doc__,
        epilog='Default: build and launch. Use zrun play --help for standalone files.')
    parser.add_argument('action', nargs='?', help='build, run, list, check, play, or a profile name')
    parser.add_argument('name', nargs='?', help='Profile or compound for build, run or check')
    parser.add_argument('-C', '--directory', help='Directory to search (default: current directory)')
    parser.add_argument('--file', nargs='?', help='Search ancestors of this editor file first')
    parser.add_argument('-c', '--configuration', help='Select a profile or compound by name')
    parser.add_argument('--delay', type=float, default=2, help='Host startup delay in seconds')
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument('--check', action='store_true', help='Preview without building or launching')
    flags.add_argument('--build-only', action='store_true')
    flags.add_argument('--build-and-run', action='store_true')
    opts = parser.parse_args(args)
    if not 0 <= opts.delay <= 300:
        parser.error('--delay must be between 0 and 300')
    action = opts.action
    name = opts.name
    if action not in ('list', 'build', 'run', 'check'):
        if name:
            parser.error('Unexpected second profile name.')
        action, name = None, action
    if opts.check or opts.build_only or opts.build_and_run:
        if action:
            parser.error('Use one mode at a time.')
        action = 'check' if opts.check else 'build' if opts.build_only else None
    if (name and opts.configuration) or (action == 'list' and (name or opts.configuration)):
        parser.error('Unexpected profile selection.')
    root, path = find_project(opts.file, opts.directory or Path.cwd())
    profiles, pairs, default = read_config(path)
    print(f'Project: {root}\nConfig: {path}', flush=True)
    if action == 'list':
        for key in [*profiles, *pairs]:
            suffix = ' -> ' + ' + '.join(pairs[key]) if key in pairs else ''
            print(('* ' if key == default else '  ') + key + suffix)
        return 0
    name = name or opts.configuration or default
    if name not in profiles and name not in pairs:
        raise ValueError('Select a profile with -c NAME. See zrun list.')
    plans = [plan(root, profiles[key], action == 'build') for key in pairs.get(name, [name])]
    output, commands, _ = plans[0]
    if any(p[:2] != plans[0][:2] for p in plans):
        raise ValueError('Host and client must share the same build and output.')
    jobs = [job for _, _, job in plans if job]
    print(f'Output: {output}', flush=True)
    if action == 'check':
        print(f'Build steps: {len(commands)}')
        for job in jobs:
            print(f'{job.name}: {job.program} (cwd {job.cwd})')
        return 0
    if action != 'run':
        if not commands:
            raise ValueError('No build steps. Use zrun run for an existing package.')
        for index, command in enumerate(commands, 1):
            print(f'Build {index}/{len(commands)}', flush=True)
            code = subprocess.run(command, cwd=root).returncode
            if code:
                raise ValueError(f'Build step {index} failed (status {code}).')
    if not output.is_file() or not output.stat().st_size:
        raise ValueError(f'Build output missing or empty: {output}')
    return launch(jobs, opts.delay) if jobs else 0


def main():
    args = sys.argv[1:]
    try:
        code = play(args[1:]) if args[:1] == ['play'] else project(args)
        return 128 - code if code < 0 else code
    except (ValueError, OSError) as error:
        print(f'zrun: {error}', file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
