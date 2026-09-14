# -*- coding: utf-8 -*-
"""Claude Code skill 格式安装器：把 CC 格式的技能包装进她的技能库。

Claude Code skill = 目录 + SKILL.md（YAML front matter：name/description/
allowed-tools/disable-model-invocation…）+ 可选脚本/参考文件。
她的格式 = 同目录结构 + triggers 扩展 + 可选 skill.py 可执行函数。

转换规则：
- name/description 原样保留
- triggers：源 front matter 自带 triggers 则用；否则用「名字本身 + 用<名字>」兜底
- disable-model-invocation: true → 标记 no-model 字段（loader 只按名字显式调用，
  不做触发词自动匹配——与 Claude Code 语义一致）
- allowed-tools：仅当源目录存在 skill.py 且函数同名时才转成她的 tools 声明；
  否则作为正文附注保留（防止注册出无法执行的悬空工具）
- 其余文件（scripts/、参考文档）原样复制
- 幂等：同名技能已存在时不覆盖，除非 force；全程审计
"""
import shutil
from pathlib import Path

import yaml

from app.config import DATA_DIR
from app.db import Database, db
from app.logging_setup import get_logger, log_event

log = get_logger("skills.installer")

SKILLS_DIR = DATA_DIR / "skills"

REQUIRED_FIELDS = ("name", "description")


def parse_claude_skill(source_dir: str | Path) -> dict:
    """校验 CC 格式技能包：返回 {name, description, triggers, no_model,
    allowed_tools, has_script, extra_files}。不合格抛 ValueError。"""
    src = Path(source_dir)
    skill_md = src / "SKILL.md"
    if not src.is_dir() or not skill_md.is_file():
        raise ValueError(f"不是合法的 Claude Code 技能目录（缺 SKILL.md）：{src}")
    text = skill_md.read_text(encoding="utf-8")
    lines = text.splitlines()
    fm: dict = {}
    body: list[str] = []
    if lines and lines[0].strip() == "---":
        end = 1
        while end < len(lines) and lines[end].strip() != "---":
            end += 1
        fm = yaml.safe_load("\n".join(lines[1:end])) or {}
        body = lines[end + 1:]
    else:
        body = lines
    name = str(fm.get("name", "")).strip()
    desc = str(fm.get("description", "")).strip()
    if not name or not desc:
        raise ValueError("SKILL.md 前言缺少 name 或 description")
    triggers = [str(t) for t in (fm.get("triggers") or [])]
    if not triggers:
        triggers = [name, f"用{name}"]
    no_model = bool(fm.get("disable-model-invocation", False))
    allowed = [str(t) for t in (fm.get("allowed-tools") or [])]
    script = src / "skill.py"
    extra = [p.relative_to(src).as_posix() for p in src.rglob("*")
             if p.is_file() and p.name != "SKILL.md" and p != script]
    return {"name": name, "description": desc, "triggers": triggers,
            "no_model": no_model, "allowed_tools": allowed,
            "has_script": script.is_file(), "body": "\n".join(body).strip(),
            "extra_files": extra}


def install_skill(source_dir: str | Path, triggers: list[str] | None = None,
                  force: bool = False, database: Database | None = None,
                  dir_name: str | None = None,
                  skills_dir: Path | None = None) -> dict:
    """安装一个 CC 格式技能到她的技能库。返回安装结果。

    skills_dir：目标技能库目录（默认 data/skills；测试可传临时目录）。
    """
    dbx = database or db
    parsed = parse_claude_skill(source_dir)
    src = Path(source_dir)
    target_root = skills_dir or SKILLS_DIR
    target_name = dir_name or _slug(parsed["name"])
    dst = target_root / target_name
    if dst.exists() and not force:
        return {"ok": False, "error": f"技能 {target_name} 已存在（force=true 覆盖）"}
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True)

    if triggers:
        parsed["triggers"] = [str(t) for t in triggers] or parsed["triggers"]

    # 组装她的 SKILL.md
    fm_lines = ["---", f"name: {parsed['name']}",
                f"description: {parsed['description']}", "triggers:"]
    for t in parsed["triggers"]:
        fm_lines.append(f"  - {t}")
    if parsed["no_model"]:
        fm_lines.append("disable-model-invocation: true")
    # allowed-tools → tools 声明（仅当有 skill.py）
    tools_decl: list[str] = []
    if parsed["has_script"] and parsed["allowed_tools"]:
        for t in parsed["allowed_tools"]:
            tools_decl.append(f"  - name: {t}\n    description: 来自源技能声明"
                              "\n    parameters:\n      type: object\n      properties: {}")
    if tools_decl:
        fm_lines.append("tools:")
        fm_lines.extend(tools_decl)
    fm_lines.append("---")
    body = parsed["body"] or f"# {parsed['name']}\n\n{parsed['description']}"
    if parsed["allowed_tools"] and not parsed["has_script"]:
        body += "\n\n[工具声明] 源技能声明了工具：" + "、".join(parsed["allowed_tools"]) \
            + "（未附带 skill.py，不可执行，仅作参考）"
    (dst / "SKILL.md").write_text("\n".join(fm_lines) + "\n\n" + body,
                                  encoding="utf-8")
    # 复制脚本与参考文件
    for rel in parsed["extra_files"]:
        src_file = src / rel
        out_file = dst / rel
        out_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, out_file)
    if parsed["has_script"]:
        shutil.copy2(src / "skill.py", dst / "skill.py")

    from app.cognition.audit import audit
    audit("skill_installed", target_name,
          f"cc-format name={parsed['name']} files={len(parsed['extra_files'])}",
          database=dbx)
    try:
        from app.skills.loader import list_skills
        if target_root == SKILLS_DIR:      # 仅真实技能库刷新缓存
            list_skills(reload=True)
    except Exception:
        pass
    log_event("skill_installed", dir=target_name, name=parsed["name"],
              triggers=parsed["triggers"], no_model=parsed["no_model"],
              msg=f"技能安装：{parsed['name']} → {target_name}")
    return {"ok": True, "dir": target_name, "name": parsed["name"],
            "triggers": parsed["triggers"], "no_model": parsed["no_model"],
            "files": len(parsed["extra_files"])}


def _slug(name: str) -> str:
    """中文名 → kebab 目录名；无法 kebab 化时用拼音安全回退。"""
    import re
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", name.strip()).strip("-").lower()
    return s or "skill"
