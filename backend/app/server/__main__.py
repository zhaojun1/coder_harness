"""一条命令起服务：`python -m app.server`。

配置来源：内置默认 < `WCA_CONFIG` 指定的 config.toml < `WCA_*` 环境变量 < 命令行。
"""

from __future__ import annotations

import json

import uvicorn

from app.config import load_config, redacted_dict
from app.observability.logging import get_logger, log
from app.server.app import create_app


def main() -> None:
    config = load_config()
    app = create_app(config)
    # 生效配置打一份，密钥字段已脱敏（08-config-deploy.md 第 1 节）
    log(
        get_logger("server"),
        "生效配置：" + json.dumps(redacted_dict(config), ensure_ascii=False),
    )
    uvicorn.run(app, host=config.server.host, port=config.server.port)


if __name__ == "__main__":
    main()
