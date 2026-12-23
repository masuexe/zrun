"""CLI integration tests with temporary projects and stand-in engines."""
import json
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
        with patch.object(sys, 'platform', 'linux'), patch('shutil.which', return_value=None):
            out, _, job = zrun.plan(self.root, dict(self.data, name='sample'), False)
        self.assertEqual(job.program, 'engine')
        self.assertEqual(job.args, ['-file', 'base.pk3', '-file', str(out), '-file', 'addon.pk3',
                                    '+set', 'fullscreen', '0'])

    @unittest.skipIf(sys.platform == 'win32', 'POSIX path semantics')
    def test_wsl_paths(self):
        with patch.object(sys, 'platform', 'linux'), patch.object(zrun, 'wslpath',
                side_effect=['/mnt/c/App Folder/game.exe', r'C:\my mod.pk3']) as convert:
            job = zrun.engine(self.root, 'ws', r'C:\App Folder\game.exe',
                              ['-file', '/mnt/c/my mod.pk3', '+map', 'MAP01'])
        self.assertEqual(convert.call_count, 2)
        self.assertEqual(job.cwd, Path('/mnt/c/App Folder'))
        self.assertEqual(job.args, ['-file', r'C:\my mod.pk3', '+map', 'MAP01',
                                    '+set', 'fullscreen', '0'])
        self.assertRegex(job.windows_tag, r'^-zrun-[a-f0-9]{32}$')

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

    def test_bad_config(self):
        for value in ([], {'build': ['oops']}, {'configurations': [{}]},
                      {'program': '${unknown}'}, {'program': 7}):
            self.data = value
            self.write()
            self.cli(success=False)


if __name__ == '__main__':
    unittest.main()
