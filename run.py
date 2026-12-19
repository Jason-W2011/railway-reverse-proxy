"""启动入口：读取 Railway 注入的 $PORT 并用 uvicorn 拉起服务。

用 `python run.py` 启动比在 Procfile 里写 shell 变量展开更稳（不依赖具体构建器）。
"""
import os

import uvicorn

if __name__ == "__main__":
    port = int(os.environ.get("PORT") or os.environ.get("APP_PORT") or 8080)
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=port,
        log_level=(os.environ.get("LOG_LEVEL") or "INFO").lower(),
        proxy_headers=True,               # 信任 Railway 传入的 X-Forwarded-*
        forwarded_allow_ips="*",
        ws="auto",                        # WebSocket 透传后端（自动选 websockets 实现；uvicorn 0.58 起 websockets 已弃用）
        root_path=os.environ.get("ROOT_PATH", ""),
        timeout_keep_alive=30,
        backlog=2048,
        # 不暴露 uvicorn 版本号（EXPOSE_SERVER_HEADER=true 可恢复）
        server_header=os.environ.get("EXPOSE_SERVER_HEADER", "false").lower() == "true",
    )
