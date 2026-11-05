"""端到端测试：直接跑 run_probe.py，验证退出码语义

v1.0 的问题：数据目录为空时三步都打印「未找到」，但仍然输出 ✅ 完成、退出码 0，
CI / cron 无法通过退出码发现问题。
"""

import os
import subprocess
import sys


def _run(project_root, args):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, str(project_root / "run_probe.py")] + args,
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
    )


def test_empty_data_dir_fails(project_root, tmp_path):
    result = _run(project_root, [
        "--skip-collect", "--no-open", "--no-db",
        "--data-dir", str(tmp_path / "empty"),
        "--output", str(tmp_path / "report.html"),
    ])
    assert result.returncode == 1, "没有数据时必须失败，不能静默通过"


def test_end_to_end_on_sample_data(project_root, workdir, tmp_path):
    report = tmp_path / "report_20990101_000000.html"
    result = _run(project_root, [
        "--skip-collect", "--no-open", "--no-db",
        "--data-dir", str(workdir),
        "--output", str(report),
    ])

    assert result.returncode == 0, result.stdout + result.stderr
    assert report.exists()
    assert "report_template.html" not in result.stdout
    assert report.name in result.stdout


def test_fail_on_error_exits_2(project_root, workdir, tmp_path):
    result = _run(project_root, [
        "--skip-collect", "--no-open", "--no-db", "--fail-on", "error",
        "--data-dir", str(workdir),
        "--output", str(tmp_path / "report.html"),
    ])
    assert result.returncode == 2


def test_without_fail_on_exits_0(project_root, workdir, tmp_path):
    result = _run(project_root, [
        "--skip-collect", "--no-open", "--no-db",
        "--data-dir", str(workdir),
        "--output", str(tmp_path / "report.html"),
    ])
    assert result.returncode == 0
