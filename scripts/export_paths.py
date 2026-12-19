"""图片归档与离线查看器共用的本地路径约束。"""
from pathlib import Path
import re
import stat
import sys

IMAGE_PATH = re.compile(r"images/[0-9]{4,}_[a-f0-9]{12}\.(jpg|png|gif|webp)")


def resource_file(name: str) -> Path:
    """定位随程序分发的网页模板（源码运行或 PyInstaller 打包后均可）。"""
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        for candidate in (base / "scripts", base / "_internal" / "scripts", base):
            path = candidate / name
            if path.is_file():
                return path
    return Path(__file__).resolve().parent / name


def safe_path(root: Path, source: Path) -> bool:
    """逐级拒绝链接、Windows 联接点、上级目录和备用数据流，再检查实际位置。"""
    try:
        current = root
        for part in source.relative_to(root).parts:
            if part == ".." or part.endswith((" ", ".")) or ":" in part:
                return False
            current /= part
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return False
        return source.resolve(strict=True).is_relative_to(root.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return False
