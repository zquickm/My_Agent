"""SAM3 文本分割工具，可由管理中心发现，也可单独运行实验。"""

import json
import os
import threading
from time import perf_counter
from uuid import uuid4

from pydantic import BaseModel, Field

from app.config import BASE_DIR

NAME = "sam3_segment"
VERSION = "1.0.1"
# 在占用工具线程前排队，独立运行时仍由模块内的锁保护处理器。
EXCLUSIVE_RESOURCE = "sam3_processor"
DESCRIPTION = (
    "按简短英文提示词分割 backend/uploads 中的图片，"
    "返回实例数量、掩膜和预览图的文件路径"
)

INPUT_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "artifacts"

_processor = None
_lock = threading.Lock()


class Args(BaseModel):
    image_path: str = Field(
        min_length=1,
        description="相对于 backend/uploads 的图片路径，例如 demo.jpg",
    )
    prompt: str = Field(
        min_length=1,
        max_length=200,
        description="目标的简短英文名称，例如 building",
    )
    confidence_threshold: float = Field(
        default=0.5,
        gt=0,
        lt=1,
        description="目标置信度阈值",
    )


def run(args: Args) -> str:
    global _processor
    started = perf_counter()

    root = INPUT_DIR.resolve()
    image_path = (root / args.image_path).resolve()

    if not image_path.is_relative_to(root):
        raise ValueError("图片必须位于 backend/uploads 内")

    if not image_path.is_file():
        raise FileNotFoundError(f"图片不存在：{args.image_path}")

    prompt = args.prompt.strip()
    if not prompt:
        raise ValueError("提示词不能为空")

    # 扫描工具时不加载推理依赖和模型
    import numpy as np
    import torch
    from PIL import Image, ImageOps
    from sam3.model_builder import build_sam3_image_model
    from sam3.model.sam3_image_processor import Sam3Processor

    if not torch.cuda.is_available():
        raise RuntimeError("需要可用的 CUDA GPU")

    with Image.open(image_path) as source:
        if source.width * source.height > 4_000_000:
            raise ValueError("图片超过 400 万像素，请先裁剪或切片")

        image = ImageOps.exif_transpose(source).convert("RGB")

    # 多个会话共享模型，串行推理避免同时占用显存
    with _lock:
        if _processor is None:
            checkpoint = os.getenv("SAM3_CHECKPOINT", "").strip() or None

            model = build_sam3_image_model(
                device="cuda",
                checkpoint_path=checkpoint,
                eval_mode=True,
            )
            _processor = Sam3Processor(model, device="cuda")

        _processor.confidence_threshold = args.confidence_threshold

        with torch.inference_mode(), torch.autocast(
            device_type="cuda",
            dtype=torch.bfloat16,
            enabled=torch.cuda.is_bf16_supported(),
        ):
            state = _processor.set_image(image)
            result = _processor.set_text_prompt(
                prompt=prompt,
                state=state,
            )

        masks = result["masks"].squeeze(1).detach().cpu().numpy().astype(bool)
        boxes = result["boxes"].detach().float().cpu().numpy()
        scores = result["scores"].detach().float().cpu().numpy()

        del state, result

    output_dir = OUTPUT_DIR / uuid4().hex
    output_dir.mkdir(parents=True)

    mask_image = Image.fromarray(
        masks.any(axis=0).astype(np.uint8) * 255
    )
    mask_image.save(output_dir / "mask.png")

    color_image = Image.new("RGB", image.size, (0, 200, 90))
    overlay = Image.blend(image, color_image, 0.4)
    Image.composite(overlay, image, mask_image).save(
        output_dir / "preview.png"
    )

    # 二值图是实例并集，压缩文件保留每个实例及其框和分数
    np.savez_compressed(
        output_dir / "instances.npz",
        masks=masks,
        boxes=boxes,
        scores=scores,
    )

    return json.dumps(
        {
            "status": "success",
            "prompt": prompt,
            "object_count": int(masks.shape[0]),
            "image_size": {
                "width": image.width,
                "height": image.height,
            },
            "elapsed_seconds": round(perf_counter() - started, 3),
            "mask_path": str(output_dir / "mask.png"),
            "preview_path": str(output_dir / "preview.png"),
            "instances_path": str(output_dir / "instances.npz"),
        },
        ensure_ascii=False,
    )


def close() -> None:
    """释放旧版 SAM3 持有的处理器和模型引用。"""
    global _processor
    with _lock:
        _processor = None


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="测试 SAM3 图片分割")
    parser.add_argument(
        "image_path",
        help="相对于 backend/uploads 的图片路径",
    )
    parser.add_argument("prompt", help="简短英文目标名称")
    parsed = parser.parse_args()

    print(
        run(
            Args(
                image_path=parsed.image_path,
                prompt=parsed.prompt,
            )
        )
    )
