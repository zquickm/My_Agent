"""定义角色配置，按父会话的授权范围逐层收窄能力。"""

from dataclasses import dataclass, replace
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app import models

Name = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
DEFAULT_CHILD = "general-purpose"
DEFAULT_PROMPT = "你是 My_Agent，需要事实信息时使用可用工具，根据结果回答。"


class RoleSettings(BaseModel):
    """省略工具列表时继承，空列表表示不开放普通工具。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: Name
    description: str = Field(min_length=1, max_length=500)
    tools: frozenset[Name] | None = None
    disallowed_tools: frozenset[Name] = frozenset()
    disabled_skills: frozenset[Name] = frozenset()

    def spec(self, prompt: str, model: str | None = None, reasoning_effort: str | None = None) -> "AgentSpec":
        return AgentSpec(prompt, model, self.tools, self.disallowed_tools, self.disabled_skills, reasoning_effort)


class AgentHeader(RoleSettings):
    reasoning_effort: str | None = Field(default=None, min_length=1)
    version: str = Field(min_length=1)
    model: str | None = Field(default=None, min_length=1)


class TemporaryAgent(RoleSettings):
    """由调用程序随请求提供，不允许指定模型或覆盖已注册的角色。"""

    prompt: str = Field(min_length=1, max_length=8000)


@dataclass(frozen=True)
class AgentSpec:
    prompt: str
    model: str | None = None
    tools: frozenset[str] | None = None
    disallowed_tools: frozenset[str] = frozenset()
    disabled_skills: frozenset[str] = frozenset()

    reasoning_effort: str | None = None

    def resolve(self, model: str | None = None, effort: str | None = None) -> "AgentSpec":
        if effort is None and (model is None or model == (self.model or models.catalog.default_model)):
            effort = self.reasoning_effort
        chosen, level = models.resolve_model(self.model if model is None else model, effort)
        return replace(self, model=chosen, reasoning_effort=level)

    def inherit(self, parent: "AgentSpec") -> "AgentSpec":
        """继承父级上限，子级只能缩小可用范围。"""
        allowed = self.tools
        if parent.tools is not None:
            allowed = parent.tools if allowed is None else parent.tools & allowed
        selected = parent.resolve(self.model, self.reasoning_effort)
        return AgentSpec(
            self.prompt, selected.model, allowed,
            parent.disallowed_tools | self.disallowed_tools,
            parent.disabled_skills | self.disabled_skills,
            selected.reasoning_effort,
        )

    def permits(self, name: str) -> bool:
        return name not in self.disallowed_tools and (self.tools is None or name in self.tools)

    def permits_skill(self, name: str) -> bool:
        """普通工具白名单独立于技能目录，禁用加载器时同时关闭显式技能入口。"""
        return name not in self.disabled_skills and "load_skill" not in self.disallowed_tools
