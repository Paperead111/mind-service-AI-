"""人格容器加载器：读 data/persona/<id>/ 下的人格包。

人格包结构（三层，与模型解耦）：
- identity.md               锚点层：身份坐标（必需）
- voice/base.yaml           风格层：说话规则（必需）
- voice/no-go.md            禁语清单（可选）
- model-tunings/*.yaml      补偿层：每模型一份（可选）

R10 零静态输出：不再加载 phrases.md（场景语料已废除），人格包只存规则与处方。
换人格 = 换一个目录；换模型 = 换一份 model-tunings yaml。
"""
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from app.config import PERSONA_DIR, settings


@dataclass
class ModelTuning:
    """补偿层：一个模型的自然倾向 + 增强/抑制处方。"""
    model: str
    natural_tendencies: list[str] = field(default_factory=list)
    enhance: list[str] = field(default_factory=list)
    suppress: list[str] = field(default_factory=list)
    self_checks: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> "ModelTuning":
        return cls(
            model=str(data.get("model", "")),
            natural_tendencies=list(data.get("natural_tendencies", [])),
            enhance=list(data.get("enhance", [])),
            suppress=list(data.get("suppress", [])),
            self_checks=list(data.get("self_checks", [])),
        )


@dataclass
class VoiceRules:
    """风格层：说话规则 + 情境反应层（ex-skill 结构移植）。

    affect_logic / relationship_behavior：{标题: [规则]} 两组映射，
    每条规则必须是「什么情境下怎么做」；旧人格包没有这两键也能正常加载（空字典）。
    """
    short_sentence_max_chars: int = 25
    blank_line_between_paragraphs: bool = True
    no_structural_markers: list[str] = field(default_factory=list)
    tone_rules: list[str] = field(default_factory=list)
    texture_rules: list[str] = field(default_factory=list)
    banned_sentence_patterns: list[str] = field(default_factory=list)
    colloquial_replacements: dict = field(default_factory=dict)
    emotion_layer: list[str] = field(default_factory=list)
    paragraph_rules: list[str] = field(default_factory=list)
    anti_repetition: bool = True
    affect_logic: dict = field(default_factory=dict)
    relationship_behavior: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict) -> "VoiceRules":
        return cls(
            short_sentence_max_chars=int(data.get("short_sentence_max_chars", 25)),
            blank_line_between_paragraphs=bool(data.get("blank_line_between_paragraphs", True)),
            no_structural_markers=list(data.get("no_structural_markers", [])),
            tone_rules=list(data.get("tone_rules", [])),
            texture_rules=list(data.get("texture_rules", [])),
            banned_sentence_patterns=list(data.get("banned_sentence_patterns", [])),
            colloquial_replacements=dict(data.get("colloquial_replacements", {})),
            emotion_layer=list(data.get("emotion_layer", [])),
            paragraph_rules=list(data.get("paragraph_rules", [])),
            anti_repetition=bool(data.get("anti_repetition", True)),
            affect_logic=_groups(data.get("affect_logic")),
            relationship_behavior=_groups(data.get("relationship_behavior")),
        )


def _groups(data) -> dict:
    """情境反应组：{标题: [规则]}，只收非空字符串；坏数据安全降级为空。"""
    out: dict = {}
    if not isinstance(data, dict):
        return out
    for title, items in data.items():
        title = str(title).strip()
        rules = [str(x).strip() for x in (items or [])
                 if str(x).strip()] if isinstance(items, (list, tuple)) else []
        if title and rules:
            out[title] = rules
    return out


@dataclass
class Persona:
    persona_id: str
    path: Path
    identity: str
    voice: VoiceRules
    no_go: list[str] = field(default_factory=list)
    tunings: dict[str, ModelTuning] = field(default_factory=dict)

    def tuning_for(self, model_id: str) -> ModelTuning | None:
        return self.tunings.get(model_id)


def load_persona(persona_id: str | None = None) -> Persona:
    pid = persona_id or settings.persona_id
    base = PERSONA_DIR / pid
    if not base.is_dir():
        raise FileNotFoundError(f"人格包不存在：{base}（可用：{list_personas()}）")

    identity_file = base / "identity.md"
    if not identity_file.is_file():
        raise FileNotFoundError(f"人格包缺锚点层文件：{identity_file}")
    identity = identity_file.read_text(encoding="utf-8")

    voice_file = base / "voice" / "base.yaml"
    if not voice_file.is_file():
        raise FileNotFoundError(f"人格包缺风格层文件：{voice_file}")
    voice = VoiceRules.from_dict(yaml.safe_load(voice_file.read_text(encoding="utf-8")) or {})

    no_go = _parse_no_go(base / "voice" / "no-go.md")

    tunings: dict[str, ModelTuning] = {}
    tunings_dir = base / "model-tunings"
    if tunings_dir.is_dir():
        for f in sorted(tunings_dir.glob("*.yaml")):
            data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            t = ModelTuning.from_dict(data)
            if t.model:
                tunings[t.model] = t

    return Persona(pid, base, identity, voice, no_go, tunings)


def _parse_no_go(path: Path) -> list[str]:
    """no-go.md 里所有 "- xxx" 行 → 禁语短语列表。"""
    if not path.is_file():
        return []
    items = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("- "):
            item = line[2:].strip()
            if item:
                items.append(item)
    return items


def list_personas() -> list[str]:
    if not PERSONA_DIR.is_dir():
        return []
    return sorted(p.name for p in PERSONA_DIR.iterdir() if p.is_dir())
