"""使用模拟处理器和真实图像文件验证 SAM3 并发调用，不下载模型或占用 GPU。"""

import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.tool_plugins import sam3_tool as plugin


@unittest.skipUnless(all(find_spec(name) for name in ("torch", "PIL", "numpy")), "需要安装图像处理依赖")
class Sam3Outputs(unittest.TestCase):
    def test_concurrent_outputs_and_failure(self):
        import numpy as np
        import torch
        from PIL import Image

        class Processor:
            def set_image(self, image):
                return image.size

            def set_text_prompt(self, prompt, state):
                if prompt == "fail":
                    raise RuntimeError("模拟推理失败")
                width, height = state
                mask = torch.zeros(1, 1, height, width)
                mask[0, 0, 0, int(prompt)] = 1
                return dict(masks=mask, boxes=torch.zeros((1, 4)), scores=torch.tensor([self.confidence_threshold]))

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(plugin, "INPUT_DIR", root))
        self.enterContext(patch.object(plugin, "OUTPUT_DIR", root / "results"))
        self.enterContext(patch.object(plugin, "_processor", Processor()))
        self.enterContext(patch.dict(sys.modules, {
            "sam3.model_builder": SimpleNamespace(build_sam3_image_model=None),
            "sam3.model.sam3_image_processor": SimpleNamespace(Sam3Processor=Processor),
        }))
        self.enterContext(patch.object(torch.cuda, "is_available", return_value=True))
        self.enterContext(patch.object(torch.cuda, "is_bf16_supported", return_value=False))
        barrier = threading.Barrier(4, timeout=8)

        def run(i):
            path = f"{i}.png"
            Image.new("RGB", (8 + i, 5), (i * 40, 5, 6)).save(root / path)
            barrier.wait()
            args = plugin.Args(image_path=path, prompt=str(i), confidence_threshold=(i + 1) / 10)
            return json.loads(plugin.run(args))

        with ThreadPoolExecutor(4) as executor:
            records = list(executor.map(run, range(4)))
        self.assertEqual(len({Path(r["mask_path"]).parent for r in records}), 4)
        for i, record in enumerate(records):
            mask, preview, data = (Path(record[key]) for key in ("mask_path", "preview_path", "instances_path"))
            self.assertEqual(mask.parent, preview.parent)
            self.assertEqual(mask.parent, data.parent)
            with Image.open(mask) as binary, Image.open(preview) as image, np.load(data) as instances:
                self.assertEqual(binary.size, (8 + i, 5))
                self.assertEqual(image.size, binary.size)
                self.assertEqual(binary.getpixel((i, 0)), 255)
                self.assertTrue(instances["masks"][0, 0, i])
                self.assertEqual(instances["masks"].sum(), 1)
                self.assertAlmostEqual(instances["scores"][0], (i + 1) / 10)
                self.assertEqual(image.getpixel((0, 1)), (i * 40, 5, 6))

        with self.assertRaisesRegex(RuntimeError, "模拟推理失败"):
            plugin.run(plugin.Args(image_path="1.png", prompt="fail"))
        self.assertFalse(plugin._lock.locked())
        result = plugin.run(plugin.Args(image_path="1.png", prompt="1"))
        self.assertEqual(json.loads(result)["status"], "success")
