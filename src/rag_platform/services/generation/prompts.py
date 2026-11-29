"""Versioned prompt files and per-model profiles; no prompt prose lives in this module.

A prompt file has `---` front matter (`name`, `version`) and `<!-- section: system|user -->`
parts. `{{name}}` is replaced in one pass (substituted text is never re-scanned), and a
`{{#block}}...{{/block}}` part repeats per item. Retrieved text is untrusted data: it is only
ever placed inside the file's own delimiters, with delimiter-like tags defanged first.
"""

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from rag_platform.llm.provider import Message
from rag_platform.services.generation.verifier import PackedUnit

ROOT = Path(__file__).resolve().parents[4]
PROMPTS_DIR = ROOT / "prompts"
PROFILES_DIR = ROOT / "config" / "prompt_profiles"

_SECTION = re.compile(r"<!--\s*section:\s*(system|user)\s*-->")
_BLOCK = re.compile(r"\{\{#(\w+)\}\}\n?(.*?)\{\{/\1\}\}\n?", re.DOTALL)
_VAR = re.compile(r"\{\{(\w+)\}\}")
_DELIM = re.compile(
    r"<\s*/?\s*(?:passage|retrieved_data|conversation|system|assistant|user)\b", re.IGNORECASE
)


class PromptError(ValueError):
    pass


class PromptProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    system_style: Literal["system_role", "user_prefix"] = "system_role"
    stop: list[str] = Field(default_factory=list, max_length=8)


def defang(text: str) -> str:
    """Neutralise anything that looks like one of our delimiters or a chat role tag."""
    return _DELIM.sub(lambda m: "‹" + m.group(0)[1:], text)


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    version: str
    sha: str  # sha256 of the file bytes: any edit changes `reported_version`
    system: str
    user: str

    @property
    def reported_version(self) -> str:
        return f"{self.name}@{self.version}+{self.sha[:8]}"


def load_prompt(name: str, directory: Path | None = None) -> PromptTemplate:
    path = (directory or PROMPTS_DIR) / f"{name}.md"
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    m = re.match(r"---\n(.*?)\n---\n", text, re.DOTALL)
    if not m:
        raise PromptError(f"{path.name}: missing front matter")
    meta = dict(
        (k.strip(), v.strip()) for k, _, v in (ln.partition(":") for ln in m.group(1).splitlines())
    )
    if meta.get("name") != name or not meta.get("version"):
        raise PromptError(f"{path.name}: front matter needs name={name} and a version")
    parts = _SECTION.split(text[m.end() :])
    sections = {parts[i]: parts[i + 1].strip("\n") for i in range(1, len(parts) - 1, 2)}
    if set(sections) != {"system", "user"}:
        raise PromptError(f"{path.name}: needs system and user sections")
    return PromptTemplate(
        name=name,
        version=meta["version"],
        sha=hashlib.sha256(raw).hexdigest(),
        system=sections["system"],
        user=sections["user"],
    )


def load_profile(model_name: str, directory: Path | None = None) -> PromptProfile:
    d = directory or PROFILES_DIR
    safe = re.sub(r"[^A-Za-z0-9_-]", "", model_name)
    path = d / f"{safe}.json"
    if not safe or not path.is_file():
        path = d / "default.json"
    return PromptProfile.model_validate(json.loads(path.read_text(encoding="utf-8")))


def render_template(
    template: str, values: Mapping[str, str], blocks: Mapping[str, Sequence[Mapping[str, str]]]
) -> str:
    def fill(body: str, item: Mapping[str, str]) -> str:
        return _VAR.sub(lambda v: str(item.get(v.group(1), "")), body)

    out: list[str] = []
    pos = 0
    for m in _BLOCK.finditer(template):  # block output is appended, never re-scanned
        out.append(fill(template[pos : m.start()], values))
        out.extend(fill(m.group(2), item) for item in blocks.get(m.group(1), ()))
        pos = m.end()
    out.append(fill(template[pos:], values))
    return "".join(out)


def build_messages(
    template: PromptTemplate,
    profile: PromptProfile,
    values: Mapping[str, str],
    blocks: Mapping[str, Sequence[Mapping[str, str]]],
) -> list[Message]:
    system = template.system
    user = render_template(template.user, values, blocks)
    if profile.system_style == "user_prefix":
        return [{"role": "user", "content": f"{system}\n\n{user}"}]
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def render_answer_prompt(
    question: str,
    context: Iterable[PackedUnit],
    profile: PromptProfile,
    template: PromptTemplate | None = None,
) -> list[Message]:
    tpl = template or load_prompt("rag-answer")
    passages = [
        {"id": u.parent_id, "children": defang(",".join(u.child_ids)), "text": defang(u.text)}
        for u in context
    ]
    return build_messages(tpl, profile, {"question": defang(question)}, {"passage": passages})
