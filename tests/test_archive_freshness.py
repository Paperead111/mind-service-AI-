"""档案新鲜度强制检查：改了代码没更新《她-完整代码档案.md》→ 测试红。

用户规则：每次做完都要更新档案。本测试把这条规则变成机械保障——
比对 ORDER 收录文件的最新 mtime 与档案 mtime，源文件更新则失败并给出修复命令。

运行：python -m pytest tests/test_archive_freshness.py -q
"""
import sys
import unittest
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ARCHIVE = ROOT / "她-完整代码档案.md"
TOLERANCE_SECONDS = 2.0     # Windows mtime 分辨率与同秒写入容差

sys.path.insert(0, str(ROOT / "scripts"))


@pytest.mark.archival
class TestArchiveFreshness(unittest.TestCase):
    def test_archive_exists(self):
        self.assertTrue(ARCHIVE.is_file(),
                        "档案不存在：请运行 python scripts/build_archive.py")

    def test_archive_not_stale(self):
        """ORDER 里任何文件比档案新 → 档案过期（跑一次生成器即可）。"""
        import build_archive as ba
        archive_mtime = ARCHIVE.stat().st_mtime
        stale: list[str] = []
        for rel in [f for _, files in ba.ORDER for f in files]:
            path = ROOT / rel
            if not path.is_file():
                continue
            if path.stat().st_mtime > archive_mtime + TOLERANCE_SECONDS:
                stale.append(rel)
        self.assertEqual(
            stale, [],
            "《她-完整代码档案.md》已过期（这些文件在档案生成后被改过）：\n  "
            + "\n  ".join(stale[:15])
            + "\n修复：python scripts/build_archive.py")

    def test_new_source_files_registered(self):
        """app/ 下新增的 .py 必须登记进 ORDER，否则档案会漏文件。"""
        import build_archive as ba
        listed = {f for _, files in ba.ORDER for f in files}
        missing = []
        for py in sorted((ROOT / "app").rglob("*.py")):
            if "__pycache__" in str(py):
                continue
            rel = py.relative_to(ROOT).as_posix()
            if rel.endswith("__init__.py"):
                continue
            if rel not in listed:
                missing.append(rel)
        self.assertEqual(missing, [],
                         "以下 app/ 文件未登记进档案 ORDER：\n  "
                         + "\n  ".join(missing[:15])
                         + "\n修复：在 scripts/build_archive.py 的 ORDER 里登记")


if __name__ == "__main__":
    unittest.main()
