"""全局配置：唯一从环境读取秘密的地方，其他模块只从这里 import。"""
import os
from pathlib import Path

from dotenv import load_dotenv

# 本文件在 backend/app/ 下，项目根是上一级，.env 就放在那里
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

API_KEY = os.getenv("LLM_API_KEY", "")
BASE_URL = os.getenv("LLM_BASE_URL", "")
MODELS_PATH = BASE_DIR / "models.yaml"

# 子任务时限覆盖工具执行和最终报告生成，独立于工具轮数。
SUBAGENT_TIMEOUT_SECONDS = int(os.getenv("SUBAGENT_TIMEOUT_SECONDS", "300"))
if SUBAGENT_TIMEOUT_SECONDS <= 0:
    raise ValueError("SUBAGENT_TIMEOUT_SECONDS 必须是正整数")
