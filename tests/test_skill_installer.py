"""Claude Code 技能格式安装器测试。

运行：python -m pytest tests/test_skill_installer.py -q
"""
import shutil
import unittest
from pathlib import Path

from app.db import Database
from app.skills.installer import install_skill, parse_claude_skill

TEST_DB = Path(r"D:\DeepSeek Harness\mind-service\.tmp\test_installer.db")
TMP_ROOT = Path(r"D:\DeepSeek Harness\mind-service\.tmp\cc_skills_test")


class InstallerCase(unittest.TestCase):
    def setUp(self):
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()
        self.db = Database(TEST_DB)
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
        TMP_ROOT.mkdir(parents=True)
        self.skills_dir = TMP_ROOT / "installed"
        self.skills_dir.mkdir()

    def tearDown(self):
        self.db.close()
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(TEST_DB) + suffix)
            if p.exists():
                p.unlink()
        shutil.rmtree(TMP_ROOT, ignore_errors=True)

    def make_source(self, name="测试技能", extra_front="", body="正文内容", with_script=True):
        src = TMP_ROOT / "src"
        shutil.rmtree(src, ignore_errors=True)
        src.mkdir()
        (src / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: 一个测试技能{extra_front}\n---\n{body}",
            encoding="utf-8")
        (src / "参考.md").write_text("参考文档内容", encoding="utf-8")
        if with_script:
            (src / "skill.py").write_text(
                "def hello(args):\n    return 'hi'\n", encoding="utf-8")
        return src


class TestParse(InstallerCase):
    def test_parse_ok(self):
        p = parse_claude_skill(self.make_source())
        self.assertEqual(p["name"], "测试技能")
        self.assertEqual(p["triggers"], ["测试技能", "用测试技能"])
        self.assertFalse(p["no_model"])

    def test_parse_missing_name(self):
        src = TMP_ROOT / "bad"
        src.mkdir()
        (src / "SKILL.md").write_text("---\ndescription: x\n---\n正文", encoding="utf-8")
        with self.assertRaises(ValueError):
            parse_claude_skill(src)

    def test_parse_not_dir(self):
        with self.assertRaises(ValueError):
            parse_claude_skill(TMP_ROOT / "不存在")


class TestInstall(InstallerCase):
    def test_install_and_convert(self):
        src = self.make_source()
        r = install_skill(src, skills_dir=self.skills_dir, database=self.db)
        self.assertTrue(r["ok"])
        installed = self.skills_dir / r["dir"]
        fm = (installed / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("name: 测试技能", fm)
        self.assertIn("  - 用测试技能", fm)
        self.assertTrue((installed / "参考.md").is_file())
        self.assertTrue((installed / "skill.py").is_file())
        # 审计留痕
        row = self.db.conn().execute(
            "SELECT * FROM audit_log WHERE action='skill_installed'").fetchone()
        self.assertIsNotNone(row)

    def test_idempotent_without_force(self):
        src = self.make_source()
        self.assertTrue(install_skill(src, skills_dir=self.skills_dir,
                                      database=self.db)["ok"])
        r2 = install_skill(src, skills_dir=self.skills_dir, database=self.db)
        self.assertFalse(r2["ok"])
        r3 = install_skill(src, force=True, skills_dir=self.skills_dir,
                           database=self.db)
        self.assertTrue(r3["ok"])

    def test_allowed_tools_only_with_script(self):
        src = self.make_source(extra_front="\nallowed-tools:\n  - hello")
        r = install_skill(src, skills_dir=self.skills_dir, database=self.db)
        fm = (self.skills_dir / r["dir"] / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("tools:", fm)
        self.assertIn("hello", fm)
        # 无脚本 → 只作附注，不注册工具
        src2 = self.make_source(name="无脚本技能",
                                extra_front="\nallowed-tools:\n  - foo",
                                with_script=False)
        r2 = install_skill(src2, skills_dir=self.skills_dir, database=self.db)
        fm2 = (self.skills_dir / r2["dir"] / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("tools:", fm2.split("---")[1])
        self.assertIn("不可执行", fm2)

    def test_no_model_flag_and_name_invocation(self):
        src = self.make_source(name="秘密技能",
                               extra_front="\ndisable-model-invocation: true")
        r = install_skill(src, skills_dir=self.skills_dir, database=self.db)
        self.assertTrue(r["no_model"])
        fm = (self.skills_dir / r["dir"] / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("disable-model-invocation: true", fm)


if __name__ == "__main__":
    unittest.main()
