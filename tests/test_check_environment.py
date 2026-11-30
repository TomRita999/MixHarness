import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from mixharness.workspace import (
    Sources,
    detect_workspace_bloat,
    measure_workspace_entries,
    run_check,
    run_shell_command,
    snapshot,
)


ROOT = Path(__file__).resolve().parents[1]


class CheckEnvironmentTests(unittest.TestCase):
    def test_git_in_snapshot_cannot_read_calling_repository_or_inline_config(self):
        scratch = ROOT / '.work' / 'tests'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            root = Path(directory)
            caller = root / 'caller'
            source = root / 'source'
            source.mkdir()
            subprocess.run(['git', 'init', '--quiet', str(caller)], check=True)
            key = 'mixharness.validationpath'
            subprocess.run(['git', '-C', str(caller), 'config', '--local', key, str(caller)], check=True)
            overrides = {
                'GIT_DIR': str(caller / '.git'), 'GIT_WORK_TREE': str(caller),
                'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': key, 'GIT_CONFIG_VALUE_0': str(root),
                'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                'GIT_CEILING_DIRECTORIES': str(root),
            }
            previous = {name: os.environ.get(name) for name in overrides}
            query = ['git', 'config', '--default', str(source), '--get', key]
            try:
                os.environ.update(overrides)
                inherited = subprocess.run(query, cwd=source, capture_output=True, text=True, check=True)
                self.assertEqual(inherited.stdout.strip(), str(root))
                receipt = asyncio.run(run_check(source, root / 'runs', query))
                self.assertEqual(receipt['exit_code'], 0, receipt['output'])
                self.assertEqual(receipt['output'].strip(), str(source))
                self.assertEqual(os.environ['GIT_DIR'], str(caller / '.git'))
            finally:
                for name, value in previous.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value
            saved = subprocess.run(['git', '-C', str(caller), 'config', '--local', '--get', key],
                                   capture_output=True, text=True, check=True)
            self.assertEqual(saved.stdout.strip(), str(caller))

    def test_snapshot_excludes_runtime_caches_prunes_old_and_check_runner_cleans_copies(self):
        scratch = ROOT / '.work' / 'tests'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            root = Path(directory)
            source = root / 'source'
            snaps = root / 'snapshots'
            runs = root / 'runs'
            (source / '.runtime').mkdir(parents=True)
            (source / 'target').mkdir(parents=True)
            (source / '.runtime' / 'huge.bin').write_bytes(b'x' * 4096)
            (source / 'target' / 'build.bin').write_bytes(b'y' * 4096)
            code = source / 'app.py'
            versions = []
            for i in range(4):
                code.write_text(f'VALUE = {i}\n', encoding='utf-8')
                versions.append(snapshot(source, snaps))
            # 排除 .runtime 和 target，且自动只保留最近 2 份快照
            kept = [p.name for p in snaps.iterdir() if p.is_dir()]
            self.assertEqual(len(kept), 2)
            self.assertIn(versions[-1], kept)
            latest_dir = snaps / versions[-1]
            self.assertTrue((latest_dir / 'app.py').is_file())
            self.assertFalse((latest_dir / '.runtime').exists())
            self.assertFalse((latest_dir / 'target').exists())

            # run_check 跑完后只保留 output.log 与 result.json，自动删掉 project 与 scratch 副本
            receipt = asyncio.run(run_check(latest_dir, runs, ['@python', '-m', 'compileall', '-q', '.']))
            self.assertEqual(receipt['exit_code'], 0)
            log_path = Path(receipt['log'])
            self.assertTrue(log_path.is_file())
            attempt_dir = log_path.parent
            self.assertFalse((attempt_dir / 'project').exists())
            self.assertFalse((attempt_dir / 'scratch').exists())

    def test_run_shell_command_cleans_scratch_tmpdir_and_bloat_detector_flags_growth(self):
        scratch = ROOT / '.work' / 'tests'
        scratch.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            root = Path(directory)
            project = root / 'proj'
            home = project / '.mixharness'
            project.mkdir()
            home.mkdir()
            (project / 'app.py').write_text('print("ok")\n', encoding='utf-8')

            # run_shell_command 应注入专属 TMPDIR 并在命令结束后自动清理
            py_cmd = f'"{sys.executable}" -c "import os, pathlib; p = pathlib.Path(os.environ[\'MIXHARNESS_TMPDIR\']); (p / \'temp.bin\').write_bytes(b\'1\' * 1024); print(p)"'
            res = asyncio.run(run_shell_command(project, py_cmd))
            self.assertEqual(res['exit_code'], 0)
            used_tmp = Path(res['output'].strip().splitlines()[-1])
            self.assertFalse(used_tmp.exists())

            # 单轮目录膨胀检测应忽略 .mixharness，准确识别新增大临时目录
            sources = Sources({'本地': project})
            before = measure_workspace_entries(sources, exclude=home)
            (home / 'db.bin').write_bytes(b'z' * 5000)
            (project / '.runtime' / 'checks').mkdir(parents=True)
            (project / '.runtime' / 'checks' / 'copy.bin').write_bytes(b'x' * 4096)
            after = measure_workspace_entries(sources, exclude=home)
            alerts = detect_workspace_bloat(before, after, threshold_bytes=2048)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]['entry'], '.runtime')
            self.assertEqual(alerts[0]['delta_bytes'], 4096)
