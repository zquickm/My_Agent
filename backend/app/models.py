"""启动时加载并校验模型能力、思考档位和上下文压缩策略。"""

from math import ceil
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import MODELS_PATH


TokenCount = Annotated[int, Field(strict=True, gt=0)]
Ratio = Annotated[float, Field(strict=True, gt=0, lt=1)]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ReasoningConfig(Settings):
    levels: list[str] = Field(min_length=1)
    default: str
    format: Literal["thinking", "reasoning_effort"]

    @model_validator(mode="after")
    def validate_levels(self) -> Self:
        if self.default not in self.levels or not all(self.levels) or len(set(self.levels)) != len(self.levels):
            raise ValueError("思考档位必须非空、唯一且包含默认档位")
        return self


class CompactionConfig(Settings):
    reserve_ratio: Ratio
    reserve_min_tokens: TokenCount
    precompact_ratio: Ratio
    keep_ratio: Ratio
    keep_max_tokens: TokenCount
    keep_overflow_ratio: Ratio = 0.20
    summary_max_tokens: TokenCount
    summary_model: str | None = Field(default=None, min_length=1)

    def reserve(self, window: int) -> int:
        return max(self.reserve_min_tokens, ceil(window * self.reserve_ratio))


class ContextConfig(Settings):
    max_context_window: TokenCount
    context_window: TokenCount
    max_output_tokens: TokenCount
    max_input_tokens: TokenCount | None = None

    @model_validator(mode="after")
    def validate_limits(self) -> Self:
        if self.context_window > self.max_context_window:
            raise ValueError("配置窗口不能超过模型总窗口")
        if self.max_input_tokens and self.max_input_tokens > self.max_context_window:
            raise ValueError("输入上限不能超过模型总窗口")
        if self.max_output_tokens > self.max_context_window:
            raise ValueError("输出上限不能超过模型总窗口")
        return self


class ModelConfig(Settings):
    name: str = Field(min_length=1)
    reasoning: ReasoningConfig | None = None
    replay_reasoning: bool = False
    stream_usage: bool = False
    context: ContextConfig | None = None


class ModelCatalog(Settings):
    default_model: str
    models: dict[str, ModelConfig]
    compaction: CompactionConfig

    @model_validator(mode="after")
    def validate_catalog(self) -> Self:
        if self.default_model not in self.models or not all(self.models):
            raise ValueError("模型编号不能为空，默认模型须在目录中")

        policy = self.compaction
        if policy.summary_model is not None and policy.summary_model not in self.models:
            raise ValueError("摘要模型须在模型目录中")

        for model_id, model in self.models.items():
            limits = model.context
            if limits is None:
                raise ValueError(f"{model_id} 缺少上下文配置")
            if policy.reserve_min_tokens >= limits.context_window:
                raise ValueError(f"{model_id} 的最低预留量必须小于配置窗口")
            if policy.summary_model in (None, model_id):
                if policy.summary_max_tokens > limits.max_output_tokens:
                    raise ValueError(f"{model_id} 的输出上限小于摘要输出配置")
        return self


def load_models() -> ModelCatalog:
    data = yaml.safe_load(MODELS_PATH.read_text(encoding="utf-8"))
    return ModelCatalog.model_validate(data)


catalog = load_models()


def list_models() -> list[dict]:
    return [
        dict(id=key, name=item.name,
             context_window=item.context.context_window if item.context else None,
             reasoning_levels=item.reasoning.levels if item.reasoning else [],
             default_effort=item.reasoning.default if item.reasoning else None)
        for key, item in catalog.models.items()
    ]


def get_model(model_id: str) -> ModelConfig:
    if model_id not in catalog.models:
        raise ValueError("模型未在 models.yaml 中配置")
    return catalog.models[model_id]


def resolve_model(model: str | None, reasoning_effort: str | None) -> tuple[str, str | None]:
    selected = catalog.default_model if model is None else model
    config = get_model(selected).reasoning
    if reasoning_effort is None:
        return selected, config.default if config else None
    if not config or reasoning_effort not in config.levels:
        raise ValueError("当前模型不支持所选思考强度")
    return selected, reasoning_effort


def resolve_summary_model(active_model: str) -> str:
    """未指定摘要模型时，继承本轮实际使用的模型。"""
    get_model(active_model)
    return catalog.compaction.summary_model or active_model
