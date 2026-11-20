"""组合公共规则、角色规则和专项任务规则，按明确版本读取本地提示词。

模型调用必须传入本次配置的版本，避免全局配置覆盖请求自己的选择。
缓存以显式的任务名和版本为键，不缓存尚未解析的默认版本。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
import re

from app.config import get_settings

PROMPT_DIR = Path(__file__).resolve().parent
_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_VERSION = re.compile(r"^v[1-9][0-9]*$")


@dataclass(frozen=True)
class Prompt:
    """记录最终组合文本及来源文件，供执行记录定位实际发送的提示词。"""

    name: str
    version: str
    text: str
    assets: tuple[str, ...]

    @property
    def digest(self) -> str:
        """公共规则变化也会改变摘要，因此校验完整文本而不是单个角色文件。"""
        return sha256(self.text.encode("utf-8")).hexdigest()


@lru_cache(maxsize=64)
def _load_versioned_prompt(name: str, version: str) -> Prompt:
    """按安全文件名读取指定版本；缺失、空文件均失败，绝不静默换成其他版本。"""
    if not _NAME.fullmatch(name) or not _VERSION.fullmatch(version):
        raise ValueError("提示词名称或版本格式不合法")

    # 所有角色任务统一组合公共规则。局部重规划继承完整规划规则，保证两种任务
    # 都返回 PlanOut；版本不存在时直接失败，不走旧格式或其他版本的兼容分支。
    names = ["common"]
    if name != "common":
        names = ["common", *(["planner"] if name == "revision" else []), name]
    assets = tuple(f"{part}.{version}.md" for part in names)
    texts: list[str] = []
    for asset in assets:
        path = PROMPT_DIR / asset
        if not path.is_file():
            raise FileNotFoundError(f"提示词不存在：{asset}")
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError(f"提示词不能为空：{asset}")
        texts.append(text)
    return Prompt(name=name, version=version, text="\n\n".join(texts), assets=assets)


def load_prompt(name: str, version: str | None = None) -> Prompt:
    """先解析当前默认版本再进入缓存；运行中的客户端应始终显式传入版本。"""
    return _load_versioned_prompt(name, version or get_settings().prompt_version)


def prompt_versions() -> dict[str, str]:
    """列出每种任务已安装的最高数字版本，不把它当作当前启用版本。"""
    versions: dict[str, str] = {}
    for path in PROMPT_DIR.glob("*.md"):
        parts = path.name.split(".")
        if len(parts) != 3 or not _NAME.fullmatch(parts[0]) or not _VERSION.fullmatch(parts[1]):
            continue
        name, version, _ = parts
        if name not in versions or int(version[1:]) > int(versions[name][1:]):
            versions[name] = version
    return dict(sorted(versions.items()))
