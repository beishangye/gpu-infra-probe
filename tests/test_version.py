"""版本号必须只有一个来源

回归点：v1.1 时版本号散落在 pyproject.toml、run_probe.TOOL_BANNER、
generate_report.TOOL_VERSION、db_writer 的默认参数四处。真机报告里印的是 1.1.0，
而代码已经是 1.2.1——报告是对外交付物，版本号对不上等于没有版本管理。
"""

import re

import generate_report
import probe_version


def test_report_version_uses_single_source():
    assert generate_report.TOOL_VERSION == probe_version.__version__


def test_pyproject_version_matches(project_root):
    text = (project_root / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "([^"]+)"', text, re.MULTILINE)
    assert match, "pyproject.toml 里找不到 version 字段"
    assert match.group(1) == probe_version.__version__
