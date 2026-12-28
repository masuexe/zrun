"""CLI integration tests with temporary projects and stand-in engines."""
import json
import plistlib
from pathlib import Path
import os
import signal
import time
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import zrun


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='zrun test ')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.output = self.root / 'my mod.pk3'
        self.data = dict(
            program=sys.executable,
            buildOutput=self.output.name,
            build=[['${python}', '-c',
                    'from pathlib import Path; import sys; Path(sys.argv[1]).open("a").write("B")',
                    '${buildOutput}']],
            args=['-c', 'import sys, pathlib; pathlib.Path("ran").write_text(sys.argv[1])',
                  '${projectRoot}'])

    def write(self, where=None):
        path = (where or self.root) / 'zandronum.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.data))
        return path

    def cli(self, *args, success=True):
        result = subprocess.run([sys.executable, zrun.__file__, *args], cwd=self.root,
                                text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.assertNotIn('Traceback', result.stderr)
        return result

    def test_default_nested_project(self):
        config = self.write(self.root / '.vscode')
        self.cli('--file', config)
        self.assertEqual((self.root / 'ran').read_text(), str(self.root))
        self.assertEqual(self.output.read_text(), 'B')

    def test_discovery(self):
        self.write(self.root / '.vscode')
        preferred = self.write()
        inner = self.write(self.root / 'child')
        self.assertEqual(zrun.find_project(preferred.parent / '.vscode')[1], preferred)
        self.assertEqual(zrun.find_project(inner, self.root)[1], inner)

    def test_read_only_modes(self):
        self.data['postArgs'] = ['+send_password', 'hidden-value']
        self.data.pop('args')
        self.write()
        for flag in ('list', 'check', '--check'):
            self.assertNotIn('hidden-value', self.cli(flag).stdout)
        self.assertFalse(self.output.exists())

    def test_separate_modes(self):
        self.write()
        self.cli('build')
        self.assertFalse((self.root / 'ran').exists())
        self.cli('run')
        self.assertEqual(self.output.read_text(), 'B')
        self.assertTrue((self.root / 'ran').exists())

    def test_build_without_engine(self):
        del self.data['program']
        self.write()
        self.cli('--build-only')
        self.assertTrue(self.output.exists())

    def test_failed_build_blocks_stale_package(self):
        self.data['build'].insert(0, [sys.executable, '-c', 'exit(8)'])
        self.output.write_text('old')
        self.write()
        self.cli(success=False)
        self.assertEqual(self.output.read_text(), 'old')
        self.assertFalse((self.root / 'ran').exists())

    def test_run_needs_nonempty_output(self):
        self.write()
        self.cli('run', success=False)
        self.output.touch()
        self.cli('run', success=False)
        self.assertFalse((self.root / 'ran').exists())

    def pair(self):
        self.data.update(configurations=[
            dict(name='Host', args=['-c', 'import time; from pathlib import Path; '
                 'Path("ready").touch(); time.sleep(20)']),
            dict(name='Join', args=['-c', 'from pathlib import Path; '
                 'assert Path("ready").exists(); Path("joined").touch()'])],
            compounds=[dict(name='Local test', configurations=['Host', 'Join'])])

    def test_pair_builds_once_and_reaps_host(self):
        self.pair()
        self.write()
        self.assertIn('Local test -> Host + Join', self.cli('list').stdout)
        self.cli('Local test', '--delay', '0.5')
        self.assertTrue((self.root / 'joined').exists())
        self.assertEqual(self.output.read_text(), 'B')

    def test_host_failure(self):
        self.pair()
        self.data['configurations'][0]['args'] = ['-c', 'exit(1)']
        self.write()
        self.assertIn('Host exited before', self.cli('-c', 'Local test', success=False).stderr)
        self.assertFalse((self.root / 'joined').exists())

    def test_unknown_or_ambiguous_profile(self):
        self.pair()
        self.write()
        self.cli(success=False)
        self.cli('missing', success=False)
        self.assertFalse(self.output.exists())

    def test_invalid_compound(self):
        self.pair()
        self.data['configurations'][1]['buildOutput'] = 'other.pk3'
        self.write()
        self.cli('Local test', success=False)
        self.data['compounds'][0]['configurations'][0] = 'Missing'
        self.write()
        self.cli('Local test', success=False)
        self.assertFalse(self.output.exists())

    def test_platform_inheritance(self):
        self.data.update(linux={'program': 'from-project', 'preArgs': ['base']},
                         configurations=[dict(name='solo', linux={'preArgs': ['local']})])
        entries, _, _ = zrun.read_config(self.write())
        self.assertEqual(entries['solo']['linux'], dict(program='from-project', preArgs=['local']))

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'POSIX editor stop signals')
    def test_editor_stop_reaps_pair(self):
        self.pair()
        for job in self.data['configurations']:
            job['args'] = ['-c', 'import os, signal, time, pathlib; '
                           'signal.signal(signal.SIGTERM, lambda *_: time.sleep(0.2) or exit(0)); '
                           f'pathlib.Path("{job["name"]}").write_text(str(os.getpid())); '
                           'time.sleep(10)']
        self.write()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig):
                markers = [self.root / name for name in ('Host', 'Join')]
                for marker in markers:
                    marker.unlink(missing_ok=True)
                with subprocess.Popen([sys.executable, zrun.__file__, 'Local test', '--delay', '0.1'],
                                      cwd=self.root, stdout=subprocess.DEVNULL) as proc:
                    for _ in range(100):
                        if all(m.exists() and m.stat().st_size for m in markers):
                            break
                        time.sleep(0.03)
                    proc.send_signal(sig)
                    time.sleep(0.05)
                    if proc.poll() is None:
                        proc.send_signal(signal.SIGINT)
                    self.assertEqual(proc.wait(timeout=5), 128 + sig)
                    for marker in markers:
                        pid = int(marker.read_text())
                        with self.assertRaises(ProcessLookupError):
                            os.kill(pid, 0)

    def test_platform_and_order(self):
        self.data.pop('args')
        self.data.update(preArgs=['-file', 'base.pk3'], postArgs=['-file', 'addon.pk3'],
                         linux={'program': 'engine'})
        with patch.object(zrun, 'host_platform', return_value='linux'), patch('shutil.which', return_value=None):
            out, _, job = zrun.plan(self.root, dict(self.data, name='sample'), False)
        self.assertEqual(job.program, 'engine')
        self.assertEqual(job.args, ['-file', 'base.pk3', '-file', str(out), '-file', 'addon.pk3',
                                    '+set', 'fullscreen', '0'])

    @unittest.skipIf(sys.platform == 'win32', 'POSIX path semantics')
    def test_wsl_paths(self):
        with patch.object(zrun, 'host_platform', return_value='wsl'), patch.object(zrun, 'wslpath',
                side_effect=['/mnt/c/App Folder/game.exe', r'C:\my mod.pk3']) as convert:
            job = zrun.engine(self.root, 'ws', r'C:\App Folder\game.exe',
                              ['-file', '/mnt/c/my mod.pk3', '+map', 'MAP01'])
        self.assertEqual(convert.call_count, 2)
        self.assertEqual(job.cwd, Path('/mnt/c/App Folder'))
        self.assertEqual(job.args, ['-file', r'C:\my mod.pk3', '+map', 'MAP01',
                                    '+set', 'fullscreen', '0'])
        self.assertRegex(job.windows_tag, r'^-zrun-[a-f0-9]{32}$')

    def test_host_platform(self):
        with patch.dict(os.environ, WSL_INTEROP='', WSL_DISTRO_NAME=''), \
                patch('os.uname', create=True) as uname, patch.object(sys, 'platform', 'linux'):
            uname.return_value.release = '6.1'
            self.assertEqual(zrun.host_platform(), 'linux')
            uname.return_value.release = '6.1-microsoft-standard-WSL2'
            self.assertEqual(zrun.host_platform(), 'wsl')
            uname.return_value.release = '6.1'
            os.environ['WSL_DISTRO_NAME'] = 'Ubuntu'
            self.assertEqual(zrun.host_platform(), 'wsl')
            for platform, expected in [('win32', 'windows'), ('darwin', 'macos')]:
                with patch.object(sys, 'platform', platform):
                    self.assertEqual(zrun.host_platform(), expected)

    def test_wsl_inherits_linux_then_applies_profile(self):
        self.data.pop('args')
        self.data.update(linux=dict(program='engine', preArgs=['base']),
                         wsl=dict(buildOutput='wsl.pk3', postArgs=['old']),
                         configurations=[dict(name='solo', wsl=dict(postArgs=['local']))])
        profiles, _, _ = zrun.read_config(self.write())
        with patch.object(zrun, 'host_platform', return_value='wsl'), patch('shutil.which', return_value=None):
            output, _, job = zrun.plan(self.root, profiles['solo'], False)
        self.assertEqual(output, self.root / 'wsl.pk3')
        self.assertEqual(job.program, 'engine')
        self.assertEqual(job.args[:4], ['base', '-file', str(output), 'local'])
        self.data['wsl'] = 'bad'
        with self.assertRaisesRegex(ValueError, 'wsl must be an object'):
            zrun.read_config(self.write())

    def test_native_linux_never_uses_wslpath(self):
        with patch.object(zrun, 'host_platform', return_value='linux'), patch.object(zrun, 'wslpath') as convert:
            job = zrun.engine(self.root, 'solo', './test.exe', ['/mod.pk3'])
        convert.assert_not_called()
        self.assertFalse(job.windows_tag)
        self.assertEqual(job.args[0], '/mod.pk3')
        self.assertFalse(any(p.suffix == '.exe' for p in zrun.install_candidates('linux')))
        self.assertTrue(any(p.suffix == '.exe' for p in zrun.install_candidates('wsl')))

    def test_discover_path_then_install_folder(self):
        game = self.root / 'Zandronum' / 'zandronum.exe'
        game.parent.mkdir()
        game.touch()
        game.chmod(0o755)
        with patch.dict(os.environ, ProgramFiles=str(self.root)), patch('shutil.which') as which:
            which.return_value = sys.executable
            self.assertEqual(zrun.discover_engine('windows'), sys.executable)
            which.return_value = None
            self.assertEqual(zrun.discover_engine('windows'), str(game))
            which.side_effect = [None, str(game)]
            self.assertEqual(zrun.discover_engine('wsl'), str(game))
            self.assertEqual(which.call_args.args, ('zandronum.exe',))

    def test_which_and_engine_priority(self):
        with patch.dict(os.environ, ZRUN_ENGINE=sys.executable):
            result = self.result('which')
            self.assertEqual(result['platform'], zrun.host_platform())
            self.assertTrue(Path(result['program']).samefile(sys.executable))
            self.data.pop('program')
            self.write()
            self.cli()
            self.assertTrue((self.root / 'ran').exists())
            with patch.object(zrun, 'launch', return_value=0) as run:
                zrun.play(['--iwad', __file__, str(self.output)])
                self.assertTrue(Path(run.call_args.args[0][0].program).samefile(sys.executable))
            self.data['program'] = './missing-engine'
            self.write()
            self.assertEqual(self.result('doctor', status=4)['errors'][0]['code'], 'MISSING_ENGINE')
        with patch.dict(os.environ, ZRUN_ENGINE=str(self.root / 'missing')):
            self.assertEqual(self.result('which', status=4)['errors'][0]['code'], 'MISSING_ENGINE')

    def test_empty_bridge_override_uses_project_engine(self):
        profile = dict(self.data, name='solo')
        with patch.dict(os.environ, ZRUN_ENGINE='missing'):
            _, _, job = zrun.plan(self.root, profile, False, engine_override='')
        self.assertTrue(Path(job.program).samefile(sys.executable))

    def test_portable_example_without_engine(self):
        directory = Path(__file__).resolve().parent / 'examples' / 'portable'
        with patch.dict(os.environ, ZRUN_ENGINE=''), patch.object(zrun, 'discover_engine', return_value=None):
            report = zrun.Report(True)
            self.assertEqual(zrun.project(['-C', str(directory), 'check'], report), 0)
            self.assertEqual(report.data['engines'][0]['program'], 'zandronum')
            self.assertEqual(report.data['build_steps'], 0)
            with self.assertRaises(zrun.Problem) as failure:
                zrun.project(['which'], zrun.Report(True))
            self.assertEqual(failure.exception.error['code'], 'MISSING_ENGINE')

    def test_macos_application(self):
        app = self.root / 'My Game.app'
        game = app / 'Contents' / 'MacOS' / 'Custom Binary'
        game.parent.mkdir(parents=True)
        game.touch()
        game.chmod(0o755)
        info = app / 'Contents' / 'Info.plist'
        info.write_bytes(plistlib.dumps(dict(CFBundleExecutable=game.name), fmt=plistlib.FMT_BINARY))
        with patch.object(zrun, 'host_platform', return_value='macos'), \
                patch.object(zrun, 'install_candidates', return_value=[self.root / 'broken.app', app]), \
                patch('shutil.which', return_value=None):
            with self.assertRaises(zrun.Problem) as failure:
                zrun.engine(self.root, 'solo', 'Missing.app', [])
            self.assertEqual(failure.exception.error['code'], 'MISSING_ENGINE')
            self.assertEqual(zrun.discover_engine('macos'), str(game))
            job = zrun.engine(self.root, 'solo', app.name, [])
            self.assertEqual(job.program, str(game))
            self.assertEqual(job.args, ['+set', 'fullscreen', '0'])
            for content in [b'<?xml version="1.0"?><plist>', plistlib.dumps({}),
                            plistlib.dumps(dict(CFBundleExecutable='../outside'))]:
                info.write_bytes(content)
                with self.assertRaises(zrun.Problem) as failure:
                    zrun.engine(self.root, 'solo', app.name, [])
                self.assertEqual(failure.exception.error['code'], 'INVALID_BUNDLE')
                preview = zrun.engine(self.root, 'solo', app.name, [], preview=True)
                self.assertEqual(preview.program_error.error['code'], 'INVALID_BUNDLE')
            info.write_bytes(plistlib.dumps(dict(CFBundleExecutable='absent')))
            self.assertIsNone(zrun.discover_engine('macos'))
            with self.assertRaises(zrun.Problem) as failure:
                zrun.engine(self.root, 'solo', app.name, [])
            self.assertEqual(failure.exception.error['code'], 'MISSING_ENGINE')

    @unittest.skipUnless(sys.platform == 'darwin', 'native macOS app launch')
    def test_native_macos_bundle_launch(self):
        app = self.root / 'My Game.app'
        game = app / 'Contents' / 'MacOS' / 'Test Engine'
        game.parent.mkdir(parents=True)
        game.symlink_to(sys.executable)
        (app / 'Contents' / 'Info.plist').write_bytes(plistlib.dumps(dict(CFBundleExecutable=game.name)))
        self.data['macos'] = dict(program=app.name)
        self.write()
        self.cli()
        self.assertEqual((self.root / 'ran').read_text(), str(self.root))

    def test_play_without_project(self):
        self.output.touch()
        with patch.object(zrun, 'launch', return_value=0) as run:
            zrun.play(['--engine', 'game', '--iwad', __file__, str(self.output), '--map', 'MAP01'])
        job = run.call_args.args[0][0]
        self.assertEqual(job.args, ['-iwad', str(Path(__file__).resolve()), '-file',
                                    str(self.output), '+map', 'MAP01', '+set', 'fullscreen', '0'])

    def test_windowed_custom_args(self):
        self.data['args'] = ['+set', 'fullscreen', '1']
        self.write()
        profiles, _, key = zrun.read_config(self.root / 'zandronum.json')
        _, _, job = zrun.plan(self.root, profiles[key], False)
        self.assertEqual(job.args[-3:], ['+set', 'fullscreen', '0'])

    def test_cleanup_never_uses_project_arguments(self):
        with patch('subprocess.run') as run:
            with self.assertRaises(ValueError):
                zrun.stop_windows('untrusted')
            run.assert_not_called()
            marker = '-zrun-' + 'f' * 32
            zrun.stop_windows(marker)
            self.assertIn(marker, run.call_args.args[0][-1])

    def result(self, *args, status=0):
        proc = self.cli(*args, '--json', success=status == 0)
        self.assertEqual(proc.returncode, status, proc.stderr + proc.stdout)
        data = json.loads(proc.stdout)
        self.assertEqual(data['exit_code'], status)
        self.assertEqual(data['ok'], status == 0)
        self.assertEqual(data['schema_version'], 1)
        self.assertEqual(bool(data['errors']), status != 0)
        return data

    def test_json_discovery_and_usage_errors(self):
        self.assertEqual(self.result('list', status=3)['errors'][0]['code'], 'PROJECT_NOT_FOUND')
        self.assertEqual(self.result('--bad-option', status=2)['errors'][0]['code'], 'INVALID_ARGUMENT')
        self.assertEqual(self.result('play', status=2)['errors'][0]['code'], 'INVALID_ARGUMENT')
        self.assertIn('doctor', self.result('--help')['help'])
        self.write().write_text('{invalid json')
        self.assertEqual(self.result('doctor', status=3)['errors'][0]['code'], 'INVALID_CONFIG')

    def test_json_help_uses_parser_rules(self):
        self.assertIn('doctor', self.result('-hh')['help'])
        self.assertIn('--iwad', self.result('play', '-hh')['help'])
        self.assertEqual(self.result('-c', '-h', status=2)['errors'][0]['code'], 'INVALID_ARGUMENT')
        self.write()
        result = self.cli('--json', '--', '-h', success=False)
        self.assertEqual(json.loads(result.stdout)['errors'][0]['code'], 'UNKNOWN_PROFILE')

    @unittest.skipIf(sys.platform == 'win32', 'WSL paths')
    def test_doctor_continues_after_wsl_conversion_errors(self):
        self.pair()
        self.data['configurations'][0].update(program=r'Z:\game.exe',
            args=['-file', r'Z:\bad.pk3', 'relative.pk3', '/missing.pk3', '+send_password', 'private-token'])
        self.data['configurations'][1]['args'] = ['-iwad', 'later.wad']
        self.write()
        failure = zrun.Problem(4, 'PATH_CONVERSION_FAILED', 'Conversion failed')
        with patch.object(zrun, 'host_platform', return_value='wsl'), patch.object(zrun, 'wslpath', side_effect=failure):
            args = ['-C', str(self.root)]
            self.assertEqual(zrun.project([*args, 'check', 'Local test'], zrun.Report(True)), 0)
            for target in ('Local test', '--all'):
                report = zrun.Report(True)
                self.assertEqual(zrun.project([*args, 'doctor', target], report), 4)
                self.assertNotIn('private-token', json.dumps(report.data))
                errors = report.data['errors']
                self.assertEqual([(e['profile'], e['kind'], e['path']) for e in errors
                                  if e['code'] == 'PATH_CONVERSION_FAILED'],
                                 [('Host', 'engine', r'Z:\game.exe'),
                                  ('Host', '-file', r'Z:\bad.pk3'),
                                  ('Host', '-file', 'relative.pk3'),
                                  ('Host', '-file', '/missing.pk3')])
                self.assertEqual(errors[-1]['profile'], 'Join')
                self.assertEqual(errors[-1]['kind'], '-iwad')
                self.assertEqual(report.data['checks'][-1]['kind'], 'output')

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'POSIX editor stop signals')
    def test_json_stop_during_build_reaps_child(self):
        self.data['build'].insert(0, [sys.executable, '-c', 'import os, pathlib, time; '
                                     'pathlib.Path("pid").write_text(str(os.getpid())); time.sleep(8)'])
        self.write()
        marker = self.root / 'pid'
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig):
                marker.unlink(missing_ok=True)
                with subprocess.Popen([sys.executable, zrun.__file__, 'build', '--json'], cwd=self.root,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                    for _ in range(100):
                        if marker.exists() and marker.stat().st_size:
                            break
                        time.sleep(0.03)
                    proc.send_signal(sig)
                    out, err = proc.communicate(timeout=5)
                    self.assertEqual(proc.returncode, 128 + sig, err)
                    result = json.loads(out)
                    self.assertEqual(result['exit_code'], 128 + sig)
                    self.assertEqual(result['errors'][0]['code'], 'INTERRUPTED')
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int(marker.read_text()), 0)
                    self.assertFalse(self.output.exists())

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'POSIX build groups')
    def test_build_stop_reaches_wrapped_compiler(self):
        compiler = ('import signal, pathlib, time; '
                    'signal.signal(signal.SIGTERM, lambda *_: pathlib.Path("stopped").touch() or exit()); '
                    'pathlib.Path("ready").touch(); time.sleep(8)')
        self.data['build'] = [['sh', '-c', '"$1" -c "$2"; wait', 'wrapper', sys.executable, compiler]]
        self.write()
        with subprocess.Popen([sys.executable, zrun.__file__, 'build', '--json'], cwd=self.root,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            for _ in range(100):
                if (self.root / 'ready').exists():
                    break
                time.sleep(0.03)
            proc.terminate()
            out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 143, err)
            self.assertEqual(json.loads(out)['errors'][0]['code'], 'INTERRUPTED')
            self.assertTrue((self.root / 'stopped').exists())

    @unittest.skipUnless(hasattr(signal, 'SIGHUP'), 'POSIX build groups')
    def test_build_stop_escalates_after_wrapper_exits(self):
        compiler = ('import signal, pathlib, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
                    'pathlib.Path("ready").touch(); time.sleep(7); pathlib.Path("late").touch()')
        self.data['build'] = [['sh', '-c', '"$1" -c "$2"; wait', 'wrapper', sys.executable, compiler]]
        self.write()
        with subprocess.Popen([sys.executable, zrun.__file__, 'build', '--json'], cwd=self.root,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            for _ in range(100):
                if (self.root / 'ready').exists():
                    break
                time.sleep(0.03)
            self.assertTrue((self.root / 'ready').exists())
            proc.terminate()
            # The compiler inherits stderr. EOF requires it to exit too.
            out, err = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 143, err)
            self.assertEqual(json.loads(out)['errors'][0]['code'], 'INTERRUPTED')
            self.assertFalse((self.root / 'late').exists())

    def test_build_start_error_keeps_step(self):
        self.data['build'].append(['./absent-compiler'])
        self.write()
        error = self.result('build', status=5)['errors'][0]
        self.assertEqual((error['code'], error['step']), ('BUILD_START_FAILED', 2))

    def test_json_list_check_and_selection(self):
        self.pair()
        self.data['defaultConfiguration'] = 'Local test'
        self.write()
        listing = self.result('list')
        self.assertEqual(listing['default'], 'Local test')
        self.assertEqual(listing['profiles'], ['Host', 'Join'])
        self.assertEqual(listing['compounds']['Local test'], ['Host', 'Join'])
        preview = self.result('check')
        self.assertFalse(preview['dependencies_checked'])
        self.assertEqual([j['profile'] for j in preview['engines']], ['Host', 'Join'])
        self.assertEqual(self.result('doctor', 'bad', status=3)['errors'][0]['code'], 'UNKNOWN_PROFILE')
        self.assertFalse(self.output.exists())

    def test_doctor_never_runs_commands_and_distinguishes_first_build(self):
        self.write()
        data = self.result('doctor')
        self.assertIsNone(data['checks'][-1]['ok'])
        self.assertFalse(self.output.exists())
        self.assertFalse((self.root / 'ran').exists())
        self.data.pop('build')
        self.write()
        data = self.result('doctor', status=4)
        self.assertEqual(data['errors'][0]['code'], 'MISSING_OUTPUT')

    def test_doctor_reports_all_missing_paths_without_arguments(self):
        self.data.pop('args')
        self.data.update(program='./absent', build=[['./no-tool', 'private-token'],
                         [sys.executable, 'gone.py']],
                         preArgs=['-iwad', 'lost.wad', '-file', 'one.pk3', 'two.pk3'],
                         postArgs=['-file', 'three.pk3', '+send_password', 'private-token'])
        self.write()
        self.assertTrue(self.result('check')['ok'])
        data = self.result('--json', 'doctor', status=4)
        self.assertNotIn('private-token', json.dumps(data))
        self.assertNotIn('private-token', self.cli('doctor', success=False).stderr)
        self.assertEqual([e['code'] for e in data['errors']],
                         ['MISSING_ENGINE', 'MISSING_BUILD_TOOL', 'MISSING_SCRIPT']
                         + ['MISSING_RESOURCE'] * 4)
        self.assertEqual(Path(data['errors'][-1]['path']).name, 'three.pk3')
        self.assertEqual(data['errors'][0]['profile'], 'default')

    def test_doctor_all_without_default_and_incompatible_pair(self):
        self.pair()
        self.write()
        self.assertEqual(self.result('doctor', status=3)['errors'][0]['code'], 'PROFILE_REQUIRED')
        data = self.result('doctor', '--all')
        self.assertEqual({c['profile'] for c in data['checks']}, {'Host', 'Join'})
        self.data['configurations'][1]['buildOutput'] = 'other.pk3'
        self.write()
        self.assertEqual(self.result('doctor', '--all', status=3)['errors'][0]['code'],
                         'COMPOUND_MISMATCH')
        self.assertFalse(self.output.exists())

    def test_declared_tools_and_empty_output(self):
        self.data['requiredTools'] = [sys.executable, './missing-acc']
        self.write()
        self.output.touch()
        problems = self.result('doctor', status=4)['errors']
        self.assertEqual([e['code'] for e in problems], ['MISSING_TOOL', 'MISSING_OUTPUT'])

    def test_doctor_reports_client_dependency_with_profile(self):
        self.pair()
        self.data['configurations'][1]['args'] = ['-file', 'missing.pk3']
        self.write()
        result = self.result('doctor', 'Local test', status=4)
        self.assertEqual([e['profile'] for e in result['errors']], ['Join'])

    def test_doctor_directories_and_missing_operands(self):
        self.data['args'] = ['-file', '.', '+map', 'MAP01']
        self.write()
        self.result('doctor')
        self.data['args'] = ['-iwad', '-file', 'a.pk3']
        self.write()
        self.result('doctor', status=3)

    def test_json_keeps_child_output_separate(self):
        self.data['build'][0][2] += '; print("compiler output")'
        self.data['args'] = ['-c', 'print("game output")']
        self.write()
        proc = self.cli('--json')
        data = json.loads(proc.stdout)
        self.assertTrue(data['ok'])
        self.assertTrue(data['built'])
        self.assertIn('compiler output', proc.stderr)
        self.assertIn('game output', proc.stderr)
        self.assertFalse(self.result('run')['built'])
        self.assertTrue(self.result('build')['built'])

    def test_json_reports_failed_stage_and_original_status(self):
        self.data['build'] = [[sys.executable, '-c', 'print("compiler"); exit(7)']]
        self.data['args'] = ['-c', 'exit(7)']
        self.write()
        self.assertEqual(self.result('run', status=4)['errors'][0]['code'], 'MISSING_OUTPUT')
        self.output.write_text('previous build')
        build = self.result('build', status=5)['errors'][0]
        engine = self.result('run', status=6)['errors'][0]
        self.assertEqual((build['code'], build['step'], build['child_exit_code']), ('BUILD_FAILED', 1, 7))
        self.assertEqual((engine['code'], engine['child_exit_code']), ('ENGINE_EXITED', 7))

    def test_json_play_and_host_failure(self):
        data = self.result('play', '--iwad', 'missing.wad', 'addon.pk3', status=4)
        self.assertEqual(data['errors'][0]['code'], 'MISSING_RESOURCE')
        self.pair()
        self.data['configurations'][0]['args'] = ['-c', 'exit(8)']
        self.write()
        error = self.result('Local test', status=6)['errors'][0]
        self.assertEqual((error['code'], error['profile']), ('HOST_EXITED', 'Host'))

    def managed(self):
        state = patch.dict(os.environ, ZRUN_STATE_DIR=str(self.root / 'private'))
        state.start()
        self.addCleanup(state.stop)
        self.output.write_text('old')
        self.data['args'] = ['-c', 'import sys,time; print("first", flush=True); '
                             'print("second", file=sys.stderr, flush=True); time.sleep(45)',
                             '+send_password', 'not-in-state']
        self.write()

        def cleanup():
            subprocess.run([sys.executable, zrun.__file__, 'stop'], cwd=self.root,
                           capture_output=True, timeout=20)
        self.addCleanup(cleanup)

    def test_managed_lifecycle(self):
        self.managed()
        self.assertEqual(self.result('status')['state'], 'none')
        start = self.result('start')
        key = start['instance_id']
        self.assertEqual(start['state'], 'running')
        self.assertFalse(start['built'])
        self.assertEqual(self.result('status', key)['pid'], start['pid'])
        self.assertEqual(self.result('start', '--build', status=6)['errors'][0]['code'], 'ALREADY_RUNNING')
        self.assertEqual(self.output.read_text(), 'old')
        self.assertEqual(self.result('logs', '--tail', '1')['lines'], ['second'])
        self.assertTrue(self.result('logs', key, '--tail', '1')['truncated'])
        self.assertEqual(self.cli('logs').stdout.splitlines(), ['first', 'second'])
        self.assertNotIn('not-in-state', json.dumps(start))
        for entry in (self.root / 'private').rglob('*.json'):
            self.assertNotIn('not-in-state', entry.read_text())
        self.data['args'][1] = 'import time; print("updated", flush=True); time.sleep(45)'
        self.write()
        new = self.result('restart', key, '--build')
        self.assertNotEqual(new['instance_id'], key)
        self.assertEqual(new['previous_instance_id'], key)
        self.assertNotIn('child_exit_code', new)
        self.assertTrue(new['built'])
        self.assertEqual(self.output.read_text(), 'oldB')
        self.assertEqual(self.result('stop', key)['state'], 'stopped')
        self.assertEqual(self.result('restart', key, status=6)['errors'][0]['code'], 'NOT_CURRENT')
        self.assertEqual(self.result('status')['state'], 'running')
        self.assertEqual(self.result('logs', key)['lines'], ['first', 'second'])
        self.assertEqual(self.result('logs')['lines'], ['updated'])
        self.write().write_text('{')
        self.assertEqual(self.result('stop')['state'], 'stopped')
        self.assertEqual(self.result('stop')['state'], 'stopped')
        self.assertEqual(self.result('status')['state'], 'stopped')

    def test_instance_ids_and_scope(self):
        self.managed()
        self.assertEqual(self.result('stop', '../bogus', status=6)['errors'][0]['code'], 'UNKNOWN_INSTANCE')
        self.result('logs', '--tail', '-1', status=2)
        self.result('status', '--build', status=2)
        self.pair()
        self.write()
        self.assertEqual(self.result('start', 'Local test', status=3)['errors'][0]['code'],
                         'COMPOUND_UNSUPPORTED')
        self.data.pop('configurations')
        self.data.pop('compounds')
        self.write()
        key = self.result('start')['instance_id']
        other = self.write(self.root / 'other')
        self.assertEqual(self.result('-C', other.parent, 'stop', key, status=6)['errors'][0]['code'],
                         'UNKNOWN_INSTANCE')
        self.assertEqual(self.result('status')['state'], 'running')

    def test_instance_config_disappears_and_failed_rebuild(self):
        self.managed()
        key = self.result('start')['instance_id']
        (self.root / 'zandronum.json').unlink()
        self.assertEqual(self.result('restart', status=3)['errors'][0]['code'], 'PROJECT_NOT_FOUND')
        self.assertEqual(self.result('status')['state'], 'running')
        self.assertEqual(self.result('stop', key)['state'], 'stopped')
        self.write()
        self.result('start')
        self.data['build'] = [[sys.executable, '-c', 'exit(7)']]
        self.write()
        self.assertEqual(self.result('restart', '--build', status=5)['errors'][0]['code'], 'BUILD_FAILED')
        self.assertEqual(self.result('status')['state'], 'stopped')

    def test_instance_concurrent_start(self):
        self.managed()
        args = [sys.executable, zrun.__file__, 'start', '--json']
        with subprocess.Popen(args, cwd=self.root, stdout=subprocess.PIPE) as first:
            other = subprocess.run(args, cwd=self.root, capture_output=True, timeout=10)
            outcomes = [json.loads(first.communicate(timeout=10)[0]), json.loads(other.stdout)]
        self.assertEqual(sum(d['ok'] for d in outcomes), 1)
        winner, = [d for d in outcomes if d['ok']]
        loser, = [d for d in outcomes if not d['ok']]
        self.assertIn(loser['errors'][0]['code'], ('INSTANCE_BUSY', 'ALREADY_RUNNING'))
        self.assertEqual(self.result('status')['instance_id'], winner['instance_id'])

    def test_managed_exit_and_errors(self):
        self.managed()
        self.data['program'] = './absent'
        self.write()
        self.assertEqual(self.result('start', status=6)['errors'][0]['code'], 'LAUNCH_FAILED')
        self.data['program'] = sys.executable
        self.data['args'] = ['-c', 'import time; print("failed"); time.sleep(0.4); exit(9)']
        self.write()
        self.result('start', '--build')
        for _ in range(30):
            status = self.result('status')
            if status['state'] != 'running':
                break
            time.sleep(0.05)
        self.assertEqual((status['state'], status['child_exit_code']), ('failed', 9))
        self.assertEqual(self.result('logs')['lines'], ['failed'])
        self.data['build'] = [[sys.executable, '-c', 'exit(8)']]
        self.write()
        self.assertEqual(self.result('restart', '--build', status=5)['errors'][0]['code'], 'BUILD_FAILED')
        self.assertEqual(self.result('status')['state'], 'failed')

    def test_managed_lost_supervisor_and_command_lock(self):
        self.managed()
        base = zrun.instance_dir(self.root)
        self.result('status')
        with zrun.locked(base / 'command'):
            self.assertEqual(self.result('start', status=6)['errors'][0]['code'], 'INSTANCE_BUSY')
        key = 'a' * 32
        (base / key).mkdir()
        zrun.save_state(base / 'current.json', key)
        zrun.save_state(base / key / 'state.json',
                        dict(instance_id=key, profile='default', state='running', pid=os.getpid()))
        self.assertEqual(self.result('status')['state'], 'lost')
        self.assertEqual(self.result('stop', status=6)['errors'][0]['code'], 'INSTANCE_LOST')

    def test_diagnose_script_locations_and_warnings(self):
        self.managed()
        key = self.result('start')['instance_id']
        folder = zrun.instance_dir(self.root) / key
        with (folder / 'engine.log').open('ab') as log:
            log.write(b'\x1cGScript warning, "base.pk3:MAPINFO" line 11:\r\nUnknown key\r\n'
                      b'Script error, "demo.pk3:actors/boss.dec" line 17:\r\nBad actor property\r\n'
                      b'Script error, "demo.pk3:DECORATE" line 27: Unexpected token\n'
                      b'Could not find autoloaded ACS library MISS\nP_StartScript: Unknown script 29\n'
                      b"Can't find 'absent.wad'\nUnknown floor texture 'SKY' in sector 1\n")
        d = self.result('diagnose', key, status=7)
        self.assertEqual([e['code'] for e in d['errors']],
                         ['DECORATE_ERROR', 'DECORATE_ERROR', 'ACS_ERROR', 'ACS_ERROR', 'RESOURCE_ERROR'])
        self.assertEqual([e['code'] for e in d['warnings']], ['SCRIPT_WARNING', 'RESOURCE_WARNING'])
        self.assertEqual(d['errors'][0]['line'], 17)
        self.assertEqual(d['errors'][0]['message'], 'Bad actor property')
        self.assertEqual(d['errors'][1]['message'], 'Unexpected token')
        self.assertFalse(d['ready'])
        self.assertIn('boss.dec:17', self.cli('diagnose', success=False).stderr)
        self.assertEqual(self.result('status')['state'], 'running')

    def test_diagnose_wait_for_map_and_reset(self):
        self.managed()
        self.data['args'] = ['-c', 'import time; print("MAP01 - Hangar", flush=True); '
                             'time.sleep(.5); print("Ada entered the game.", flush=True); time.sleep(20)']
        self.write()
        key = self.result('start')['instance_id']
        data = self.result('diagnose', '--wait', '4')
        self.assertTrue(data['ready'])
        self.assertEqual(data['map']['name'], 'MAP01')
        self.assertEqual(data['entered_log_line'], 2)
        with (zrun.instance_dir(self.root) / key / 'engine.log').open('ab') as log:
            log.write(b'\x1d\x1e\x1e\x1f\n\nNEWHUB - New Hub\nWarning: map message\n')
        data = self.result('diagnose', key)
        self.assertEqual(data['map']['name'], 'NEWHUB')
        self.assertEqual(data['warning_count'], 1)
        self.assertFalse(data['map_loaded'])
        self.assertFalse(data['ready'])
        timeout = self.result('diagnose', '--wait', '0.1', status=8)
        self.assertEqual(timeout['errors'][0]['code'], 'READY_TIMEOUT')
        self.assertEqual(self.result('status')['state'], 'running')

    def test_diagnose_does_not_hold_stop_lock_or_switch_instances(self):
        self.managed()
        key = self.result('start')['instance_id']
        with subprocess.Popen([sys.executable, zrun.__file__, 'diagnose', key, '--wait', '5', '--json'],
                              cwd=self.root, stdout=subprocess.PIPE) as waiting:
            time.sleep(0.3)
            self.assertNotEqual(self.result('restart')['instance_id'], key)
            data = json.loads(waiting.communicate(timeout=3)[0])
            self.assertEqual(data['instance_id'], key)
            self.assertEqual(data['errors'][0]['code'], 'GAME_ENDED')

    def test_diagnose_history_and_missing_operands(self):
        self.managed()
        self.result('diagnose', status=6)
        self.result('logs', '--wait', '2', status=2)
        self.result('diagnose', '--wait', 'nan', status=2)
        self.result('diagnose', '-c', 'unknown', status=2)
        missing = self.root / 'gone.wad'
        self.data['args'] += ['-file', str(missing), 'relative.wad', '+send_password', 'private-token']
        self.write()
        key = self.result('start')['instance_id']
        self.result('stop')
        missing.touch()
        self.write().unlink()
        data = self.result('diagnose', key, status=7)
        self.assertEqual(data['errors'][0]['origin'], 'launch')
        self.assertEqual(data['errors'][0]['path'], str(missing))
        self.assertNotIn('private-token', json.dumps(data))
        self.assertFalse(data['ready'])

    def test_diagnose_windows_pane(self):
        self.managed()
        key = self.result('start')['instance_id']
        folder = zrun.instance_dir(self.root) / key
        marker = '-zrun-' + 'c' * 32
        (folder / 'windows.tag').write_text(marker)
        pane = ('Execution could not continue.\r\n\r\nScript error, "example.pk3:decorate" line 2:\r\n'
                '"example" is an unknown actor property\r\n')
        with patch.object(zrun, 'windows_fatal', return_value=pane) as probe:
            report = zrun.Report(True)
            self.assertEqual(zrun.diagnose(folder, 0, report), 7)
            probe.assert_called_once_with(marker, 5)
            self.assertEqual(report.data['error_count'], 1)
            error, = report.data['errors']
            self.assertEqual((error['code'], error['origin'], error['line']),
                             ('DECORATE_ERROR', 'windows_pane', 2))
        with patch('subprocess.run') as run:
            self.assertIsNone(zrun.windows_fatal('invalid', 1))
            run.assert_not_called()
            run.side_effect = subprocess.TimeoutExpired('powershell.exe', 1)
            self.assertIsNone(zrun.windows_fatal(marker, 1))

    def test_diagnose_early_errors_large_log_and_stopped_map(self):
        self.managed()
        key = self.result('start')['instance_id']
        self.result('stop')
        folder = zrun.instance_dir(self.root) / key
        (folder / 'engine.log').write_bytes(
            b'Runaway script "Sticky" terminated\n' + b'x' * (1024 * 1024 + 1) +
            b'\n' + b'Unknown texture: "missing"\n' * 70 +
            b'*** MAP02: Castle ***\nAda entered the game.\nDivide by zero in script 34')
        data = self.result('diagnose', status=7)
        self.assertEqual([e['code'] for e in data['errors']], ['ACS_ERROR', 'ACS_ERROR'])
        self.assertEqual(data['errors'][-1]['log_line'], 75)
        self.assertEqual(data['warning_count'], 70)
        self.assertEqual(len(data['warnings']), 50)
        self.assertTrue(data['diagnostics_truncated'])
        self.assertTrue(data['map_loaded'])
        self.assertFalse(data['ready'])

    def test_diagnose_failed_launch_without_log(self):
        self.managed()
        self.data['program'] = './absent'
        self.write()
        self.result('start', status=6)
        d = self.result('diagnose', status=6)
        self.assertEqual(d['errors'][0]['code'], 'LAUNCH_FAILED')
        self.assertFalse(d['ready'])

    def test_diagnose_partial_write_and_noise(self):
        scan = zrun.Diagnostics()
        with tempfile.TemporaryFile() as stream:
            stream.write(b"ACS is using system time.\nStory - Test\nAda entered the game.\n"
                         b"Bob: error and warning\nP_StartScript: Unknown scr")
            stream.seek(0)
            scan.read(stream, True)
            self.assertIsNone(scan.entered)
            self.assertEqual(scan.errors, [])
            offset = stream.tell()
            stream.seek(0, os.SEEK_END)
            stream.write(b'ipt "missing"\n')
            stream.seek(offset)
            scan.read(stream, True)
            self.assertEqual(scan.errors[0]['log_line'], 5)
            self.assertEqual(scan.errors[0]['code'], 'ACS_ERROR')

    def test_transient_windows_state_sharing_conflicts(self):
        path = self.root / 'state.json'
        with patch.object(Path, 'replace', side_effect=[PermissionError(), None]) as replace:
            zrun.save_state(path, dict(state='running'))
            self.assertEqual(replace.call_count, 2)
        with patch.object(Path, 'read_text', side_effect=[PermissionError(), '{"state":"running"}']):
            self.assertEqual(zrun.read_state(path)['state'], 'running')

    def test_concurrent_windows_exit(self):
        with patch.object(zrun, 'stop_windows', return_value=False), patch('subprocess.Popen') as child:
            child.poll.side_effect = [None, 0]
            self.assertTrue(zrun.terminate_game(child, '-zrun-' + 'a' * 32))

    def test_stopping_after_entry_and_independent_pane(self):
        folder = self.root
        log = folder / 'engine.log'
        log.write_text('MAP01 - Hangar\nAda entered the game.\n')
        state = dict(state='stopping', profile='test')
        with patch.object(zrun, 'instance_state', return_value=state):
            with self.assertRaises(zrun.Problem) as error:
                zrun.diagnose(folder, 5, zrun.Report(True))
            self.assertEqual(error.exception.error['code'], 'GAME_ENDED')
        (folder / 'windows.tag').touch()
        def pane(*args):
            with log.open('a') as stream:
                stream.write('unrelated log output\n')
            return 'Execution could not continue.'
        report = zrun.Report(True)
        state['state'] = 'running'
        with patch.object(zrun, 'instance_state', return_value=state), patch.object(zrun, 'windows_fatal', pane):
            self.assertEqual(zrun.diagnose(folder, 0, report), 7)
        self.assertEqual(report.data['errors'][0]['message'], 'Execution could not continue.')

    def bridge_project(self, mode='normal'):
        self.managed()
        env = patch.dict(os.environ, ZANDRONUM_EXE=sys.executable)
        env.start()
        self.addCleanup(env.stop)
        self.data['program'] = './configured-engine'
        self.data['args'] = ['-c', r'''
import base64, json, os, pathlib, socket, sys, time
mode = sys.argv[1]
def send(stream, **data):
    stream.write(json.dumps(dict(v=1, **data)).encode()+b'\n')
    stream.flush()
with socket.socket() as sock:
    sock.bind(('127.0.0.1', int(os.environ['ZANDRONUM_BRIDGE_PORT'])))
    sock.listen()
    while True:
        client, _ = sock.accept()
        with client, client.makefile('rwb') as stream:
            send(stream, t='hello', engine='zandronum', pid=os.getpid() + (mode == 'wrong'), caps=['cmd'])
            data = stream.readline()
            if not data:
                continue
            with open('calls', 'ab') as log:
                log.write(data)
            if mode == 'disconnect':
                continue
            text = json.loads(data)['text']
            if text.startswith('screenshot "'):
                path = pathlib.Path(text.split('"')[1])
                png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')
                with path.open('wb') as f:
                    f.write(png[:-12])
                    f.flush()
                    time.sleep(0.15)
                    f.write(png[-12:])
                continue
            before, cmd, after = text.split('; ')
            send(stream, t='out', text='previous noise\n')
            send(stream, t='out', text=before[5:]+'\n')
            reply = 'Unknown command "bad"' if cmd == 'bad' else 'reply '+cmd
            send(stream, t='out', text=reply+'\n')
            send(stream, t='out', text=after[5:]+'\n')
''', mode]
        self.write()
        return self.result('start', '--bridge')

    def test_console_replies_restart_and_old_id(self):
        first = self.bridge_project()
        self.assertTrue(first['bridge'])
        key = first['instance_id']
        self.assertEqual(self.result('console', 'get fullscreen', '--id', key)['lines'],
                         ['reply get fullscreen'])
        self.assertEqual(self.cli('console', 'echo 测试').stdout.strip(), 'reply echo 测试')
        self.assertEqual(self.result('console', 'bad', status=6)['errors'][0]['code'], 'COMMAND_REJECTED')
        self.assertTrue(self.result('restart')['bridge'])
        self.assertEqual(self.result('console', 'get foo', '--id', key, status=6)['errors'][0]['code'],
                         'INSTANCE_NOT_RUNNING')
        self.assertEqual(self.result('console', 'gameversion')['lines'], ['reply gameversion'])

    def test_console_verifies_hello_before_sending(self):
        self.bridge_project('wrong')
        self.assertEqual(self.result('console', 'gameversion', status=6)['errors'][0]['code'], 'BRIDGE_MISMATCH')
        self.assertFalse((self.root / 'calls').exists())

    def test_console_does_not_resend(self):
        self.bridge_project('disconnect')
        data = self.result('console', 'echo test', status=6)
        self.assertEqual(data['errors'][0]['code'], 'COMMAND_UNCONFIRMED')
        self.assertEqual(len((self.root / 'calls').read_text().splitlines()), 1)

    def test_bridge_screenshot_waits_for_png_without_hud_markers(self):
        key = self.bridge_project()['instance_id']
        data = self.result('screenshot', key)
        path = Path(data['path'])
        self.assertEqual((data['width'], data['height']), (1, 1))
        self.assertEqual(path.parent, zrun.instance_dir(self.root) / key)
        self.assertEqual(zrun.png_size(path), (1, 1))
        self.assertNotIn('echo', (self.root / 'calls').read_text())

    def test_runtime_errors_and_serialization(self):
        self.managed()
        self.result('status', '--bridge', status=2)
        self.result('console', status=2)
        self.result('console', 'echo a; map MAP01', status=2)
        self.result('console', 'echo a\nmap MAP01', status=2)
        self.result('console', 'get foo', '--id', '', status=2)
        self.result('screenshot', '--id', 'x', status=2)
        key = self.result('start')['instance_id']
        folder = zrun.instance_dir(self.root) / key
        self.assertEqual(self.result('console', 'gameversion', status=6)['errors'][0]['code'], 'BRIDGE_DISABLED')
        with zrun.locked(folder / 'interaction'):
            self.assertEqual(self.result('screenshot', status=6)['errors'][0]['code'], 'INSTANCE_BUSY')
        self.result('stop')
        self.assertEqual(self.result('screenshot', key, status=6)['errors'][0]['code'], 'INSTANCE_NOT_RUNNING')

    def test_windows_capture_guard(self):
        with patch('subprocess.run') as run:
            with self.assertRaises(zrun.Problem):
                zrun.windows_capture('not a marker', 1)
            run.assert_not_called()
            run.return_value = subprocess.CompletedProcess([], 1, b'', b'')
            with self.assertRaises(zrun.Problem) as failure:
                zrun.windows_capture('-zrun-'+'2'*32, 1)
            self.assertEqual(failure.exception.error['code'], 'CAPTURE_FAILED')
            self.assertIn(" -zrun-" + '2'*32, run.call_args.args[0][-1])

    def test_bad_config(self):
        for value in ([], {'build': ['oops']}, {'configurations': [{}]},
                      {'program': '${unknown}'}, {'program': 7}):
            self.data = value
            self.write()
            self.cli(success=False)


if __name__ == '__main__':
    unittest.main()
