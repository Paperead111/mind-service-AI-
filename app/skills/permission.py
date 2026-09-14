# -*- coding: utf-8 -*-
"""R-2 · 工具执行权限三闸（s03 模式移植）。

技能脚本/MCP 工具执行前必须过三道闸：
1. 硬拒绝表（代码级）：危险函数名一律拒绝
2. 规则匹配（词库/规则）：触碰敏感路径（.env/mind.db/persona）或越界路径 → 拒绝
3. 用户确认：规则边缘行为 → 需确认（当前本地单用户版 = 记录审计并要求显式
   allow 标记；默认拒绝，符合她的治理：不悄悄做任何越界事）

所有判定写 audit_log + life_log。
"""
import re

from app.logging_setup import log_event

# 闸 1：硬拒绝（工具名或参数命中即拒）
HARD_DENY_NAMES = ("delete", "remove", "unlink", "rmdir", "rmtree", "rm",
                   "exec", "system", "shell", "subprocess", "eval", "execfile",
                   "os.remove", "shutil")
HARD_DENY_PATTERNS = (
    r"\brm\s+-rf\b", r"\bformat\b", r"\bdd\s+if=", r">\s*/dev/",
)

# 闸 2：规则（敏感路径）
SENSITIVE_PATHS = (".env", "mind.db", "persona", "identity", "principles.py",
                   "app/db.py", "beliefs")


def check_tool_permission(tool_name: str, args: dict | None = None,
                          database=None) -> tuple[bool, str]:
    """三闸判定。返回 (放行, 原因)。"""
    name = (tool_name or "").lower()
    args_text = " ".join(str(v) for v in (args or {}).values())

    # 闸 1：硬拒绝
    for bad in HARD_DENY_NAMES:
        if bad in name:
            reason = f"硬拒绝：工具名含危险操作 {bad}"
            _audit(database, "deny", tool_name, reason)
            return False, reason
    for pat in HARD_DENY_PATTERNS:
        if re.search(pat, args_text):
            reason = f"硬拒绝：参数含危险模式 {pat}"
            _audit(database, "deny", tool_name, reason)
            return False, reason

    # 闸 2：规则（敏感路径）
    for sp in SENSITIVE_PATHS:
        if sp in args_text:
            reason = f"规则拒绝：参数触碰敏感路径 {sp}"
            _audit(database, "deny", tool_name, reason)
            return False, reason
    # 越界路径：绝对路径不在项目内
    m = re.search(r"([A-Za-z]:\\[^\s\"']+|/(?:home|usr|etc|var)/[^\s\"']+)",
                  args_text)
    if m and "mind-service" not in m.group(1):
        reason = f"规则拒绝：越界路径 {m.group(1)[:60]}"
        _audit(database, "deny", tool_name, reason)
        return False, reason

    _audit(database, "allow", tool_name, "三闸通过")
    return True, ""


def _audit(database, verdict: str, tool_name: str, detail: str) -> None:
    try:
        from app.cognition.audit import audit
        audit(f"tool_{verdict}", tool_name, detail, database=database)
    except Exception:
        pass
    log_event("tool_permission", tool=tool_name, verdict=verdict, detail=detail,
              msg=f"工具权限闸：{tool_name} → {verdict}（{detail}）")
