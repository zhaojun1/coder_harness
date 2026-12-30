"""沙箱镜像须声明常用开发工具链；删包后这里会失败。"""

from pathlib import Path

_DOCKERFILE = Path(__file__).resolve().parents[3] / "deploy" / "Dockerfile.sandbox"


def test_sandbox_image_declares_dev_toolchain():
    text = _DOCKERFILE.read_text(encoding="utf-8")
    required = (
        "build-essential",
        "cmake",
        "ninja-build",
        "python3-pip",
        "python3-venv",
        "python3-dev",
        "nodejs",
        "npm",
        "jq",
        "unzip",
        "zip",
        "pkg-config",
    )
    missing = [pkg for pkg in required if pkg not in text]
    assert not missing, f"沙箱镜像缺少工具链包：{missing}"
