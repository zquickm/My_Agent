"""统一解析模型和思考强度，目录只在启动时读取。"""
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config import MODELS_PATH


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


class ModelConfig(Settings):
    name: str = Field(min_length=1)
    reasoning: ReasoningConfig | None = None
    replay_reasoning: bool = False


class ModelCatalog(Settings):
    default_model: str
    models: dict[str, ModelConfig]

    @model_validator(mode="after")
    def validate_default(self) -> Self:
        if self.default_model not in self.models or not all(self.models):
            raise ValueError("模型编号不能为空，默认模型须在目录中")
        return self


def load_models() -> ModelCatalog:
    return ModelCatalog.model_validate(yaml.safe_load(MODELS_PATH.read_text(encoding="utf-8")))


catalog = load_models()


def list_models() -> list[dict]:
    return [
        dict(id=key, name=item.name,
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
