# -*- coding: utf-8 -*-
"""人格锚点治理（代码层）。

identity.md = 灵魂文件。规则：修改本文件 = 修改灵魂；任何变更必须
① 记录（audit_log + life_log）② 告知用户（persona_change_alert，下一轮对话由她自然告知）。

本模块只管检测与留痕；identity.md 不再写治理话——LLM 只读 6 条坐标。
"""
import hashlib
import json
from pathlib import Path

from app.cognition.audit import audit
from app.config import PERSONA_DIR, settings
from app.db import Database, db
from app.logging_setup import log_event

SETTING_FINGERPRINT = "persona_identity_fingerprint"
SETTING_ALERT = "persona_change_alert"


def identity_fingerprint(persona_id: str | None = None) -> str:
    """identity.md 的 sha256 指纹（灵魂文件的完整性基线）。"""
    f = PERSONA_DIR / (persona_id or settings.persona_id) / "identity.md"
    h = hashlib.sha256()
    if f.is_file():
        h.update(f.read_bytes())
    return h.hexdigest()


def check_identity_governance(database: Database | None = None,
                              fingerprint: str | None = None) -> dict:
    """启动时检查一次。

    - 首次：登记基线（不告警）
    - 指纹一致：无事
    - 指纹变化：audit_log + life_log + persona_change_alert（待浮现告知用户）

    fingerprint 参数仅供测试注入（测试不得改真实灵魂文件）。
    """
    from app.proactive.settings import get_setting, set_setting
    dbx = database or db
    fp = fingerprint if fingerprint is not None else identity_fingerprint()
    prev = get_setting(SETTING_FINGERPRINT, dbx)
    if prev is None:
        set_setting(SETTING_FINGERPRINT, fp, dbx)
        log_event("persona_governance", changed=False, baseline=True,
                  msg=f"人格锚点基线登记（{fp[:12]}…）")
        return {"changed": False, "baseline": True}
    if prev == fp:
        return {"changed": False}
    audit("persona_identity_changed", "identity.md",
          f"指纹 {prev[:12]}… → {fp[:12]}…", database=dbx)
    set_setting(SETTING_ALERT,
                json.dumps({"prev": prev[:12], "new": fp[:12]},
                           ensure_ascii=False), dbx)
    set_setting(SETTING_FINGERPRINT, fp, dbx)
    log_event("persona_governance", changed=True,
              prev=prev[:12], new=fp[:12],
              msg="人格锚点文件被修改：已审计并安排告知用户")
    return {"changed": True, "prev": prev, "new": fp}
