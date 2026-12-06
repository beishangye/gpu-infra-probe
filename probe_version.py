"""版本号的唯一来源

之前版本号散落在四个地方（pyproject.toml、run_probe.TOOL_BANNER、
generate_report.TOOL_VERSION、db_writer.ingest 的默认参数），改一处忘三处——
真机报告里一度还印着 1.1.0，而代码已经是 1.2.1。现在只在这里定义一次。
"""

__version__ = "1.2.3"
