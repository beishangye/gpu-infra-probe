"""报告生成回归测试

回归点：v1.0 的 run_probe 用 glob("report_*.html") 找最新报告，
而 report_template.html 也匹配这个模式、且倒序排在最前，
导致「生成完报告后自动打开的是空模板」。
"""

import generate_report
import health_check
import parse_basic
import parse_detail
import parse_ecc
import parse_events
import parse_topo


def _run_pipeline(data_dir):
    assert parse_basic.main(data_dir)
    assert parse_detail.main(data_dir)
    assert parse_ecc.main(data_dir)
    assert parse_events.main(data_dir)
    assert parse_topo.main(data_dir)
    assert health_check.main(data_dir)


def test_report_uses_given_path(workdir, tmp_path):
    _run_pipeline(workdir)
    out = tmp_path / "report_20990101_000000.html"

    path = generate_report.main(workdir, str(out))

    assert path == out
    assert out.exists()


def test_report_path_never_points_to_template(workdir, tmp_path):
    _run_pipeline(workdir)
    path = generate_report.main(workdir, str(tmp_path / "report_20990101_000000.html"))
    assert path.name != "report_template.html"
    assert path.name.startswith("report_")


def test_report_contains_injected_data(workdir, tmp_path):
    _run_pipeline(workdir)
    out = tmp_path / "report.html"
    generate_report.main(workdir, str(out))
    html = out.read_text(encoding="utf-8")

    assert "__REPORT_DATA_PLACEHOLDER__" not in html
    assert "00000000:09:00.0" in html
    assert "report_template" not in html


def test_report_has_one_row_per_gpu(workdir, tmp_path):
    _run_pipeline(workdir)
    out = tmp_path / "report.html"
    generate_report.main(workdir, str(out))

    report = generate_report.build_report_data(workdir)
    assert len(report["detail"]["gpus"]) == 4
    assert report["health"]["gpu_count"] == 4


def test_missing_template_returns_none(workdir, tmp_path, monkeypatch):
    _run_pipeline(workdir)
    monkeypatch.setattr(generate_report, "TEMPLATE_PATH", tmp_path / "nope.html")
    assert generate_report.main(workdir, str(tmp_path / "r.html")) is None
