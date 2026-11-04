"""pytest 公共配置与 fixture"""

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = ROOT / "examples" / "sample_data"

# 让测试可以直接 import 仓库根目录下的模块
sys.path.insert(0, str(ROOT))


@pytest.fixture(scope="session")
def project_root():
    return ROOT


@pytest.fixture(scope="session")
def sample_dir():
    """仓库自带的样本采集数据（4 张 A10，其中一张过热、一张 ECC 有历史错误）"""
    assert SAMPLE_DIR.is_dir(), f"样本数据目录不存在：{SAMPLE_DIR}"
    return SAMPLE_DIR


@pytest.fixture
def workdir(tmp_path):
    """把样本数据复制到临时 data 目录，避免测试污染仓库"""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    for item in SAMPLE_DIR.iterdir():
        if item.is_file():
            shutil.copy(item, data_dir / item.name)
    return data_dir
