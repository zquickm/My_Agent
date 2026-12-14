"""本地开发入口，应用代码交给 Uvicorn 重载，工具插件仍由应用热更新。"""

from pathlib import Path

import uvicorn


if __name__ == "__main__":
    app_dir = Path(__file__).resolve().parent / "app"
    uvicorn.run(
        "app.main:app", host="127.0.0.1", port=8000,
        reload=True, reload_dirs=[str(app_dir)],
        reload_excludes=[str(app_dir / "tool_plugins")],
    )
