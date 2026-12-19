"""v5.1 独立 Windows 桌面客户端（Tkinter）。

启动::

    python scripts/desktop_app.py [--root 资料库根目录] [--library 库ID] [--config desktop.json]
    python scripts/desktop_app.py --ui-scale 1.25   # 模拟 125% 缩放（验收用）

设计要点：
* 管理写操作全部经 :mod:`archive_ops` 的 :class:`TaskQueue` 在后台线程执行，
  主线程只做界面与轮询，长任务不冻结窗口；同库单写。
* 阅读器复用现有 :mod:`archive_reader` 的只读 HTTP 服务（进程内 daemon 线程），
  打开固定网页与按消息定位（``?focus=...``）。
* AI 面板扩展：若存在 ``scripts/desktop_ai_panel.py``，本程序在「AI 转写与分析」
  页调用 ``desktop_ai_panel.build(parent_frame, app)``。``app`` 暴露：
  ``tk``、``ops_root``、``current_library``、``current_library_dir``、``queue``、
  ``submit_task(title, argv, on_done=None, kind="write")``、
  ``run_async(title, func, on_done=None)``（回调在 UI 线程执行）、
  ``show_message(text, kind="info")``、``refresh_active_library()``。
  模块不存在时显示占位与基础 AI 状态探测，不影响归档、阅读、搜索。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import archive_ops as ops  # noqa: E402
import archive_reader  # noqa: E402
import archive_schema as schema  # noqa: E402
import check_env  # noqa: E402

try:  # 允许在无 tkinter 的环境导入本模块做纯函数测试
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
    TK_AVAILABLE = True
except Exception:  # pragma: no cover - 无显示/无 tk 环境
    tk = None
    filedialog = messagebox = simpledialog = ttk = None
    TK_AVAILABLE = False

APP_NAME = "微信聊天导出工具"
APP_TITLE = f"{APP_NAME} · 本地资料库 v5.1"
APP_VERSION = check_env.VERSION

# 配色：深绿侧栏 + 暖白内容区
BG = "#F3F6F4"
CARD = "#FFFFFF"
SIDEBAR_BG = "#14352A"
SIDEBAR_HOVER = "#1D4A3A"
SIDEBAR_ACTIVE = "#256B52"
SIDEBAR_TEXT = "#D6E6DF"
SIDEBAR_MUTED = "#8FB3A4"
TEXT = "#1C2A24"
MUTED = "#64746D"
BORDER = "#DCE5E0"
ACCENT = "#0B8F5A"
ACCENT_HOVER = "#097A4C"
ACCENT_SOFT = "#E4F4EC"
WARN = "#B45309"
WARN_SOFT = "#FFF6E5"
ERROR = "#B42318"
ERROR_SOFT = "#FDECEA"
OK = "#0B7A4B"

FONT_FAMILY = "Microsoft YaHei UI"


def _font(size: int = 10, weight: str = "normal"):
    return (FONT_FAMILY, size, weight)


PAGE_META = {
    "home": ("首页", "资料库概览与自检"),
    "import": ("导入", "选择输入 → 预览差异 → 确认写入"),
    "chats": ("会话", "固定网页、重建、导出与统计"),
    "search": ("搜索", "跨会话搜索并定位到原消息"),
    "media": ("媒体", "媒体列表、缺失说明与补录"),
    "taxonomy": ("分类标签", "给会话设置分类与标签"),
    "checkup": ("体检修复", "只读体检与安全修复"),
    "backup": ("备份恢复", "独立备份与恢复到新目录"),
    "ai": ("AI 转写与分析", "本地转写与内容分析（可选）"),
    "settings": ("设置与帮助", "根目录、诊断报告、帮助与隐私"),
}

NAV_ITEMS = [
    ("home", "⌂", "首页"),
    ("import", "⇩", "导入"),
    ("chats", "☰", "会话"),
    ("search", "⌕", "搜索"),
    ("media", "▶", "媒体"),
    ("taxonomy", "◆", "分类标签"),
    ("checkup", "✚", "体检修复"),
    ("backup", "▣", "备份恢复"),
    ("ai", "✦", "AI 转写与分析"),
    ("settings", "⚙", "设置与帮助"),
]

PRIVACY_NOTICE = (
    "资料库、图片、媒体、网页、搜索索引、恢复点与备份均为本地明文；目录权限不等于加密。"
    "只处理本人或获授权的记录；建议使用 BitLocker、EFS 或加密容器保护磁盘。"
    "本程序不读取微信进程、密钥或受保护数据库，也不会上传任何内容。"
)

SUPPORTED_INPUTS = (
    "本工具导出的「聊天记录.json」或包含它的导出目录（同目录有「验证报告.json」时会校验摘要）；"
    "可附带 images/ 图片与 media[] 媒体清单（语音、视频、文件）。"
    "没有清单的旧 JSON 仍可导入，但不保证找回缺失原件；不读取真实微信数据库。"
)

HELP_TEXT = """【第一次使用】
1. 在「首页」新建资料库（或打开已有资料库目录）。
2. 到「导入」选择导出的 聊天记录.json 或导出目录，先点「预览差异」，确认新增/重复/冲突、媒体缺失与预计空间，再点「确认导入」。
3. 导入完成后可在「会话」打开固定网页阅读，在「搜索」跨会话搜索并定位原消息。
4. 媒体缺失时，在「媒体」页选择含 media[] 与媒体文件的补录目录，只补媒体、不新增消息、不改会话名。
5. 在「备份恢复」生成独立备份；需要时恢复到新目录（不会覆盖原库）。

【支持格式】
- 聊天记录.json：本工具导出格式，含 metadata 与 messages；可选 images/ 与 media[]。
- 验证报告.json：同目录存在时校验 JSON 摘要；摘要不符会拒绝导入。
- 图片：JPEG / PNG / GIF / WEBP（images/0001_<sha12>.<ext>）。
- 媒体：语音（wav/mp3/ogg/amr 等）、视频、文件附件；只按清单中的受控相对路径读取。

【隐私与明文提示】
""" + PRIVACY_NOTICE + """

【本版边界】
- 桌面端聚焦离线导入、阅读、搜索、媒体、分类标签、体检修复、备份恢复；绑定微信实时更新（bind/update）仍走命令行。
- 不内置加密；备份、恢复点、网页、索引与导出目录同样含明文。
- 搜索索引是可重建派生缓存，不进入备份；恢复后首次搜索会自动重建。
- 媒体播放副本（如 AMR 转 WAV）需要本机 FFmpeg；缺失不影响原件归档。
"""


def enable_high_dpi() -> str:
    """在创建 Tk 之前声明高 DPI 感知（Windows）。返回实际调用结果。"""
    if sys.platform != "win32":
        return "non-windows"
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return "shcore:1"
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
            return "user32"
        except Exception:
            return "unavailable"


def default_config_path() -> Path:
    override = os.environ.get("WECHAT_EXPORT_DESKTOP_CONFIG")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "wechat-chat-export" / "desktop.json"


def load_config(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(path, data: dict) -> None:
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def onboarding_state(root) -> dict:
    """空库/首次使用引导所需的纯数据（无 Tk 依赖，可单独测试）。"""
    root_path = Path(root).expanduser()
    libraries = ops.discover_libraries(root_path)
    return {
        "root": str(root_path),
        "root_exists": root_path.is_dir(),
        "has_library": bool(libraries),
        "library_count": len(libraries),
        "libraries": [
            {"library_id": item.get("library_id", ""), "alias": item.get("alias", ""),
             "chat_count": item.get("chat_count", 0), "message_count": item.get("message_count", 0),
             "library_dir": item.get("library_dir", "")}
            for item in libraries
        ],
        "steps": [
            "新建资料库（或打开已有资料库目录）",
            "选择聊天记录 JSON 或导出目录，预览差异与空间后确认导入",
            "在会话中打开固定网页，在搜索中定位原消息",
            "按需补录媒体、分类标签、体检修复与备份恢复",
        ],
        "supported": SUPPORTED_INPUTS,
        "privacy": PRIVACY_NOTICE,
    }


def help_text() -> str:
    return HELP_TEXT


def _fmt_bytes(value) -> str:
    try:
        number = float(value or 0)
    except (TypeError, ValueError):
        number = 0.0
    if number < 1024:
        return f"{int(number)} B"
    units = ["KB", "MB", "GB", "TB"]
    index = -1
    while number >= 1024 and index < len(units) - 1:
        number /= 1024
        index += 1
    return f"{number:.1f} {units[index]}"


def _short_time(value: str) -> str:
    text = str(value or "")
    if not text:
        return "—"
    return text.replace("T", " ").replace("+08:00", "")[:19]


def _tax_name(value):
    """分类值可能是名称字符串或 {id,name} 字典，统一成名称。"""
    if isinstance(value, dict):
        return value.get("name") or None
    return value or None


def _tax_names(value) -> list[str]:
    """标签值可能是名称列表或 [{id,name}]，统一成名称列表。"""
    names: list[str] = []
    for item in value or []:
        if isinstance(item, dict):
            name = item.get("name")
        else:
            name = item
        if name:
            names.append(str(name))
    return names


def _normalize_chat(chat: dict) -> dict:
    item = dict(chat)
    item["category"] = _tax_name(item.get("category"))
    item["tags"] = _tax_names(item.get("tags"))
    return item


# ---------------------------------------------------------------------------
# 只读阅读器（进程内 daemon 线程，复用 archive_reader）
# ---------------------------------------------------------------------------

class ReaderService:
    """管理本机只读阅读器：优先复用已有实例，否则进程内启动 daemon 线程。"""

    def __init__(self, *, open_browser: bool = True):
        self.open_browser = bool(open_browser)
        self._servers: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.last_url = ""

    def ensure_started(self, lib_dir, library_id: str = "") -> dict:
        lib_path = Path(lib_dir).resolve()
        key = str(lib_path)
        with self._lock:
            current = self._servers.get(key)
            if current and current["thread"].is_alive():
                return {"url": current["url"], "port": current["port"],
                        "token": current["token"], "reused": True}
            existing = archive_reader._existing_server(lib_path)
            if existing:
                return {"url": existing.get("url", ""), "port": existing.get("port", 0),
                        "token": existing.get("token", ""), "reused": True}
            server = archive_reader.create_server(lib_path, port=0)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                                      name="archive-reader", daemon=True)
            thread.start()
            state = {"pid": os.getpid(), "port": server.server_address[1], "token": server.token,
                     "url": server.url, "started_at": schema.now_iso(),
                     "library_id": library_id}
            try:
                archive_reader._state_path(lib_path).write_text(
                    json.dumps(state, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
            self._servers[key] = {"server": server, "thread": thread, **state}
            return {"url": server.url, "port": state["port"], "token": server.token, "reused": False}

    def chat_url(self, lib_dir, chat_key: str, focus: str | None = None) -> str:
        info = self.ensure_started(lib_dir)
        params = {"token": info["token"], "reader": "1"}
        if focus:
            params["focus"] = str(focus)
        return (f"http://127.0.0.1:{info['port']}/chat/"
                f"{urllib.parse.quote(str(chat_key), safe='')}/?{urllib.parse.urlencode(params)}")

    def page_url(self, lib_dir, path: str = "/") -> str:
        info = self.ensure_started(lib_dir)
        return f"http://127.0.0.1:{info['port']}{path}?token={urllib.parse.quote(info['token'], safe='')}"

    def open_chat(self, lib_dir, chat_key: str, focus: str | None = None) -> str:
        url = self.chat_url(lib_dir, chat_key, focus)
        self.last_url = url
        if self.open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return url

    def open_page(self, lib_dir, path: str = "/") -> str:
        url = self.page_url(lib_dir, path)
        self.last_url = url
        if self.open_browser:
            try:
                webbrowser.open(url)
            except Exception:
                pass
        return url

    def stop_all(self) -> None:
        with self._lock:
            for lib_dir, item in list(self._servers.items()):
                try:
                    item["server"].shutdown()
                    item["server"].server_close()
                    item["thread"].join(timeout=2.0)
                except Exception:
                    pass
                try:
                    archive_reader._remove_state(Path(lib_dir), item["token"])
                except Exception:
                    pass
            self._servers.clear()


# ---------------------------------------------------------------------------
# 通用控件辅助
# ---------------------------------------------------------------------------

def _label(parent, text: str = "", *, size: int = 10, bold: bool = False, fg: str = TEXT,
           bg: str = BG, anchor: str = "w", justify: str = "left", wrap: int = 0, **kwargs):
    return tk.Label(parent, text=text, font=_font(size, "bold" if bold else "normal"),
                    fg=fg, bg=bg, anchor=anchor, justify=justify, wraplength=wrap, **kwargs)


def _card(parent, *, bg: str = CARD, **kwargs):
    return tk.Frame(parent, bg=bg, highlightbackground=BORDER, highlightthickness=1, bd=0, **kwargs)


def _set_text(widget, text: str) -> None:
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", text)
    widget.configure(state="disabled")


class ScrollableFrame(tk.Frame):
    """带垂直滚动条的容器；内容放在 ``.inner``。"""

    def __init__(self, parent, *, bg: str = BG):
        super().__init__(parent, bg=bg)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.vbar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.vbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.vbar.grid(row=0, column=1, sticky="ns")
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._window = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_inner)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Enter>", self._bind_wheel)
        self.canvas.bind("<Leave>", self._unbind_wheel)

    def _on_inner(self, _event=None):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, event):
        self.canvas.itemconfigure(self._window, width=event.width)

    def _bind_wheel(self, _event=None):
        self.canvas.bind_all("<MouseWheel>", self._on_wheel)

    def _unbind_wheel(self, _event=None):
        try:
            self.canvas.unbind_all("<MouseWheel>")
        except Exception:
            pass

    def _on_wheel(self, event):
        try:
            if self.canvas.winfo_exists():
                self.canvas.yview_scroll(int(-event.delta / 120), "units")
        except Exception:
            pass


class BasePage(ttk.Frame):
    def __init__(self, parent, app):
        super().__init__(parent, style="TFrame")
        self.app = app

    def on_show(self):
        pass

    def on_library_changed(self):
        pass

    def on_data_changed(self):
        pass


# ---------------------------------------------------------------------------
# 首页：空库引导 + 概览/自检
# ---------------------------------------------------------------------------

class HomePage(BasePage):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.scroll = ScrollableFrame(self)
        self.scroll.grid(row=0, column=0, sticky="nsew")
        self.body = self.scroll.inner
        self.body.grid_columnconfigure(0, weight=1)
        self._stat_labels: dict[str, tuple] = {}
        self._build_onboarding()
        self._build_dashboard()
        self.onboarding_frame.grid_remove()
        self.dashboard_frame.grid_remove()
        self._check_text = "尚未体检"

    # -- 空库引导 -----------------------------------------------------------
    def _build_onboarding(self):
        frame = tk.Frame(self.body, bg=BG)
        frame.grid(row=0, column=0, sticky="ew", padx=26, pady=(22, 26))
        frame.grid_columnconfigure(0, weight=1)
        self.onboarding_frame = frame

        _label(frame, "把聊天记录，留在自己的电脑里", size=24, bold=True).grid(row=0, column=0, sticky="w")
        _label(frame, "本地资料库 · 离线阅读 · 跨会话搜索 · 媒体归档 · 备份恢复",
               size=11, fg=MUTED).grid(row=1, column=0, sticky="w", pady=(6, 18))

        steps = tk.Frame(frame, bg=BG)
        steps.grid(row=2, column=0, sticky="ew")
        for index in range(3):
            steps.grid_columnconfigure(index, weight=1, uniform="step")
        step_data = [
            ("01", "新建资料库", "资料库保存在本机目录，可随时备份或整体移动。"),
            ("02", "导入聊天记录", "选 JSON 或导出目录，先预览差异、媒体与空间，再确认写入。"),
            ("03", "阅读 · 搜索 · 备份", "打开固定网页、定位原消息，按需补录媒体并生成独立备份。"),
        ]
        for index, (number, title, desc) in enumerate(step_data):
            card = _card(steps)
            card.grid(row=0, column=index, sticky="nsew", padx=(0 if index == 0 else 8, 0))
            _label(card, number, size=11, bold=True, fg=ACCENT, bg=CARD).pack(anchor="w", padx=16, pady=(14, 2))
            _label(card, title, size=12, bold=True, bg=CARD).pack(anchor="w", padx=16)
            _label(card, desc, size=9, fg=MUTED, bg=CARD, wrap=260, justify="left").pack(
                anchor="w", padx=16, pady=(4, 14))

        actions = tk.Frame(frame, bg=BG)
        actions.grid(row=3, column=0, sticky="w", pady=(16, 14))
        ttk.Button(actions, text="新建资料库", style="Accent.TButton",
                   command=self.app.prompt_create_library).pack(side="left")
        ttk.Button(actions, text="打开已有资料库目录…", style="Secondary.TButton",
                   command=self.app.prompt_open_library_dir).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="生成合成演示数据…", style="Secondary.TButton",
                   command=self.app.prompt_create_demo).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="查看帮助与隐私说明", style="Secondary.TButton",
                   command=lambda: self.app.show_page("settings")).pack(side="left", padx=(8, 0))

        supported = _card(frame)
        supported.grid(row=4, column=0, sticky="ew", pady=(0, 10))
        _label(supported, "支持什么输入", size=11, bold=True, bg=CARD).pack(anchor="w", padx=16, pady=(12, 2))
        _label(supported, SUPPORTED_INPUTS, size=9, fg=MUTED, bg=CARD, wrap=900,
               justify="left").pack(anchor="w", padx=16, pady=(0, 12))

        privacy = _card(frame, bg=WARN_SOFT)
        privacy.configure(highlightbackground="#F0D9B5")
        privacy.grid(row=5, column=0, sticky="ew")
        _label(privacy, "隐私与明文提示", size=11, bold=True, fg=WARN, bg=WARN_SOFT).pack(
            anchor="w", padx=16, pady=(12, 2))
        _label(privacy, PRIVACY_NOTICE, size=9, fg="#7A4A0E", bg=WARN_SOFT, wrap=900,
               justify="left").pack(anchor="w", padx=16, pady=(0, 12))

    # -- 概览 ---------------------------------------------------------------
    def _build_dashboard(self):
        frame = tk.Frame(self.body, bg=BG)
        frame.grid(row=0, column=0, sticky="ew", padx=26, pady=(20, 26))
        frame.grid_columnconfigure(0, weight=1)
        self.dashboard_frame = frame

        self.dash_title = _label(frame, "资料库概览", size=16, bold=True)
        self.dash_title.grid(row=0, column=0, sticky="w")
        self.dash_sub = _label(frame, "", size=9, fg=MUTED)
        self.dash_sub.grid(row=1, column=0, sticky="w", pady=(2, 12))

        cards = tk.Frame(frame, bg=BG)
        cards.grid(row=2, column=0, sticky="ew")
        for index in range(3):
            cards.grid_columnconfigure(index, weight=1, uniform="stat")
        specs = [
            ("chats", "会话", "群聊 / 私聊"),
            ("messages", "消息", "含转发展开前"),
            ("images", "图片", "可用 / 总数"),
            ("media", "媒体", "已存 / 总数"),
            ("pending", "待核对", "冲突与未决引用"),
            ("storage", "占用空间", "资料库目录"),
        ]
        for index, (key, title, sub) in enumerate(specs):
            card = _card(cards)
            card.grid(row=index // 3, column=index % 3, sticky="nsew",
                      padx=(0 if index % 3 == 0 else 8, 0), pady=(0, 8))
            _label(card, title, size=9, fg=MUTED, bg=CARD).pack(anchor="w", padx=16, pady=(12, 0))
            value = _label(card, "—", size=20, bold=True, bg=CARD)
            value.pack(anchor="w", padx=16)
            sub_label = _label(card, sub, size=9, fg=MUTED, bg=CARD)
            sub_label.pack(anchor="w", padx=16, pady=(0, 12))
            self._stat_labels[key] = (value, sub_label)

        actions = tk.Frame(frame, bg=BG)
        actions.grid(row=3, column=0, sticky="w", pady=(6, 12))
        ttk.Button(actions, text="导入聊天记录", style="Accent.TButton",
                   command=lambda: self.app.show_page("import")).pack(side="left")
        ttk.Button(actions, text="搜索消息", style="Secondary.TButton",
                   command=lambda: self.app.show_page("search")).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="媒体与补录", style="Secondary.TButton",
                   command=lambda: self.app.show_page("media")).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="体检修复", style="Secondary.TButton",
                   command=lambda: self.app.show_page("checkup")).pack(side="left", padx=(8, 0))
        ttk.Button(actions, text="备份", style="Secondary.TButton",
                   command=lambda: self.app.show_page("backup")).pack(side="left", padx=(8, 0))

        check = _card(frame)
        check.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        check.grid_columnconfigure(0, weight=1)
        _label(check, "自检与体检", size=11, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        self.check_label = _label(check, "尚未体检。可运行只读体检，检查完整性、网页、索引、孤立文件与空间。",
                                  size=9, fg=MUTED, bg=CARD, wrap=760, justify="left")
        self.check_label.grid(row=1, column=0, sticky="w", padx=16, pady=(0, 10))
        check_buttons = tk.Frame(check, bg=CARD)
        check_buttons.grid(row=0, column=1, rowspan=2, sticky="e", padx=16)
        self.check_btn = ttk.Button(check_buttons, text="运行体检", style="Secondary.TButton",
                                    command=self.run_checkup)
        self.check_btn.pack(side="left")
        ttk.Button(check_buttons, text="查看详情", style="Secondary.TButton",
                   command=lambda: self.app.show_page("checkup")).pack(side="left", padx=(8, 0))

        runs = _card(frame)
        runs.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        _label(runs, "最近任务", size=11, bold=True, bg=CARD).pack(anchor="w", padx=16, pady=(12, 4))
        columns = ("time", "operation", "status", "error")
        self.recent_tree = ttk.Treeview(runs, columns=columns, show="headings", height=5)
        for key, title, width in (("time", "时间", 160), ("operation", "操作", 120),
                                  ("status", "状态", 110), ("error", "错误码", 180)):
            self.recent_tree.heading(key, text=title)
            self.recent_tree.column(key, width=int(width * self.app.ui_scale), anchor="w",
                                    stretch=(key == "error"))
        self.recent_tree.pack(fill="x", padx=16, pady=(0, 12))

        _label(frame, "提示：搜索索引是可重建的派生缓存，不进入备份；恢复后首次搜索会自动重建。",
               size=9, fg=MUTED).grid(row=6, column=0, sticky="w", pady=(4, 0))

    # -- 行为 ---------------------------------------------------------------
    def on_show(self):
        if not self.app.current_library:
            self.dashboard_frame.grid_remove()
            self.onboarding_frame.grid(row=0, column=0, sticky="ew")
            self.scroll.canvas.yview_moveto(0)
            return
        self.onboarding_frame.grid_remove()
        self.dashboard_frame.grid(row=0, column=0, sticky="ew")
        self.dash_title.configure(text="资料库概览")
        alias = (self.app.library_info or {}).get("alias") or "未命名资料库"
        subtitle = f"{alias} · {self.app.current_library} · {self.app.current_library_dir}"
        if len(subtitle) > 76:
            subtitle = subtitle[:75] + "…"
        self.dash_sub.configure(text=subtitle)
        checkup_page = self.app.pages.get("checkup")
        if checkup_page is not None and getattr(checkup_page, "last_summary", None):
            self.apply_checkup_summary(checkup_page.last_summary)
        self.load_overview()

    def on_library_changed(self):
        for value, sub in self._stat_labels.values():
            value.configure(text="—")
        self.recent_tree.delete(*self.recent_tree.get_children())
        self._check_text = "尚未体检"
        self.check_label.configure(text="尚未体检。可运行只读体检，检查完整性、网页、索引、孤立文件与空间。",
                                   fg=MUTED)

    def load_overview(self):
        root, lib = str(self.app.current_root), self.app.current_library
        if not lib:
            return
        self.app.submit_task("读取概览", ["stats", "--root", root, "--library", lib], kind="read",
                             on_done=lambda task, _lib=lib: self._on_stats(task, _lib))
        self.app.submit_task("读取状态", ["status", "--root", root, "--library", lib], kind="read",
                             on_done=lambda task, _lib=lib: self._on_status(task, _lib))

    def _on_stats(self, task, lib):
        if lib != self.app.current_library:
            return
        env = task.get("result") or {}
        if not env.get("ok"):
            self.app.set_status("读取概览失败：" + str(env.get("message") or ""))
            return
        overview = (env.get("result") or {}).get("overview") or {}
        self._stat_labels["chats"][0].configure(text=str(overview.get("chat_count", 0)))
        self._stat_labels["chats"][1].configure(
            text=f"群聊 {overview.get('group_count', 0)} · 私聊 {overview.get('private_count', 0)}")
        self._stat_labels["messages"][0].configure(text=str(overview.get("message_count", 0)))
        self._stat_labels["messages"][1].configure(
            text=f"{_short_time(overview.get('earliest_message_at'))} 起" if overview.get("earliest_message_at")
            else "尚无消息")
        self._stat_labels["images"][0].configure(
            text=f"{overview.get('image_available', 0)} / {overview.get('image_total', 0)}")
        self._stat_labels["images"][1].configure(
            text=f"缺失 {overview.get('image_missing', 0)} · 失败 {overview.get('image_failed', 0)}")
        self._stat_labels["media"][0].configure(
            text=f"{overview.get('media_saved', 0)} / {overview.get('media_total', 0)}")
        self._stat_labels["media"][1].configure(
            text=f"缺失 {overview.get('media_missing', 0)} · 失败 {overview.get('media_failed', 0)} · "
                 f"待核对 {overview.get('media_review', 0)}")
        self._stat_labels["pending"][0].configure(text=str(overview.get("pending_conflicts", 0)))
        self._stat_labels["pending"][1].configure(
            text=f"未决引用 {overview.get('unresolved_reference_count', 0)} · "
                 f"缺口 {overview.get('known_gap_count', 0)}")
        storage = overview.get("storage") or {}
        total = storage.get("total_bytes", storage.get("library_bytes", 0))
        self._stat_labels["storage"][0].configure(text=_fmt_bytes(total))
        self._stat_labels["storage"][1].configure(text="资料库目录（含网页与恢复点）")

    def _on_status(self, task, lib):
        if lib != self.app.current_library:
            return
        env = task.get("result") or {}
        if not env.get("ok"):
            return
        result = env.get("result") or {}
        self.recent_tree.delete(*self.recent_tree.get_children())
        for run in (result.get("recent_runs") or [])[:8]:
            self.recent_tree.insert("", "end", values=(
                _short_time(run.get("finished_at") or run.get("started_at")),
                run.get("operation", ""), run.get("status", ""), run.get("error_code", "") or "—"))

    def run_checkup(self):
        if not self.app.current_library:
            return
        self.check_btn.state(["disabled"])
        self.check_label.configure(text="正在体检…", fg=MUTED)
        argv = ["checkup", "--root", str(self.app.current_root), "--library", self.app.current_library]
        self.app.submit_task("资料库体检", argv, kind="read",
                             on_done=self._on_checkup)

    def _on_checkup(self, task):
        self.check_btn.state(["!disabled"])
        env = task.get("result") or {}
        result = env.get("result") or {}
        summary = result.get("summary") or {}
        errors, warnings, infos = summary.get("errors", 0), summary.get("warnings", 0), summary.get("infos", 0)
        if env.get("ok") or summary:
            text = f"体检完成：错误 {errors} · 警告 {warnings} · 提示 {infos}（检查项 {summary.get('checks', 0)}）"
            if errors:
                text += "。建议前往「体检修复」查看并处理。"
                self.check_label.configure(text=text, fg=ERROR)
            elif warnings:
                text += "。可在「体检修复」中按需处理。"
                self.check_label.configure(text=text, fg=WARN)
            else:
                text += "。未发现需要处理的问题。"
                self.check_label.configure(text=text, fg=OK)
            self._check_text = text
        else:
            self.check_label.configure(text="体检失败：" + str(env.get("message") or ""), fg=ERROR)

    def apply_checkup_summary(self, summary: dict):
        """由体检页同步最近一次体检结果到首页自检卡片。"""
        errors = int(summary.get("errors") or 0)
        warnings = int(summary.get("warnings") or 0)
        infos = int(summary.get("infos") or 0)
        text = f"最近体检：错误 {errors} · 警告 {warnings} · 提示 {infos}（检查项 {summary.get('checks', 0)}）"
        if errors:
            text += "。建议前往「体检修复」查看并处理。"
            self.check_label.configure(text=text, fg=ERROR)
        elif warnings:
            text += "。可在「体检修复」中按需处理。"
            self.check_label.configure(text=text, fg=WARN)
        else:
            text += "。未发现需要处理的问题。"
            self.check_label.configure(text=text, fg=OK)


# ---------------------------------------------------------------------------
# 导入页：预览差异 / 媒体 / 空间 → 确认应用 → 重新预览
# ---------------------------------------------------------------------------

class ImportPage(BasePage):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.scroll = ScrollableFrame(self)
        self.scroll.grid(row=0, column=0, sticky="nsew")
        self.body = self.scroll.inner
        self.body.grid_columnconfigure(0, weight=1)
        self.input_var = tk.StringVar()
        self.kind_vars = {key: tk.BooleanVar(value=True) for key in ("voice", "video", "file")}
        self.no_media_var = tk.BooleanVar(value=False)
        self.preview = None
        self.preview_id = ""
        self.preview_input = ""
        self.preview_media_key = ""
        self.busy = False
        self._build()
        self.input_var.trace_add("write", self._on_input_changed)

    def _build(self):
        body = self.body
        # 第 1 步
        step1 = _card(body)
        step1.grid(row=0, column=0, sticky="ew", padx=26, pady=(20, 10))
        step1.grid_columnconfigure(0, weight=1)
        _label(step1, "第 1 步 · 选择输入", size=12, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        _label(step1, "选择 聊天记录.json 或导出目录；先预览，确认差异、媒体缺失与预计空间后再写入。",
               size=9, fg=MUTED, bg=CARD).grid(row=1, column=0, sticky="w", padx=16)
        row = tk.Frame(step1, bg=CARD)
        row.grid(row=2, column=0, sticky="ew", padx=16, pady=(10, 4))
        row.grid_columnconfigure(0, weight=1)
        self.input_entry = ttk.Entry(row, textvariable=self.input_var, font=_font(10))
        self.input_entry.grid(row=0, column=0, sticky="ew")
        ttk.Button(row, text="选 JSON 文件…", style="Secondary.TButton",
                   command=self.pick_json).grid(row=0, column=1, padx=(8, 0))
        ttk.Button(row, text="选目录…", style="Secondary.TButton",
                   command=self.pick_dir).grid(row=0, column=2, padx=(8, 0))

        media_row = tk.Frame(step1, bg=CARD)
        media_row.grid(row=3, column=0, sticky="w", padx=16, pady=(6, 2))
        _label(media_row, "本轮归档媒体：", size=9, fg=MUTED, bg=CARD).pack(side="left")
        for key, text in (("voice", "语音"), ("video", "视频"), ("file", "文件")):
            ttk.Checkbutton(media_row, text=text, variable=self.kind_vars[key],
                            style="Card.TCheckbutton").pack(side="left", padx=(6, 0))
        ttk.Checkbutton(media_row, text="本轮不归档媒体（保留已有媒体）", variable=self.no_media_var,
                        style="Card.TCheckbutton", command=self._toggle_media).pack(side="left", padx=(18, 0))

        buttons = tk.Frame(step1, bg=CARD)
        buttons.grid(row=4, column=0, sticky="w", padx=16, pady=(8, 14))
        self.preview_btn = ttk.Button(buttons, text="预览差异", style="Accent.TButton",
                                      command=self.start_preview)
        self.preview_btn.pack(side="left")
        self.repreview_btn = ttk.Button(buttons, text="重新预览", style="Secondary.TButton",
                                        command=self.start_preview)
        self.repreview_btn.pack(side="left", padx=(8, 0))
        ttk.Button(buttons, text="清空", style="Secondary.TButton", command=self.clear).pack(
            side="left", padx=(8, 0))
        self.input_hint = _label(step1, "", size=9, fg=WARN, bg=CARD, wrap=900)
        self.input_hint.grid(row=5, column=0, sticky="w", padx=16, pady=(0, 10))

        # 第 2 步
        step2 = _card(body)
        step2.grid(row=1, column=0, sticky="ew", padx=26, pady=(0, 10))
        step2.grid_columnconfigure(0, weight=1)
        _label(step2, "第 2 步 · 预览差异", size=12, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        self.preview_summary = _label(step2, "尚未预览。", size=10, fg=MUTED, bg=CARD, wrap=900)
        self.preview_summary.grid(row=1, column=0, sticky="w", padx=16, pady=(0, 6))
        columns = ("chat", "new", "dup", "enrich", "conflict", "images", "media", "bytes", "page")
        self.preview_tree = ttk.Treeview(step2, columns=columns, show="headings", height=4)
        for key, title, width, anchor in (
                ("chat", "会话", 220, "w"), ("new", "新增", 60, "center"), ("dup", "重复", 60, "center"),
                ("enrich", "补充", 60, "center"), ("conflict", "冲突", 60, "center"),
                ("images", "图片", 70, "center"), ("media", "媒体", 110, "center"),
                ("bytes", "预计新增", 100, "e"), ("page", "网页", 80, "center")):
            self.preview_tree.heading(key, text=title)
            self.preview_tree.column(key, width=int(width * self.app.ui_scale), anchor=anchor,
                                     stretch=(key == "chat"))
        self.preview_tree.grid(row=2, column=0, sticky="ew", padx=16)
        self.preview_detail = tk.Text(step2, height=9, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                      relief="flat", wrap="word", padx=10, pady=8,
                                      highlightbackground=BORDER, highlightthickness=1)
        self.preview_detail.grid(row=3, column=0, sticky="ew", padx=16, pady=(8, 14))
        _set_text(self.preview_detail, "预览结果会显示在这里：每个会话的新增/重复/补充/冲突、图片与媒体、"
                                      "预计新增空间、缺失媒体说明与警告。")

        # 第 3 步
        step3 = _card(body)
        step3.grid(row=2, column=0, sticky="ew", padx=26, pady=(0, 24))
        step3.grid_columnconfigure(0, weight=1)
        _label(step3, "第 3 步 · 确认应用", size=12, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        self.apply_hint = _label(step3, "请先预览；确认无误后再写入资料库。", size=9, fg=MUTED,
                                 bg=CARD, wrap=900)
        self.apply_hint.grid(row=1, column=0, sticky="w", padx=16, pady=(0, 8))
        apply_row = tk.Frame(step3, bg=CARD)
        apply_row.grid(row=2, column=0, sticky="w", padx=16, pady=(0, 8))
        self.apply_btn = ttk.Button(apply_row, text="确认导入", style="Accent.TButton",
                                    command=self.apply_preview, state="disabled")
        self.apply_btn.pack(side="left")
        ttk.Button(apply_row, text="重新预览", style="Secondary.TButton",
                   command=self.start_preview).pack(side="left", padx=(8, 0))
        self.result_label = _label(step3, "", size=10, fg=TEXT, bg=CARD, wrap=900, justify="left")
        self.result_label.grid(row=3, column=0, sticky="w", padx=16, pady=(0, 14))

    # -- 输入 ---------------------------------------------------------------
    def _toggle_media(self):
        state = "disabled" if self.no_media_var.get() else "normal"
        for key in self.kind_vars:
            pass
        self._invalidate("媒体选项已变化，请重新预览。")

    def _on_input_changed(self, *_args):
        if self.preview_id and self.input_var.get().strip() != self.preview_input:
            self._invalidate("输入路径已变化，请重新预览。")

    def _invalidate(self, message: str = ""):
        self.preview_id = ""
        self.preview = None
        self.apply_btn.state(["disabled"])
        if message:
            self.input_hint.configure(text=message)
            self.apply_hint.configure(text=message)

    def set_input(self, path) -> None:
        self.input_var.set(str(path))
        self._invalidate("")

    def pick_json(self):
        path = filedialog.askopenfilename(title="选择聊天记录 JSON",
                                          filetypes=[("聊天记录 JSON", "*.json"), ("所有文件", "*.*")])
        if path:
            self.set_input(path)

    def pick_dir(self):
        path = filedialog.askdirectory(title="选择导出目录（包含 聊天记录.json）")
        if path:
            self.set_input(path)

    def clear(self):
        self.input_var.set("")
        self.preview = None
        self.preview_id = ""
        self.preview_input = ""
        self.preview_tree.delete(*self.preview_tree.get_children())
        _set_text(self.preview_detail, "预览结果会显示在这里。")
        self.preview_summary.configure(text="尚未预览。", fg=MUTED)
        self.input_hint.configure(text="")
        self.apply_hint.configure(text="请先预览；确认无误后再写入资料库。")
        self.result_label.configure(text="")
        self.apply_btn.state(["disabled"])

    def _media_args(self) -> list[str]:
        if self.no_media_var.get():
            return ["--no-media"]
        kinds = [key for key in ("voice", "video", "file") if self.kind_vars[key].get()]
        if not kinds:
            return ["--no-media"]
        return ["--include-media", ",".join(kinds)]

    def _media_key(self) -> str:
        return "|".join(self._media_args())

    # -- 预览 ---------------------------------------------------------------
    def start_preview(self):
        if self.busy:
            return
        if not self.app.current_library:
            self.app.show_message("请先新建或选择资料库。", "warning")
            return
        path = self.input_var.get().strip()
        if not path:
            self.input_hint.configure(text="请先选择 聊天记录.json 或导出目录。")
            return
        if not Path(path).expanduser().exists():
            self.input_hint.configure(text="输入路径不存在，请重新选择。")
            return
        self.busy = True
        self.preview_btn.state(["disabled"])
        self.repreview_btn.state(["disabled"])
        self.apply_btn.state(["disabled"])
        self.input_hint.configure(text="")
        self.preview_summary.configure(text="正在生成预览…", fg=MUTED)
        self.result_label.configure(text="")
        argv = ["import", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--input", path, "--preview"] + self._media_args()
        self.app.submit_task("导入预览", argv, kind="write",
                             on_done=lambda task: self._on_preview(task, path))

    def _on_preview(self, task, path):
        self.busy = False
        self.preview_btn.state(["!disabled"])
        self.repreview_btn.state(["!disabled"])
        env = task.get("result") or {}
        if env.get("ok") and env.get("status") == "preview":
            result = env.get("result") or {}
            self.preview = result
            self.preview_id = result.get("preview_id") or ""
            self.preview_input = path
            self.preview_media_key = self._media_key()
            self.render_preview(result)
            self.apply_btn.state(["!disabled"] if self.preview_id else ["disabled"])
            self.apply_hint.configure(text="请核对上方差异与缺失说明；确认后点击「确认导入」。")
        else:
            self.preview = None
            self.preview_id = ""
            self.apply_btn.state(["disabled"])
            self.preview_tree.delete(*self.preview_tree.get_children())
            if env.get("error_category") == "stale_preview" or env.get("status") == "needs_preview":
                message = "输入或资料库已变化，请重新预览。"
                self.preview_summary.configure(text=message, fg=WARN)
                _set_text(self.preview_detail, message)
                self.input_hint.configure(text=message)
            else:
                message = env.get("message") or "预览失败"
                self.preview_summary.configure(text=message, fg=ERROR)
                _set_text(self.preview_detail, message + "\n\n" + str((env.get("error") or {}).get("hint") or ""))
                self.input_hint.configure(text=message)

    def render_preview(self, preview: dict):
        self.preview_tree.delete(*self.preview_tree.get_children())
        chats = preview.get("chats") or []
        total_new = total_dup = total_enrich = total_conflict = 0
        total_bytes = 0
        media_saved = media_missing = media_failed = media_review = 0
        lines: list[str] = []
        for chat in chats:
            counts = chat.get("counts") or {}
            images = chat.get("images") or {}
            media = chat.get("media") or {}
            by_kind = ((media.get("summary") or {}).get("by_kind") or {})
            saved = sum(int(v.get("saved") or 0) for v in by_kind.values())
            missing = sum(int(v.get("missing") or 0) for v in by_kind.values())
            failed = sum(int(v.get("failed") or 0) for v in by_kind.values())
            review = sum(int(v.get("review") or 0) for v in by_kind.values())
            media_saved += saved
            media_missing += missing
            media_failed += failed
            media_review += review
            total_new += int(counts.get("new") or 0)
            total_dup += int(counts.get("duplicate") or 0)
            total_enrich += int(counts.get("enriched") or 0)
            total_conflict += int(counts.get("conflict") or 0)
            total_bytes += int(chat.get("estimated_new_bytes") or 0)
            image_count = int(images.get("images_added") or 0) + int(images.get("images_upgraded") or 0)
            media_text = f"已存 {saved} / 缺 {missing + failed + review}"
            page_text = "将更新" if chat.get("page_would_update") else "不变"
            self.preview_tree.insert("", "end", values=(
                chat.get("name", ""), counts.get("new", 0), counts.get("duplicate", 0),
                counts.get("enriched", 0), counts.get("conflict", 0), image_count,
                media_text, _fmt_bytes(chat.get("estimated_new_bytes")), page_text))
            lines.append(f"■ {chat.get('name', '')}（{chat.get('username', '')}）"
                         f"{' · 新会话' if chat.get('new_chat') else ''}")
            lines.append(f"  消息：新增 {counts.get('new', 0)}，重复 {counts.get('duplicate', 0)}，"
                         f"补充 {counts.get('enriched', 0)}，冲突 {counts.get('conflict', 0)}；"
                         f"导入后共 {chat.get('message_count_after', 0)} 条")
            lines.append(f"  图片：新增 {images.get('images_added', 0)}，升级 {images.get('images_upgraded', 0)}，"
                         f"缺失 {images.get('images_missing', 0)}，失败 {images.get('images_failed', 0)}")
            if by_kind:
                parts = []
                for kind, label in (("voice", "语音"), ("video", "视频"), ("file", "文件")):
                    entry = by_kind.get(kind) or {}
                    if entry.get("requested"):
                        parts.append(f"{label} 请求 {entry.get('requested', 0)} / 已存 {entry.get('saved', 0)} / "
                                     f"缺 {entry.get('missing', 0)} / 失败 {entry.get('failed', 0)} / "
                                     f"待核对 {entry.get('review', 0)}")
                if parts:
                    lines.append("  媒体：" + "；".join(parts))
            lines.append(f"  预计新增占用：{_fmt_bytes(chat.get('estimated_new_bytes'))}；"
                         f"网页：{'将更新' if chat.get('page_would_update') else '无需更新'}；"
                         f"来源复用 {chat.get('sources_reused', 0)} 份")
            if chat.get("name_review"):
                lines.append(f"  ⚠ 名称待复核：{chat['name_review'].get('reason', '')}")
            lines.append("")

        missing_total = media_missing + media_failed + media_review
        summary = (f"共 {len(chats)} 个会话：新增 {total_new} 条，重复 {total_dup} 条，补充 {total_enrich} 条，"
                   f"冲突 {total_conflict} 条；预计新增占用 {_fmt_bytes(total_bytes)}")
        if missing_total:
            summary += f"；媒体缺失/失败/待核对 {missing_total} 项"
        self.preview_summary.configure(text=summary, fg=WARN if missing_total or total_conflict else TEXT)

        inputs = preview.get("inputs") or []
        if inputs:
            lines.append("【输入】")
            for item in inputs:
                lines.append(f"· {item.get('chat', '')}：{item.get('message_count', 0)} 条消息，"
                             f"{item.get('range_start', '')} ~ {item.get('range_end', '')}；"
                             f"校验：{item.get('verification', '')}；图片 {item.get('image_files_found', 0)} 个；"
                             f"媒体候选 {item.get('media_candidates', 0)} 个")
            lines.append("")
        warnings = preview.get("warnings") or []
        if warnings:
            lines.append("【警告】")
            for warning in warnings[:20]:
                if isinstance(warning, dict):
                    lines.append(f"· {warning.get('code', '')}：{warning.get('message', '')}"
                                 + (f"（{warning.get('relative_path', '')}）" if warning.get("relative_path") else ""))
                else:
                    lines.append(f"· {warning}")
            lines.append("")
        if missing_total:
            lines.append("【媒体缺失说明】")
            lines.append("有媒体声明但未找到原件或校验未通过。仍可导入消息与已有媒体；缺失项会记录为「缺失/失败/待核对」，"
                         "不会伪装成已归档。之后可在「媒体」页选择含 media[] 与媒体文件的补录目录，"
                         "使用「补录」只补媒体：不新增消息、不改会话名称。")
            lines.append("")
        lines.append("提示：确认导入时会再次校验预览编号；输入或资料库变化后需要重新预览。")
        _set_text(self.preview_detail, "\n".join(lines))

    # -- 应用 ---------------------------------------------------------------
    def apply_preview(self):
        if self.busy:
            return
        if not self.preview_id:
            self.apply_hint.configure(text="请先完成预览并确认差异。")
            return
        path = self.input_var.get().strip()
        if path != self.preview_input or self._media_key() != self.preview_media_key:
            self._invalidate("输入或媒体选项已变化，请重新预览。")
            return
        self.busy = True
        self.preview_btn.state(["disabled"])
        self.repreview_btn.state(["disabled"])
        self.apply_btn.state(["disabled"])
        self.apply_hint.configure(text="正在写入资料库并更新网页…")
        argv = ["import", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--input", path, "--apply", "--preview-id", self.preview_id] + self._media_args()
        self.app.submit_task("确认导入", argv, kind="write", on_done=self._on_apply)

    def _on_apply(self, task):
        self.busy = False
        self.preview_btn.state(["!disabled"])
        self.repreview_btn.state(["!disabled"])
        env = task.get("result") or {}
        result = env.get("result") or {}
        if env.get("cancelled") and env.get("committed"):
            self.preview_id = ""
            self.apply_btn.state(["disabled"])
            self.apply_hint.configure(text="数据已提交，但后续网页/索引派生被取消。可稍后重建网页与索引。")
            self.result_label.configure(
                text="已提交，但已取消后续派生（网页/索引）；数据已保留。可在「任务记录」中重试派生。",
                fg=WARN)
            self.app.refresh_active_library()
            return
        if env.get("ok") and env.get("status") in {"complete", "partial"}:
            self.preview_id = ""
            self.apply_btn.state(["disabled"])
            counts = result.get("counts") or {}
            media = (result.get("media") or {}).get("counts") or {}
            chats = result.get("chats") or []
            page_status = chats[0].get("page_status") if chats else ""
            text = (f"导入完成：新增 {counts.get('new', 0)} 条，补充 {counts.get('enriched', 0)} 条，"
                    f"冲突 {counts.get('conflict', 0)} 条；媒体已存 {media.get('saved', 0)}，"
                    f"缺失 {media.get('missing', 0)}，失败 {media.get('failed', 0)}。"
                    f"网页：{'已发布' if page_status == 'published' else '待刷新'}。")
            if env.get("status") == "partial":
                text += "（部分完成，可重新预览或重建网页）"
            self.apply_hint.configure(text="导入完成。可重新预览查看最新差异，或到「会话」打开固定网页。")
            self.result_label.configure(text=text, fg=OK if env.get("status") == "complete" else WARN)
            self.app.refresh_active_library()
            return
        if env.get("error_category") == "stale_preview" or env.get("status") == "needs_preview":
            self.preview_id = ""
            self.apply_btn.state(["disabled"])
            message = "输入或资料库已变化，请重新预览。"
            self.apply_hint.configure(text=message)
            self.result_label.configure(text=message, fg=WARN)
            return
        self.preview_id = ""
        self.apply_btn.state(["disabled"])
        message = env.get("message") or "导入失败"
        self.apply_hint.configure(text=message)
        self.result_label.configure(text=message + ("\n" + str((env.get("error") or {}).get("hint") or "")).rstrip(),
                                    fg=ERROR)

    def on_library_changed(self):
        self.clear()
        self.busy = False
        self.preview_btn.state(["!disabled"])
        self.repreview_btn.state(["!disabled"])


# ---------------------------------------------------------------------------
# 会话页
# ---------------------------------------------------------------------------

class ChatsPage(BasePage):
    COLUMNS = (("name", "会话", 230), ("type", "类型", 60), ("messages", "消息", 70),
               ("category", "分类", 85), ("tags", "标签", 130), ("page", "网页", 70),
               ("pending", "待核对", 55), ("checked", "最近检查", 145))

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.selected_chat = None
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_: self.render_chats())

        top = tk.Frame(self, bg=BG)
        top.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        _label(top, "会话列表", size=13, bold=True).pack(side="left")
        _label(top, "  筛选：", size=9, fg=MUTED).pack(side="left", padx=(10, 0))
        ttk.Entry(top, textvariable=self.filter_var, width=26).pack(side="left")
        ttk.Button(top, text="刷新", style="Secondary.TButton", command=self.reload).pack(side="right")

        card = _card(self)
        card.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 8))
        card.grid_rowconfigure(0, weight=1)
        card.grid_columnconfigure(0, weight=1)
        self.tree = ttk.Treeview(card, columns=[c[0] for c in self.COLUMNS], show="headings",
                                 selectmode="browse")
        for key, title, width in self.COLUMNS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=int(width * self.app.ui_scale),
                             anchor="w" if key in {"name", "tags", "checked"} else "center",
                             stretch=key in {"name", "tags"})
        vsb = ttk.Scrollbar(card, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(1, 0), pady=1)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        detail = _card(self)
        detail.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 16))
        detail.grid_columnconfigure(0, weight=1)
        self.detail_text = tk.Text(detail, height=8, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                   relief="flat", wrap="word", padx=10, pady=8,
                                   highlightbackground=BORDER, highlightthickness=1)
        self.detail_text.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 6))
        _set_text(self.detail_text, "选择一个会话查看详情。可在本机只读阅读器中打开固定网页，"
                                    "或重建网页、另存导出与查看统计。")
        buttons = tk.Frame(detail, bg=CARD)
        buttons.grid(row=1, column=0, sticky="w", padx=12, pady=(0, 10))
        self.open_btn = ttk.Button(buttons, text="打开固定网页", style="Accent.TButton",
                                   command=self.open_page, state="disabled")
        self.open_btn.pack(side="left")
        self.rebuild_btn = ttk.Button(buttons, text="重建网页", style="Secondary.TButton",
                                      command=self.rebuild_page, state="disabled")
        self.rebuild_btn.pack(side="left", padx=(8, 0))
        self.export_btn = ttk.Button(buttons, text="导出…", style="Secondary.TButton",
                                     command=self.export_chat, state="disabled")
        self.export_btn.pack(side="left", padx=(8, 0))
        self.stats_btn = ttk.Button(buttons, text="统计", style="Secondary.TButton",
                                    command=self.show_stats, state="disabled")
        self.stats_btn.pack(side="left", padx=(8, 0))

    def on_show(self):
        if not self.app.current_library:
            self.tree.delete(*self.tree.get_children())
            _set_text(self.detail_text, "请先在「首页」新建或选择资料库。")
            return
        if not self.app.chats:
            self.app.refresh_active_library()
        else:
            self.render_chats()

    def on_data_changed(self):
        self.render_chats()

    def on_library_changed(self):
        self.selected_chat = None
        self.tree.delete(*self.tree.get_children())
        for btn in (self.open_btn, self.rebuild_btn, self.export_btn, self.stats_btn):
            btn.state(["disabled"])
        _set_text(self.detail_text, "选择一个会话查看详情。")

    def reload(self):
        if self.app.current_library:
            self.app.refresh_active_library()

    def _chat_by_id(self, chat_id):
        for chat in self.app.chats:
            if chat.get("chat_id") == chat_id:
                return chat
        return None

    def render_chats(self):
        keyword = self.filter_var.get().strip().casefold()
        selected = self.selected_chat.get("chat_id") if self.selected_chat else None
        self.tree.delete(*self.tree.get_children())
        for chat in self.app.chats:
            haystack = " ".join([str(chat.get("name", "")), str(chat.get("category") or ""),
                                 " ".join(chat.get("tags") or [])]).casefold()
            if keyword and keyword not in haystack:
                continue
            page_map = {"published": "已发布", "pending": "待刷新", "none": "未生成"}
            self.tree.insert("", "end", iid=chat["chat_id"], values=(
                chat.get("name", ""), "群聊" if chat.get("chat_type") == "group" else "私聊",
                chat.get("message_count", 0), chat.get("category") or "—",
                "、".join(chat.get("tags") or []) or "—",
                page_map.get(chat.get("page_status"), chat.get("page_status") or "—"),
                chat.get("pending_conflicts", 0), _short_time(chat.get("last_checked_at"))))
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)
            self.tree.see(selected)
        elif self.selected_chat:
            self.selected_chat = None
            for btn in (self.open_btn, self.rebuild_btn, self.export_btn, self.stats_btn):
                btn.state(["disabled"])
            _set_text(self.detail_text, "选择一个会话查看详情。")

    def _on_select(self, _event=None):
        selection = self.tree.selection()
        if not selection:
            return
        chat = self._chat_by_id(selection[0])
        if chat is None:
            return
        self.selected_chat = chat
        for btn in (self.open_btn, self.rebuild_btn, self.export_btn, self.stats_btn):
            btn.state(["!disabled"])
        _set_text(self.detail_text, f"正在读取「{chat.get('name', '')}」的详情…")
        argv = ["status", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--chat", chat["chat_id"]]
        self.app.submit_task("读取会话详情", argv, kind="read",
                             on_done=lambda task, _cid=chat["chat_id"]: self._on_status(task, _cid))

    def _on_status(self, task, chat_id):
        if not self.selected_chat or self.selected_chat.get("chat_id") != chat_id:
            return
        env = task.get("result") or {}
        if not env.get("ok"):
            _set_text(self.detail_text, "读取会话详情失败：" + str(env.get("message") or ""))
            return
        result = env.get("result") or {}
        page_map = {"published": "已发布", "pending": "待刷新", "none": "未生成"}
        lines = [
            f"会话：{result.get('chat', '')}（{'群聊' if result.get('chat_type') == 'group' else '私聊'}）"
            f" · {result.get('chat_id', '')}",
            f"消息：{result.get('message_count', 0)} 条 · 转发 {result.get('forwarded_count', 0)} 条 · "
            f"待核对冲突 {result.get('pending_conflicts', 0)}",
            f"覆盖：{_short_time(result.get('archive_start'))} ~ {_short_time(result.get('continuous_until'))}；"
            f"已知缺口 {len(result.get('known_gaps') or [])} 个",
            f"图片：可用 {result.get('image_available', 0)} / 总 {result.get('image_total', 0)}"
            f"（缺失 {result.get('image_missing', 0)}，失败 {result.get('image_failed', 0)}）",
            f"网页：{page_map.get(result.get('page_status'), result.get('page_status'))} · "
            f"版本 {result.get('published_version', 0)} · 更新 {_short_time(result.get('page_published_at'))}"
            + (f" · 错误 {result.get('page_last_error')}" if result.get("page_last_error") else ""),
            f"分类：{_tax_name(result.get('category')) or '未分类'} · "
            f"标签：{'、'.join(_tax_names(result.get('tags'))) or '无'}",
            f"网页文件：{result.get('page_file', '')}",
        ]
        runs = result.get("recent_runs") or []
        if runs:
            lines.append("最近任务：" + "；".join(
                f"{run.get('operation', '')}/{run.get('status', '')}"
                + (f"/{run.get('error_code')}" if run.get("error_code") else "") for run in runs[:3]))
        _set_text(self.detail_text, "\n".join(lines))

    def open_page(self):
        if not self.selected_chat:
            return
        chat = self.selected_chat
        if chat.get("page_status") != "published":
            if self.app.ask_yes_no("固定网页尚未生成或待刷新，是否先重建网页？"):
                self.rebuild_page()
            return
        url = self.app.open_chat_page(chat["chat_id"])
        if url:
            _set_text(self.detail_text, f"已在本机只读阅读器中打开固定网页：\n{url}\n\n"
                                        "阅读器仅监听 127.0.0.1，带随机令牌；网页为离线静态文件。")

    def rebuild_page(self):
        if not self.selected_chat:
            return
        chat = self.selected_chat
        argv = ["rebuild-page", "--root", str(self.app.current_root),
                "--library", self.app.current_library, "--chat", chat["chat_id"]]
        self.app.submit_task("重建固定网页", argv, kind="write",
                             on_done=lambda task, _cid=chat["chat_id"]: self._on_rebuild(task, _cid))

    def _on_rebuild(self, task, chat_id):
        env = task.get("result") or {}
        if env.get("ok"):
            self.app.set_status("固定网页已重建")
            self.app.refresh_active_library()
            self.app.submit_task("读取会话详情", ["status", "--root", str(self.app.current_root),
                                                  "--library", self.app.current_library, "--chat", chat_id],
                                 kind="read", on_done=lambda t, _cid=chat_id: self._on_status(t, _cid))
        else:
            self.app.show_message(env.get("message") or "重建网页失败", "error")

    def export_chat(self):
        if not self.selected_chat:
            return
        chat = self.selected_chat
        out = self.app.ask_directory("选择导出目录（另存为独立 TXT/JSON/网页）")
        if not out:
            return
        argv = ["export", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--chat", chat["chat_id"], "--output", out]
        self.app.submit_task("另存导出", argv, kind="write",
                             on_done=lambda task: self._on_export(task, out))

    def _on_export(self, task, out):
        env = task.get("result") or {}
        if env.get("ok"):
            result = env.get("result") or {}
            text = (f"导出完成：{result.get('messages', 0)} 条消息；已写入 {out}\n"
                    f"TXT：{result.get('text_file', '')}\nJSON：{result.get('json_file', '')}\n"
                    f"网页：{result.get('html_file', '') or '（未生成）'}")
            self.app.show_message(text, "info")
            _set_text(self.detail_text, text)
        else:
            self.app.show_message(env.get("message") or "导出失败", "error")

    def show_stats(self):
        if not self.selected_chat:
            return
        chat = self.selected_chat
        argv = ["stats", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--chat", chat["chat_id"]]
        self.app.submit_task("会话统计", argv, kind="read",
                             on_done=lambda task: self._on_stats(task, chat.get("name", "")))

    def _on_stats(self, task, name):
        env = task.get("result") or {}
        if not env.get("ok"):
            self.app.show_message(env.get("message") or "统计失败", "error")
            return
        result = env.get("result") or {}
        stats = result.get("chat") or {}
        lines = [
            f"{stats.get('name', name)}（{'群聊' if stats.get('chat_type') == 'group' else '私聊'}）",
            f"消息 {stats.get('message_count', 0)} 条 · 系统 {stats.get('system_message_count', 0)} 条 · "
            f"转发 {stats.get('forwarded_count', 0)} 条",
            f"图片 可用 {stats.get('image_available', 0)} / 总 {stats.get('image_total', 0)}；"
            f"媒体 已存 {stats.get('media_saved', 0)} / 总 {stats.get('media_total', 0)}",
            f"待核对冲突 {stats.get('pending_conflicts', 0)} · 未决引用 {stats.get('unresolved_reference_count', 0)}",
            "", "【类型分布】",
        ]
        for item in (stats.get("types") or [])[:10]:
            lines.append(f"  {item.get('type', '')}：{item.get('count', 0)} 条（{item.get('share', 0)}%）")
        lines.append("")
        lines.append("【发言排行】")
        for index, item in enumerate((stats.get("speakers") or [])[:10], 1):
            lines.append(f"  {index}. {item.get('display_sender', '')}：{item.get('message_count', 0)} 条"
                         f"（{item.get('share', 0)}%）")
        lines.append("")
        lines.append("【按月】")
        for item in (stats.get("monthly") or [])[-12:]:
            lines.append(f"  {item.get('month', '')}：{item.get('count', 0)} 条")
        window = tk.Toplevel(self.app.tk)
        window.title(f"会话统计 · {stats.get('name', name)}")
        window.geometry("680x560")
        window.configure(bg=BG)
        text = tk.Text(window, font=_font(10), bg=CARD, fg=TEXT, relief="flat", wrap="word",
                       padx=14, pady=12, highlightbackground=BORDER, highlightthickness=1)
        text.pack(fill="both", expand=True, padx=14, pady=14)
        text.insert("1.0", "\n".join(lines))
        text.configure(state="disabled")


# ---------------------------------------------------------------------------
# 搜索页
# ---------------------------------------------------------------------------

class SearchPage(BasePage):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(2, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.results = []
        self.selected_result = None
        self._chat_map: dict[str, str] = {}
        self.query_var = tk.StringVar()
        self.chat_var = tk.StringVar(value="全部会话")
        self.source_var = tk.StringVar(value="原文 + 转写")
        self.limit_var = tk.StringVar(value="50")

        top = _card(self)
        top.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        top.grid_columnconfigure(0, weight=1)
        row1 = tk.Frame(top, bg=CARD)
        row1.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        row1.grid_columnconfigure(0, weight=1)
        self.query_entry = ttk.Entry(row1, textvariable=self.query_var, font=_font(11))
        self.query_entry.grid(row=0, column=0, sticky="ew")
        self.query_entry.bind("<Return>", lambda _e: self.start_search())
        self.search_btn = ttk.Button(row1, text="搜索", style="Accent.TButton", command=self.start_search)
        self.search_btn.grid(row=0, column=1, padx=(8, 0))
        ttk.Button(row1, text="清空", style="Secondary.TButton", command=self.clear).grid(
            row=0, column=2, padx=(8, 0))
        row2 = tk.Frame(top, bg=CARD)
        row2.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 12))
        _label(row2, "会话：", size=9, fg=MUTED, bg=CARD).pack(side="left")
        self.chat_combo = ttk.Combobox(row2, textvariable=self.chat_var, state="readonly", width=26,
                                       font=_font(9))
        self.chat_combo.pack(side="left")
        _label(row2, "  范围：", size=9, fg=MUTED, bg=CARD).pack(side="left", padx=(10, 0))
        ttk.Combobox(row2, textvariable=self.source_var, state="readonly", width=12,
                     values=["原文 + 转写", "仅原文", "仅转写"], font=_font(9)).pack(side="left")
        _label(row2, "  条数：", size=9, fg=MUTED, bg=CARD).pack(side="left", padx=(10, 0))
        ttk.Entry(row2, textvariable=self.limit_var, width=6).pack(side="left")
        _label(row2, "  多个关键词用空格分隔；范围含原文与转写。", size=9, fg=MUTED,
               bg=CARD).pack(side="left", padx=(10, 0))

        self.summary = _label(self, "尚未搜索。输入关键词后按 Enter 或点击「搜索」。", size=10, fg=MUTED)
        self.summary.grid(row=1, column=0, sticky="w", padx=22, pady=(0, 6))

        card = _card(self)
        card.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 8))
        card.grid_rowconfigure(0, weight=1)
        card.grid_columnconfigure(0, weight=1)
        columns = (("time", "时间", 150), ("chat", "会话", 170), ("sender", "发送人", 110),
                   ("type", "类型", 70), ("snippet", "命中摘要", 520))
        self.tree = ttk.Treeview(card, columns=[c[0] for c in columns], show="headings",
                                 selectmode="browse")
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=int(width * self.app.ui_scale), anchor="w",
                             stretch=key in {"snippet", "chat"})
        vsb = ttk.Scrollbar(card, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(1, 0), pady=1)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        detail = _card(self)
        detail.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 16))
        detail.grid_columnconfigure(0, weight=1)
        self.detail_text = tk.Text(detail, height=5, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                   relief="flat", wrap="word", padx=10, pady=8,
                                   highlightbackground=BORDER, highlightthickness=1)
        self.detail_text.grid(row=0, column=0, sticky="ew", padx=12, pady=(10, 6))
        _set_text(self.detail_text, "选择一条结果查看摘要；点击「在阅读器中定位」可跳到固定网页中的原消息。")
        buttons = tk.Frame(detail, bg=CARD)
        buttons.grid(row=1, column=0, sticky="w", padx=12, pady=(0, 10))
        self.locate_btn = ttk.Button(buttons, text="在阅读器中定位原消息", style="Accent.TButton",
                                     command=self.locate, state="disabled")
        self.locate_btn.pack(side="left")
        ttk.Button(buttons, text="复制摘要", style="Secondary.TButton",
                   command=self.copy_snippet).pack(side="left", padx=(8, 0))

    def on_show(self):
        self.update_chat_combo()
        if self.app.current_library and not self.app.chats:
            self.app.refresh_active_library()

    def on_data_changed(self):
        self.update_chat_combo()

    def on_library_changed(self):
        self.results = []
        self.selected_result = None
        self.tree.delete(*self.tree.get_children())
        self.summary.configure(text="尚未搜索。输入关键词后按 Enter 或点击「搜索」。", fg=MUTED)
        _set_text(self.detail_text, "选择一条结果查看摘要；点击「在阅读器中定位」可跳到固定网页中的原消息。")
        self.locate_btn.state(["disabled"])
        self.update_chat_combo()

    def update_chat_combo(self):
        self._chat_map = {"全部会话": ""}
        values = ["全部会话"]
        for chat in self.app.chats:
            display = f"{chat.get('name', '')} · {chat.get('chat_id', '')}"
            self._chat_map[display] = chat.get("chat_id", "")
            values.append(display)
        self.chat_combo.configure(values=values)
        if self.chat_var.get() not in self._chat_map:
            self.chat_var.set("全部会话")

    def set_query(self, text: str):
        self.query_var.set(text)

    def focus_query(self):
        self.query_entry.focus_set()
        self.query_entry.selection_range(0, "end")

    def clear(self):
        self.query_var.set("")
        self.results = []
        self.selected_result = None
        self.tree.delete(*self.tree.get_children())
        self.summary.configure(text="尚未搜索。输入关键词后按 Enter 或点击「搜索」。", fg=MUTED)
        _set_text(self.detail_text, "选择一条结果查看摘要；点击「在阅读器中定位」可跳到固定网页中的原消息。")
        self.locate_btn.state(["disabled"])

    def start_search(self):
        if not self.app.current_library:
            self.app.show_message("请先新建或选择资料库。", "warning")
            return
        query = self.query_var.get().strip()
        if not query:
            self.summary.configure(text="请输入关键词。", fg=WARN)
            return
        try:
            limit = max(1, min(500, int(self.limit_var.get().strip() or "50")))
        except ValueError:
            limit = 50
        argv = ["search", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--query", query, "--limit", str(limit)]
        chat_id = self._chat_map.get(self.chat_var.get(), "")
        if chat_id:
            argv += ["--chat", chat_id]
        source = {"原文 + 转写": "all", "仅原文": "original", "仅转写": "transcript"}.get(
            self.source_var.get(), "all")
        if source != "all":
            argv += ["--source", source]
        self.summary.configure(text="正在搜索…", fg=MUTED)
        self.tree.delete(*self.tree.get_children())
        self.locate_btn.state(["disabled"])
        self.app.submit_task("跨会话搜索", argv, kind="read", on_done=self._on_search)

    def _on_search(self, task):
        env = task.get("result") or {}
        if not env.get("ok"):
            self.summary.configure(text=env.get("message") or "搜索失败", fg=ERROR)
            return
        result = env.get("result") or {}
        self.results = result.get("results") or []
        self.tree.delete(*self.tree.get_children())
        for index, item in enumerate(self.results):
            self.tree.insert("", "end", iid=str(index), values=(
                _short_time(item.get("time")), item.get("chat", ""), item.get("sender", ""),
                item.get("type", ""), str(item.get("snippet", "")).replace("\n", " ")[:180]))
        mode = result.get("mode", "")
        self.summary.configure(
            text=f"找到 {result.get('total', 0)} 条结果（显示 {len(self.results)} 条；模式 {mode}；"
                 f"来源 {result.get('source', 'all')}）", fg=TEXT if self.results else MUTED)
        if self.results:
            self.tree.selection_set("0")
            self.tree.see("0")

    def _on_select(self, _event=None):
        selection = self.tree.selection()
        if not selection:
            return
        try:
            item = self.results[int(selection[0])]
        except (ValueError, IndexError):
            return
        self.selected_result = item
        self.locate_btn.state(["!disabled"])
        lines = [
            f"会话：{item.get('chat', '')} · 发送人：{item.get('sender', '')} · 时间：{_short_time(item.get('time'))}",
            f"类型：{item.get('type', '')} · 命中字段：{item.get('matched_field', '')} · 消息 ID：{item.get('message_id', '')}",
            f"摘要：{item.get('snippet', '')}",
        ]
        if item.get("transcript_snippet"):
            lines.append(f"转写命中：{item.get('transcript_snippet', '')}")
        if item.get("media_kinds"):
            lines.append(f"媒体：{item.get('media_kinds', '')} · 状态：{item.get('media_statuses', '')}")
        lines.append(f"定位焦点：{item.get('focus', '')}")
        _set_text(self.detail_text, "\n".join(lines))

    def locate(self):
        if not self.selected_result:
            return
        item = self.selected_result
        chat = next((c for c in self.app.chats if c.get("chat_id") == item.get("chat_id")), None)
        if chat is not None and chat.get("page_status") != "published":
            self.app.show_message("该会话的固定网页尚未生成或待刷新，请先到「会话」重建网页。", "warning")
            return
        url = self.app.open_chat_page(item.get("chat_id", ""), focus=item.get("focus"))
        if url:
            self.app.set_status("已在阅读器中定位原消息")
            _set_text(self.detail_text, f"已在阅读器中定位原消息（焦点 {item.get('focus', '')}）：\n{url}\n\n"
                                        "若浏览器未自动滚动，请确认已打开固定网页并允许本机地址。")

    def copy_snippet(self):
        if not self.selected_result:
            return
        try:
            self.app.tk.clipboard_clear()
            self.app.tk.clipboard_append(str(self.selected_result.get("snippet", "")))
            self.app.set_status("已复制摘要到剪贴板")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 媒体页
# ---------------------------------------------------------------------------

class MediaPage(BasePage):
    KIND_MAP = {"全部类型": "", "语音": "voice", "视频": "video", "文件": "file"}
    STATUS_MAP = {"全部状态": "", "已保存": "saved", "缺失": "missing", "失败": "failed",
                  "待核对": "review", "可播放": "playable", "不支持": "unsupported"}

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(2, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.items = []
        self.selected_item = None
        self._chat_map: dict[str, str] = {}
        self.chat_var = tk.StringVar(value="全部会话")
        self.kind_var = tk.StringVar(value="全部类型")
        self.status_var = tk.StringVar(value="全部状态")
        self.query_var = tk.StringVar()
        self.backfill_var = tk.StringVar()
        self.backfill_preview_id = ""
        self.backfill_preview = None

        top = _card(self)
        top.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        row = tk.Frame(top, bg=CARD)
        row.pack(fill="x", padx=14, pady=10)
        _label(row, "会话：", size=9, fg=MUTED, bg=CARD).pack(side="left")
        self.chat_combo = ttk.Combobox(row, textvariable=self.chat_var, state="readonly", width=24,
                                       font=_font(9))
        self.chat_combo.pack(side="left")
        _label(row, " 类型：", size=9, fg=MUTED, bg=CARD).pack(side="left")
        ttk.Combobox(row, textvariable=self.kind_var, state="readonly", width=9,
                     values=list(self.KIND_MAP), font=_font(9)).pack(side="left")
        _label(row, " 状态：", size=9, fg=MUTED, bg=CARD).pack(side="left")
        ttk.Combobox(row, textvariable=self.status_var, state="readonly", width=9,
                     values=list(self.STATUS_MAP), font=_font(9)).pack(side="left")
        _label(row, " 名称：", size=9, fg=MUTED, bg=CARD).pack(side="left")
        entry = ttk.Entry(row, textvariable=self.query_var, width=16)
        entry.pack(side="left")
        entry.bind("<Return>", lambda _e: self.load_media())
        ttk.Button(row, text="刷新", style="Secondary.TButton", command=self.load_media).pack(
            side="left", padx=(8, 0))
        ttk.Button(row, text="阅读器媒体页", style="Secondary.TButton",
                   command=self.open_reader_media).pack(side="right")

        self.summary = _label(self, "尚未读取媒体列表。", size=10, fg=MUTED)
        self.summary.grid(row=1, column=0, sticky="w", padx=22, pady=(0, 6))

        card = _card(self)
        card.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 8))
        card.grid_rowconfigure(0, weight=1)
        card.grid_columnconfigure(0, weight=1)
        columns = (("time", "时间", 130), ("chat", "会话", 120), ("kind", "类型", 55),
                   ("name", "名称", 190), ("archive", "归档", 70), ("playback", "播放", 70),
                   ("size", "大小", 65), ("reason", "原因", 160))
        self.tree = ttk.Treeview(card, columns=[c[0] for c in columns], show="headings",
                                 selectmode="browse")
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=int(width * self.app.ui_scale),
                             anchor="w" if key in {"name", "chat", "reason"} else "center",
                             stretch=key in {"name", "chat"})
        vsb = ttk.Scrollbar(card, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(1, 0), pady=1)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        detail = _card(self)
        detail.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 8))
        detail.grid_columnconfigure(0, weight=1)
        self.detail_text = tk.Text(detail, height=4, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                   relief="flat", wrap="word", padx=10, pady=6,
                                   highlightbackground=BORDER, highlightthickness=1)
        self.detail_text.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 6))
        _set_text(self.detail_text, "选择一项媒体查看状态说明。缺失/失败/待核对的媒体可在下方用补录包补齐；"
                                    "补录只补媒体，不新增消息、不改会话名称。")
        buttons = tk.Frame(detail, bg=CARD)
        buttons.grid(row=1, column=0, sticky="w", padx=12, pady=(0, 8))
        ttk.Button(buttons, text="修复语音播放副本", style="Secondary.TButton",
                   command=self.repair_derivatives).pack(side="left")

        backfill = _card(self)
        backfill.grid(row=4, column=0, sticky="ew", padx=20, pady=(0, 16))
        backfill.grid_columnconfigure(0, weight=1)
        _label(backfill, "补录缺失媒体", size=11, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=14, pady=(10, 2))
        _label(backfill, "选择包含 media[] 与媒体文件的导出目录（或 聊天记录.json）；先预览可恢复项，再确认补录。",
               size=9, fg=MUTED, bg=CARD).grid(row=1, column=0, sticky="w", padx=14)
        row2 = tk.Frame(backfill, bg=CARD)
        row2.grid(row=2, column=0, sticky="ew", padx=14, pady=(6, 10))
        row2.grid_columnconfigure(0, weight=1)
        ttk.Entry(row2, textvariable=self.backfill_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(row2, text="选补录目录…", style="Secondary.TButton",
                   command=self.pick_backfill_dir).grid(row=0, column=1, padx=(8, 0))
        self.backfill_preview_btn = ttk.Button(row2, text="预览补录", style="Secondary.TButton",
                                               command=self.start_backfill_preview)
        self.backfill_preview_btn.grid(row=0, column=2, padx=(8, 0))
        self.backfill_apply_btn = ttk.Button(row2, text="确认补录", style="Accent.TButton",
                                             command=self.apply_backfill, state="disabled")
        self.backfill_apply_btn.grid(row=0, column=3, padx=(8, 0))
        self.backfill_msg = _label(backfill, "", size=9, fg=MUTED, bg=CARD, wrap=900)
        self.backfill_msg.grid(row=3, column=0, sticky="w", padx=14, pady=(0, 10))

    def on_show(self):
        self.update_chat_combo()
        if self.app.current_library:
            self.load_media()

    def on_data_changed(self):
        self.update_chat_combo()

    def on_library_changed(self):
        self.items = []
        self.selected_item = None
        self.tree.delete(*self.tree.get_children())
        self.backfill_preview_id = ""
        self.backfill_preview = None
        self.backfill_apply_btn.state(["disabled"])
        self.backfill_msg.configure(text="")
        self.summary.configure(text="尚未读取媒体列表。", fg=MUTED)
        _set_text(self.detail_text, "选择一项媒体查看状态说明。")
        self.update_chat_combo()

    def update_chat_combo(self):
        self._chat_map = {"全部会话": ""}
        values = ["全部会话"]
        for chat in self.app.chats:
            display = f"{chat.get('name', '')} · {chat.get('chat_id', '')}"
            self._chat_map[display] = chat.get("chat_id", "")
            values.append(display)
        self.chat_combo.configure(values=values)
        if self.chat_var.get() not in self._chat_map:
            self.chat_var.set("全部会话")

    def load_media(self):
        if not self.app.current_library:
            return
        root, lib = str(self.app.current_root), self.app.current_library
        chat_id = self._chat_map.get(self.chat_var.get(), "")
        kind = self.KIND_MAP.get(self.kind_var.get(), "")
        status = self.STATUS_MAP.get(self.status_var.get(), "")
        query = self.query_var.get().strip()
        self.summary.configure(text="正在读取媒体列表…", fg=MUTED)
        self.app.run_async("读取媒体列表",
                           lambda: ops.list_media(root, lib, chat=chat_id or None, kind=kind or None,
                                                  status=status or None, query=query),
                           on_done=lambda result, _lib=lib: self._on_media(result, _lib))

    def _on_media(self, result, lib):
        if lib != self.app.current_library:
            return
        if not result.get("ok"):
            self.summary.configure(text="读取媒体列表失败：" + str((result.get("error") or {}).get("reason", "")),
                                   fg=ERROR)
            return
        self.items = result.get("items") or []
        self.tree.delete(*self.tree.get_children())
        counts: dict[str, int] = {}
        for index, item in enumerate(self.items):
            archive_status = item.get("archive_status") or ""
            counts[archive_status] = counts.get(archive_status, 0) + 1
            kind_label = {"voice": "语音", "video": "视频", "file": "文件"}.get(item.get("kind"), item.get("kind"))
            archive_label = {"saved": "已保存", "missing": "缺失", "failed": "失败", "review": "待核对"}.get(
                archive_status, archive_status)
            playback_label = {"playable": "可播放", "failed": "失败", "missing": "缺失",
                              "not_generated": "未生成", "not_applicable": "不适用",
                              "unsupported": "不支持"}.get(item.get("playback_status"), item.get("playback_status") or "—")
            self.tree.insert("", "end", iid=str(index), values=(
                _short_time(item.get("time")), item.get("chat", ""), kind_label,
                item.get("original_name", ""), archive_label, playback_label,
                _fmt_bytes(item.get("bytes")), item.get("reason", "") or "—"))
        total = result.get("total", len(self.items))
        parts = " · ".join(f"{k} {v}" for k, v in counts.items()) if counts else "无媒体记录"
        text = f"共 {total} 项媒体（显示 {len(self.items)} 项）：{parts}"
        if result.get("truncated"):
            text += "；结果较多，仅显示前 500 项，请用筛选缩小范围"
        self.summary.configure(text=text, fg=TEXT if self.items else MUTED)
        self.app.set_status("媒体列表已刷新：" + text)
        if self.items:
            self.tree.selection_set("0")
            self._on_select()
        else:
            self.selected_item = None
            _set_text(self.detail_text, "没有符合条件的媒体记录。缺失/失败/待核对的媒体可用下方补录包补齐。")

    def _on_select(self, _event=None):
        selection = self.tree.selection()
        if not selection:
            return
        try:
            item = self.items[int(selection[0])]
        except (ValueError, IndexError):
            return
        self.selected_item = item
        archive_status = item.get("archive_status")
        kind_label = {"voice": "语音", "video": "视频", "file": "文件"}.get(item.get("kind"), item.get("kind"))
        lines = [
            f"{kind_label} · {item.get('original_name', '')} · {item.get('chat', '')} · "
            f"{_short_time(item.get('time'))} · {item.get('sender', '')}",
            f"归档状态：{archive_status} · 原因：{item.get('reason') or '—'} · "
            f"播放副本：{item.get('playback_status') or '—'} · 大小：{_fmt_bytes(item.get('bytes'))}",
        ]
        if archive_status == "missing":
            lines.append("缺失说明：原件未随导出提供或文件缺失。消息与其他内容不受影响；"
                         "可在下方选择含 media[] 与媒体文件的补录目录，只补媒体、不新增消息、不改会话名称。")
        elif archive_status == "failed":
            lines.append("失败说明：原件校验失败（摘要/大小不符或读取失败）。请重新导出或核对补录包后重试。")
        elif archive_status == "review":
            lines.append("待核对说明：存在多个候选或关联不明确，需人工核对；不会自动猜测。")
        elif archive_status == "saved":
            lines.append("已保存：原件已归档；语音/视频的播放副本状态单独显示，缺少 FFmpeg 时原件仍安全保留。")
        else:
            lines.append("该媒体尚未归档或未请求归档。")
        _set_text(self.detail_text, "\n".join(lines))

    def pick_backfill_dir(self):
        path = filedialog.askdirectory(title="选择补录目录（含 media[] 与媒体文件）")
        if path:
            self.backfill_var.set(path)
            self.backfill_preview_id = ""
            self.backfill_apply_btn.state(["disabled"])

    def start_backfill_preview(self):
        if not self.app.current_library:
            self.app.show_message("请先新建或选择资料库。", "warning")
            return
        path = self.backfill_var.get().strip()
        if not path:
            self.backfill_msg.configure(text="请先选择补录目录。", fg=WARN)
            return
        if not Path(path).expanduser().exists():
            self.backfill_msg.configure(text="补录路径不存在，请重新选择。", fg=WARN)
            return
        argv = ["retry-media", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--input", path, "--preview"]
        self.backfill_msg.configure(text="正在生成补录预览…", fg=MUTED)
        self.backfill_apply_btn.state(["disabled"])
        self.app.submit_task("补录预览", argv, kind="write",
                             on_done=lambda task: self._on_backfill_preview(task, path))

    def _on_backfill_preview(self, task, path):
        env = task.get("result") or {}
        if env.get("ok") and env.get("status") == "preview":
            result = env.get("result") or {}
            self.backfill_preview = result
            self.backfill_preview_id = result.get("preview_id") or ""
            counts = result.get("counts") or {}
            text = (f"补录预览：可恢复 {counts.get('recoverable', 0)} 项，仍缺失 {counts.get('still_missing', 0)} 项，"
                    f"仍失败 {counts.get('still_failed', 0)} 项，待核对 {counts.get('still_review', 0)} 项。")
            self.backfill_msg.configure(text=text, fg=TEXT if counts.get("recoverable") else WARN)
            if self.backfill_preview_id and counts.get("recoverable", 0) > 0:
                self.backfill_apply_btn.state(["!disabled"])
            else:
                self.backfill_apply_btn.state(["disabled"])
        else:
            self.backfill_preview_id = ""
            self.backfill_apply_btn.state(["disabled"])
            self.backfill_msg.configure(text=env.get("message") or "补录预览失败", fg=ERROR)

    def apply_backfill(self):
        if not self.backfill_preview_id:
            self.backfill_msg.configure(text="请先预览补录。", fg=WARN)
            return
        path = self.backfill_var.get().strip()
        argv = ["retry-media", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--input", path, "--apply", "--preview-id", self.backfill_preview_id]
        self.backfill_msg.configure(text="正在补录媒体…", fg=MUTED)
        self.backfill_apply_btn.state(["disabled"])
        self.app.submit_task("确认补录", argv, kind="write", on_done=self._on_backfill_apply)

    def _on_backfill_apply(self, task):
        env = task.get("result") or {}
        self.backfill_preview_id = ""
        if env.get("ok") and env.get("status") in {"complete", "partial"}:
            counts = (env.get("result") or {}).get("counts") or {}
            text = (f"补录完成：恢复 {counts.get('recovered', 0)} 项，仍缺失 {counts.get('still_missing', 0)} 项，"
                    f"失败 {counts.get('failed', 0)} 项。只补媒体，不新增消息、不改会话名称。")
            self.backfill_msg.configure(text=text, fg=OK if env.get("status") == "complete" else WARN)
            self.app.refresh_active_library()
            self.load_media()
        else:
            self.backfill_msg.configure(text=env.get("message") or "补录失败", fg=ERROR)

    def repair_derivatives(self):
        if not self.app.current_library:
            return
        argv = ["repair", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--media", "--apply"]
        self.app.submit_task("修复语音播放副本", argv, kind="write",
                             on_done=lambda task: self._after_repair(task))

    def _after_repair(self, task):
        env = task.get("result") or {}
        if env.get("ok"):
            self.app.set_status("播放副本修复完成")
            self.load_media()
        else:
            self.app.show_message(env.get("message") or "修复失败", "error")

    def open_reader_media(self):
        if not self.app.current_library_dir:
            return
        try:
            self.app.reader.open_page(self.app.current_library_dir, "/media")
            self.app.set_status("已打开阅读器媒体页")
        except Exception as exc:
            self.app.show_message("无法打开阅读器媒体页：" + str(exc), "error")


# ---------------------------------------------------------------------------
# 分类标签页
# ---------------------------------------------------------------------------

class TaxonomyPage(BasePage):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.selected_chat = None
        self.cat_var = tk.StringVar(value="（未分类）")
        self.tag_var = tk.StringVar(value="")
        self.new_cat_var = tk.StringVar()
        self.new_tag_var = tk.StringVar()

        top = tk.Frame(self, bg=BG)
        top.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        _label(top, "分类与标签", size=13, bold=True).pack(side="left")
        _label(top, "  每个会话最多一个分类，可有多个标签；分类/标签进入备份，阅读器只读。",
               size=9, fg=MUTED).pack(side="left", padx=(10, 0))
        ttk.Button(top, text="刷新", style="Secondary.TButton", command=self.reload).pack(side="right")

        main = tk.Frame(self, bg=BG)
        main.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 16))
        main.grid_columnconfigure(0, weight=1)
        main.grid_columnconfigure(1, weight=0)
        main.grid_rowconfigure(0, weight=1)

        left = _card(main)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left.grid_rowconfigure(0, weight=1)
        left.grid_columnconfigure(0, weight=1)
        columns = (("name", "会话", 240), ("category", "分类", 120), ("tags", "标签", 220))
        self.tree = ttk.Treeview(left, columns=[c[0] for c in columns], show="headings",
                                 selectmode="browse")
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=int(width * self.app.ui_scale), anchor="w",
                             stretch=key in {"name", "tags"})
        vsb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(1, 0), pady=1)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        right = _card(main, width=430)
        right.grid(row=0, column=1, sticky="ns")
        right.grid_propagate(False)
        right.configure(width=430)
        self.chat_label = _label(right, "请选择左侧会话", size=10, bold=True, bg=CARD, wrap=390)
        self.chat_label.pack(anchor="w", padx=14, pady=(12, 4))

        _label(right, "分类（单选）", size=9, bold=True, fg=MUTED, bg=CARD).pack(anchor="w", padx=14, pady=(6, 2))
        row = tk.Frame(right, bg=CARD)
        row.pack(fill="x", padx=14)
        self.cat_combo = ttk.Combobox(row, textvariable=self.cat_var, state="readonly", width=18,
                                      font=_font(9))
        self.cat_combo.pack(side="left")
        ttk.Button(row, text="设为分类", style="Secondary.TButton", command=self.set_category).pack(
            side="left", padx=(6, 0))
        ttk.Button(row, text="清除", style="Secondary.TButton", command=self.clear_category).pack(
            side="left", padx=(4, 0))

        row = tk.Frame(right, bg=CARD)
        row.pack(fill="x", padx=14, pady=(6, 0))
        ttk.Entry(row, textvariable=self.new_cat_var, width=18).pack(side="left")
        ttk.Button(row, text="新建分类", style="Secondary.TButton", command=self.create_category).pack(
            side="left", padx=(6, 0))
        self.cat_list = tk.Listbox(right, height=3, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                   relief="flat", highlightbackground=BORDER, highlightthickness=1,
                                   exportselection=False)
        self.cat_list.pack(fill="x", padx=14, pady=(6, 2))
        row = tk.Frame(right, bg=CARD)
        row.pack(fill="x", padx=14)
        ttk.Button(row, text="重命名所选分类…", style="Secondary.TButton",
                   command=self.rename_category).pack(side="left")
        ttk.Button(row, text="删除所选分类…", style="Secondary.TButton",
                   command=self.delete_category).pack(side="left", padx=(6, 0))

        _label(right, "标签（多选）", size=9, bold=True, fg=MUTED, bg=CARD).pack(
            anchor="w", padx=14, pady=(10, 2))
        row = tk.Frame(right, bg=CARD)
        row.pack(fill="x", padx=14)
        self.tag_combo = ttk.Combobox(row, textvariable=self.tag_var, state="readonly", width=18,
                                      font=_font(9))
        self.tag_combo.pack(side="left")
        ttk.Button(row, text="添加标签", style="Secondary.TButton", command=self.attach_tag).pack(
            side="left", padx=(6, 0))
        ttk.Button(row, text="移除标签", style="Secondary.TButton", command=self.detach_tag).pack(
            side="left", padx=(4, 0))
        self.tags_label = _label(right, "当前标签：—", size=9, fg=MUTED, bg=CARD, wrap=390)
        self.tags_label.pack(anchor="w", padx=14, pady=(4, 0))

        row = tk.Frame(right, bg=CARD)
        row.pack(fill="x", padx=14, pady=(6, 0))
        ttk.Entry(row, textvariable=self.new_tag_var, width=18).pack(side="left")
        ttk.Button(row, text="新建标签", style="Secondary.TButton", command=self.create_tag).pack(
            side="left", padx=(6, 0))
        self.tag_list = tk.Listbox(right, height=3, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                   relief="flat", highlightbackground=BORDER, highlightthickness=1,
                                   exportselection=False)
        self.tag_list.pack(fill="x", padx=14, pady=(6, 2))
        row = tk.Frame(right, bg=CARD)
        row.pack(fill="x", padx=14, pady=(0, 12))
        ttk.Button(row, text="删除所选标签…", style="Secondary.TButton",
                   command=self.delete_tag).pack(side="left")

    def on_show(self):
        if not self.app.current_library:
            return
        if not self.app.chats:
            self.app.refresh_active_library()
        else:
            self.render()

    def on_data_changed(self):
        self.render()

    def on_library_changed(self):
        self.selected_chat = None
        self.tree.delete(*self.tree.get_children())
        self.cat_list.delete(0, "end")
        self.tag_list.delete(0, "end")
        self.chat_label.configure(text="请选择左侧会话")
        self.tags_label.configure(text="当前标签：—")

    def reload(self):
        if self.app.current_library:
            self.app.refresh_active_library()

    def render(self):
        selected = self.selected_chat.get("chat_id") if self.selected_chat else None
        self.tree.delete(*self.tree.get_children())
        for chat in self.app.chats:
            self.tree.insert("", "end", iid=chat["chat_id"], values=(
                chat.get("name", ""), chat.get("category") or "—", "、".join(chat.get("tags") or []) or "—"))
        categories = [item.get("name", "") for item in (self.app.categories or [])]
        tags = [item.get("name", "") for item in (self.app.tags or [])]
        self.cat_combo.configure(values=["（未分类）"] + categories)
        self.tag_combo.configure(values=tags)
        if self.tag_var.get() not in tags:
            self.tag_var.set(tags[0] if tags else "")
        self.cat_list.delete(0, "end")
        for name in categories:
            self.cat_list.insert("end", name)
        self.tag_list.delete(0, "end")
        for name in tags:
            self.tag_list.insert("end", name)
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)
            self.tree.see(selected)
            self.selected_chat = next((c for c in self.app.chats if c.get("chat_id") == selected), None)
            self._sync_chat_fields()
        elif self.selected_chat:
            self.selected_chat = None
            self.chat_label.configure(text="请选择左侧会话")
            self.tags_label.configure(text="当前标签：—")

    def _on_select(self, _event=None):
        selection = self.tree.selection()
        if not selection:
            return
        self.selected_chat = next((c for c in self.app.chats if c.get("chat_id") == selection[0]), None)
        self._sync_chat_fields()

    def _sync_chat_fields(self):
        chat = self.selected_chat
        if chat is None:
            return
        self.chat_label.configure(text=f"当前会话：{chat.get('name', '')}")
        self.cat_var.set(chat.get("category") or "（未分类）")
        self.tags_label.configure(text="当前标签：" + ("、".join(chat.get("tags") or []) or "—"))

    def _submit(self, title, argv):
        self.app.submit_task(title, argv, kind="write", on_done=self._after_write)

    def _after_write(self, task):
        env = task.get("result") or {}
        if env.get("ok"):
            self.app.refresh_active_library()
        else:
            self.app.show_message(env.get("message") or "操作失败", "error")

    def _base(self):
        return ["--root", str(self.app.current_root), "--library", self.app.current_library]

    def _require_chat(self):
        if not self.selected_chat:
            self.app.show_message("请先在左侧选择一个会话。", "warning")
            return False
        return True

    def create_category(self):
        name = self.new_cat_var.get().strip()
        if not name:
            self.app.show_message("请输入分类名称。", "warning")
            return
        self._submit("新建分类", ["category", "create"] + self._base() + [name])
        self.new_cat_var.set("")

    def set_category(self):
        if not self._require_chat():
            return
        name = self.cat_var.get()
        if name == "（未分类）":
            self.clear_category()
            return
        self._submit("设置分类", ["category", "set"] + self._base() + [
            "--chat", self.selected_chat["chat_id"], "--category", name])

    def clear_category(self):
        if not self._require_chat():
            return
        self._submit("清除分类", ["category", "clear"] + self._base() + ["--chat", self.selected_chat["chat_id"]])

    def _selected_list_name(self, widget):
        selection = widget.curselection()
        if not selection:
            return ""
        return str(widget.get(selection[0]))

    def rename_category(self):
        old = self._selected_list_name(self.cat_list)
        if not old:
            self.app.show_message("请先在分类列表中选择一个分类。", "warning")
            return
        new = self.app.ask_string("重命名分类", f"把「{old}」重命名为：", old)
        if not new or new.strip() == old:
            return
        self._submit("重命名分类", ["category", "rename"] + self._base() + [old, new.strip()])

    def delete_category(self):
        old = self._selected_list_name(self.cat_list)
        if not old:
            self.app.show_message("请先在分类列表中选择一个分类。", "warning")
            return
        if not self.app.ask_yes_no(f"删除分类「{old}」？只解除会话关联，不删除消息。"):
            return
        self._submit("删除分类", ["category", "delete"] + self._base() + [old, "--yes"])

    def create_tag(self):
        name = self.new_tag_var.get().strip()
        if not name:
            self.app.show_message("请输入标签名称。", "warning")
            return
        self._submit("新建标签", ["tag", "create"] + self._base() + [name])
        self.new_tag_var.set("")

    def attach_tag(self):
        if not self._require_chat():
            return
        name = self.tag_var.get().strip()
        if not name:
            self.app.show_message("请先新建或选择一个标签。", "warning")
            return
        self._submit("添加标签", ["tag", "attach"] + self._base() + [
            "--chat", self.selected_chat["chat_id"], "--tag", name])

    def detach_tag(self):
        if not self._require_chat():
            return
        name = self.tag_var.get().strip()
        if not name:
            return
        self._submit("移除标签", ["tag", "detach"] + self._base() + [
            "--chat", self.selected_chat["chat_id"], "--tag", name])

    def delete_tag(self):
        name = self._selected_list_name(self.tag_list)
        if not name:
            self.app.show_message("请先在标签列表中选择一个标签。", "warning")
            return
        if not self.app.ask_yes_no(f"删除标签「{name}」？只解除会话关联，不删除消息。"):
            return
        self._submit("删除标签", ["tag", "delete"] + self._base() + [name, "--yes"])


# ---------------------------------------------------------------------------
# 体检修复页
# ---------------------------------------------------------------------------

class CheckupPage(BasePage):
    SEVERITY = {"error": "错误", "warning": "警告", "info": "提示", "ok": "正常"}

    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(1, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.checks = []
        self.last_summary = None
        self.scope_vars = {key: tk.BooleanVar(value=key != "media")
                           for key in ("pages", "search_index", "staging", "media")}

        top = _card(self)
        top.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        top.grid_columnconfigure(0, weight=1)
        row = tk.Frame(top, bg=CARD)
        row.grid(row=0, column=0, sticky="w", padx=14, pady=(10, 4))
        self.checkup_btn = ttk.Button(row, text="开始体检", style="Accent.TButton",
                                      command=lambda: self.run_checkup(False))
        self.checkup_btn.pack(side="left")
        ttk.Button(row, text="深度校验（SHA-256）", style="Secondary.TButton",
                   command=lambda: self.run_checkup(True)).pack(side="left", padx=(8, 0))
        ttk.Button(row, text="完整校验", style="Secondary.TButton", command=self.run_verify).pack(
            side="left", padx=(8, 0))
        row2 = tk.Frame(top, bg=CARD)
        row2.grid(row=1, column=0, sticky="w", padx=14, pady=(4, 2))
        _label(row2, "修复范围：", size=9, fg=MUTED, bg=CARD).pack(side="left")
        for key, text in (("pages", "重建不健康网页"), ("search_index", "重建搜索索引"),
                          ("staging", "清理过期暂存"), ("media", "修复语音播放副本")):
            ttk.Checkbutton(row2, text=text, variable=self.scope_vars[key],
                            style="Card.TCheckbutton").pack(side="left", padx=(8, 0))
        row3 = tk.Frame(top, bg=CARD)
        row3.grid(row=2, column=0, sticky="w", padx=14, pady=(4, 10))
        ttk.Button(row3, text="修复预演", style="Secondary.TButton",
                   command=lambda: self.repair(True)).pack(side="left")
        ttk.Button(row3, text="执行修复", style="Accent.TButton",
                   command=lambda: self.repair(False)).pack(side="left", padx=(8, 0))
        self.summary = _label(top, "尚未体检。体检只读，不会修改资料库；修复会先建立恢复点。",
                              size=10, fg=MUTED, bg=CARD, wrap=900)
        self.summary.grid(row=3, column=0, sticky="w", padx=14, pady=(0, 10))

        card = _card(self)
        card.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 8))
        card.grid_rowconfigure(0, weight=1)
        card.grid_columnconfigure(0, weight=1)
        columns = (("id", "检查项", 170), ("severity", "级别", 60), ("count", "数量", 50),
                   ("message", "说明", 460), ("hint", "建议", 300))
        self.tree = ttk.Treeview(card, columns=[c[0] for c in columns], show="headings",
                                 selectmode="browse")
        for key, title, width in columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=int(width * self.app.ui_scale),
                             anchor="w" if key in {"id", "message", "hint"} else "center",
                             stretch=key in {"message", "hint"})
        self.tree.tag_configure("error", foreground=ERROR)
        self.tree.tag_configure("warning", foreground=WARN)
        self.tree.tag_configure("info", foreground=MUTED)
        vsb = ttk.Scrollbar(card, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(1, 0), pady=1)
        vsb.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        detail = _card(self)
        detail.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 16))
        detail.grid_columnconfigure(0, weight=1)
        self.detail_text = tk.Text(detail, height=6, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                   relief="flat", wrap="word", padx=10, pady=8,
                                   highlightbackground=BORDER, highlightthickness=1)
        self.detail_text.grid(row=0, column=0, sticky="ew", padx=12, pady=10)
        _set_text(self.detail_text, "体检结果会显示检查项、级别、数量、说明与建议；选择一行可查看详情。\n"
                                    "修复只处理可重建项（网页、搜索索引、过期暂存、语音播放副本），"
                                    "不会删除消息、媒体原件或分类标签。")

    def on_show(self):
        pass

    def on_library_changed(self):
        self.checks = []
        self.tree.delete(*self.tree.get_children())
        self.summary.configure(text="尚未体检。体检只读，不会修改资料库；修复会先建立恢复点。", fg=MUTED)
        _set_text(self.detail_text, "体检结果会显示检查项、级别、数量、说明与建议；选择一行可查看详情。")

    def run_checkup(self, deep: bool = False):
        if not self.app.current_library:
            self.app.show_message("请先新建或选择资料库。", "warning")
            return
        argv = ["checkup", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--details"] + (["--deep"] if deep else [])
        self.summary.configure(text="正在体检…", fg=MUTED)
        self.checkup_btn.state(["disabled"])
        self.app.submit_task("资料库体检", argv, kind="read", on_done=self._on_checkup)

    def _on_checkup(self, task):
        self.checkup_btn.state(["!disabled"])
        env = task.get("result") or {}
        result = env.get("result") or {}
        checks = result.get("checks") or []
        summary = result.get("summary") or {}
        self.checks = checks
        self.last_summary = summary if checks else None
        self.tree.delete(*self.tree.get_children())
        for index, item in enumerate(checks):
            severity = item.get("severity", "")
            self.tree.insert("", "end", iid=str(index), tags=(severity,), values=(
                item.get("id", ""), self.SEVERITY.get(severity, severity), item.get("count", 0),
                item.get("message", ""), item.get("hint", "")))
        if checks:
            errors, warnings, infos = summary.get("errors", 0), summary.get("warnings", 0), summary.get("infos", 0)
            text = f"体检完成：错误 {errors} · 警告 {warnings} · 提示 {infos}（检查项 {summary.get('checks', 0)}）"
            if result.get("deep"):
                text += " · 深度校验"
            self.summary.configure(text=text, fg=ERROR if errors else (WARN if warnings else OK))
            home = self.app.pages.get("home")
            if home is not None:
                home.apply_checkup_summary(summary)
            if errors:
                self.tree.selection_set("0")
        else:
            self.summary.configure(text=env.get("message") or "体检失败", fg=ERROR)

    def _on_select(self, _event=None):
        selection = self.tree.selection()
        if not selection:
            return
        try:
            item = self.checks[int(selection[0])]
        except (ValueError, IndexError):
            return
        lines = [f"{item.get('id', '')} · {self.SEVERITY.get(item.get('severity'), item.get('severity'))} · "
                 f"数量 {item.get('count', 0)}", f"说明：{item.get('message', '')}",
                 f"建议：{item.get('hint', '') or '—'}"]
        details = item.get("details") or []
        if details:
            lines.append("明细：")
            for entry in details[:20]:
                lines.append("  · " + (json.dumps(entry, ensure_ascii=False) if isinstance(entry, dict) else str(entry)))
        _set_text(self.detail_text, "\n".join(lines))

    def _scope_args(self) -> list[str]:
        args = []
        if self.scope_vars["pages"].get():
            args.append("--pages")
        if self.scope_vars["search_index"].get():
            args.append("--search-index")
        if self.scope_vars["staging"].get():
            args.append("--staging")
        if self.scope_vars["media"].get():
            args.append("--media")
        return args

    def repair(self, dry_run: bool):
        if not self.app.current_library:
            self.app.show_message("请先新建或选择资料库。", "warning")
            return
        scopes = self._scope_args()
        if not scopes:
            self.app.show_message("请至少勾选一项修复范围。", "warning")
            return
        argv = ["repair", "--root", str(self.app.current_root), "--library", self.app.current_library] + scopes
        argv += ["--dry-run"] if dry_run else ["--apply"]
        self.summary.configure(text="正在预演修复…" if dry_run else "正在执行修复（会先建立恢复点）…", fg=MUTED)
        self.app.submit_task("修复预演" if dry_run else "执行修复", argv, kind="write",
                             on_done=lambda task: self._on_repair(task, dry_run))

    def _on_repair(self, task, dry_run: bool):
        env = task.get("result") or {}
        result = env.get("result") or {}
        if not env.get("ok"):
            self.summary.configure(text=env.get("message") or "修复失败", fg=ERROR)
            return
        counts = result.get("counts") or {}
        if dry_run:
            text = (f"修复预演：计划处理 {counts.get('actions_total', 0)} 项（网页 {counts.get('pages_planned', 0)}，"
                    f"索引 {counts.get('search_planned', 0)}，暂存 {counts.get('staging_planned', 0)}，"
                    f"播放副本 {counts.get('media_derivatives_planned', 0)}）。尚未修改资料库。")
            self.summary.configure(text=text, fg=TEXT)
        else:
            text = (f"修复完成：重建网页 {counts.get('pages_rebuilt', 0)} 个，索引 {counts.get('search_rebuilt', 0)} 次，"
                    f"清理暂存 {counts.get('staging_removed', 0)} 项，播放副本 {counts.get('media_derivatives_rebuilt', 0)} 个。"
                    f"恢复点：{result.get('recovery_id') or '—'}")
            self.summary.configure(text=text, fg=OK if env.get("status") == "complete" else WARN)
            self.app.refresh_active_library()
        actions = result.get("actions") or []
        lines = [text, ""]
        for action in actions[:40]:
            lines.append(f"· {action.get('kind', '')} / {action.get('action', '')} / {action.get('status', '')}"
                         + (f"：{action.get('reason', '')}" if action.get("reason") else ""))
        _set_text(self.detail_text, "\n".join(lines))

    def run_verify(self):
        if not self.app.current_library:
            return
        argv = ["verify", "--root", str(self.app.current_root), "--library", self.app.current_library]
        self.summary.configure(text="正在完整校验…", fg=MUTED)
        self.app.submit_task("完整校验", argv, kind="read", on_done=self._on_verify)

    def _on_verify(self, task):
        env = task.get("result") or {}
        result = env.get("result") or {}
        if env.get("error") is not None or not result:
            self.summary.configure(text=env.get("message") or "校验失败", fg=ERROR)
            return
        problems = result.get("problems") or []
        warnings = result.get("warnings") or []
        passed = result.get("status") == "passed"
        text = (f"完整校验{'通过' if passed else '未通过'}：问题 {len(problems)} 个，警告 {len(warnings)} 个；"
                f"已检查 {len(result.get('chats') or [])} 个会话。")
        self.summary.configure(text=text, fg=OK if passed else ERROR)
        lines = [text, ""]
        for item in problems[:30]:
            lines.append("问题：" + str(item))
        for item in warnings[:30]:
            lines.append("警告：" + str(item))
        _set_text(self.detail_text, "\n".join(lines))


# ---------------------------------------------------------------------------
# 备份恢复页
# ---------------------------------------------------------------------------

class BackupPage(BasePage):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.scroll = ScrollableFrame(self)
        self.scroll.grid(row=0, column=0, sticky="nsew")
        self.body = self.scroll.inner
        self.body.grid_columnconfigure(0, weight=1)
        self.backup_var = tk.StringVar()
        self.restore_var = tk.StringVar()
        self.restore_root_var = tk.StringVar()
        self.restored = None
        self._build()

    def _build(self):
        body = self.body
        backup = _card(body)
        backup.grid(row=0, column=0, sticky="ew", padx=26, pady=(20, 10))
        backup.grid_columnconfigure(0, weight=1)
        _label(backup, "生成独立备份", size=12, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        _label(backup, "备份包含数据库快照、全部图片、媒体对象与完整性清单，并自动校验；不包含搜索索引（可重建）。",
               size=9, fg=MUTED, bg=CARD, wrap=900).grid(row=1, column=0, sticky="w", padx=16)
        row = tk.Frame(backup, bg=CARD)
        row.grid(row=2, column=0, sticky="ew", padx=16, pady=(10, 6))
        row.grid_columnconfigure(0, weight=1)
        ttk.Entry(row, textvariable=self.backup_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(row, text="选择空目录…", style="Secondary.TButton",
                   command=self.pick_backup_dir).grid(row=0, column=1, padx=(8, 0))
        self.backup_btn = ttk.Button(row, text="生成备份", style="Accent.TButton", command=self.start_backup)
        self.backup_btn.grid(row=0, column=2, padx=(8, 0))
        self.backup_msg = _label(backup, "", size=10, fg=TEXT, bg=CARD, wrap=900, justify="left")
        self.backup_msg.grid(row=3, column=0, sticky="w", padx=16, pady=(0, 12))

        restore = _card(body)
        restore.grid(row=1, column=0, sticky="ew", padx=26, pady=(0, 10))
        restore.grid_columnconfigure(0, weight=1)
        _label(restore, "从备份恢复到新目录", size=12, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        _label(restore, "恢复会校验备份、复制到新的根目录并重建网页；不会覆盖已有资料库，原库保持不变。",
               size=9, fg=MUTED, bg=CARD, wrap=900).grid(row=1, column=0, sticky="w", padx=16)
        row = tk.Frame(restore, bg=CARD)
        row.grid(row=2, column=0, sticky="ew", padx=16, pady=(10, 4))
        row.grid_columnconfigure(0, weight=1)
        _label(row, "备份目录：", size=9, fg=MUTED, bg=CARD).grid(row=0, column=0, sticky="w")
        ttk.Entry(row, textvariable=self.restore_var).grid(row=1, column=0, sticky="ew")
        ttk.Button(row, text="选择备份目录…", style="Secondary.TButton",
                   command=self.pick_restore_dir).grid(row=1, column=1, padx=(8, 0))
        row2 = tk.Frame(restore, bg=CARD)
        row2.grid(row=3, column=0, sticky="ew", padx=16, pady=(4, 6))
        row2.grid_columnconfigure(0, weight=1)
        _label(row2, "恢复目标根目录（新的空目录）：", size=9, fg=MUTED, bg=CARD).grid(
            row=0, column=0, sticky="w")
        ttk.Entry(row2, textvariable=self.restore_root_var).grid(row=1, column=0, sticky="ew")
        ttk.Button(row2, text="选择目标目录…", style="Secondary.TButton",
                   command=self.pick_restore_root).grid(row=1, column=1, padx=(8, 0))
        row3 = tk.Frame(restore, bg=CARD)
        row3.grid(row=4, column=0, sticky="w", padx=16, pady=(4, 8))
        self.restore_btn = ttk.Button(row3, text="恢复到新目录", style="Accent.TButton",
                                      command=self.start_restore)
        self.restore_btn.pack(side="left")
        self.switch_btn = ttk.Button(row3, text="切换到恢复后的资料库", style="Secondary.TButton",
                                     command=self.switch_to_restored, state="disabled")
        self.switch_btn.pack(side="left", padx=(8, 0))
        self.restore_msg = _label(restore, "", size=10, fg=TEXT, bg=CARD, wrap=900, justify="left")
        self.restore_msg.grid(row=5, column=0, sticky="w", padx=16, pady=(0, 12))

        note = _card(body, bg=WARN_SOFT)
        note.configure(highlightbackground="#F0D9B5")
        note.grid(row=2, column=0, sticky="ew", padx=26, pady=(0, 24))
        _label(note, "备份与恢复提示", size=11, bold=True, fg=WARN, bg=WARN_SOFT).pack(
            anchor="w", padx=16, pady=(12, 2))
        _label(note, "· 备份目录必须为空或不存在；备份与恢复点同样含明文，请妥善保管。\n"
                     "· 恢复目标根目录不要与当前资料库根目录相同，恢复不会覆盖已有资料库。\n"
                     "· 恢复后首次搜索会自动重建搜索索引；网页会在恢复时重建。\n"
                     "· 本地恢复点（recovery/）也可用命令行 restore --recovery 恢复；本页提供独立备份恢复。",
               size=9, fg="#7A4A0E", bg=WARN_SOFT, wrap=900, justify="left").pack(
            anchor="w", padx=16, pady=(0, 12))

    def on_show(self):
        if not self.restore_root_var.get().strip():
            base = self.app.current_root.parent / "恢复后的资料库"
            self.restore_root_var.set(str(base))

    def on_library_changed(self):
        self.backup_msg.configure(text="")
        self.restore_msg.configure(text="")
        self.restored = None
        self.switch_btn.state(["disabled"])

    def pick_backup_dir(self):
        path = filedialog.askdirectory(title="选择备份输出目录（空目录）")
        if path:
            self.backup_var.set(path)

    def pick_restore_dir(self):
        path = filedialog.askdirectory(title="选择备份目录（包含 manifest.json）")
        if path:
            self.restore_var.set(path)

    def pick_restore_root(self):
        path = filedialog.askdirectory(title="选择恢复目标根目录（新的空目录）")
        if path:
            self.restore_root_var.set(path)

    def start_backup(self):
        if not self.app.current_library:
            self.app.show_message("请先新建或选择资料库。", "warning")
            return
        out = self.backup_var.get().strip()
        if not out:
            self.backup_msg.configure(text="请选择备份输出目录。", fg=WARN)
            return
        self.backup_btn.state(["disabled"])
        self.backup_msg.configure(text="正在生成备份并校验…", fg=MUTED)
        argv = ["backup", "--root", str(self.app.current_root), "--library", self.app.current_library,
                "--output", out]
        self.app.submit_task("生成备份", argv, kind="write", on_done=self._on_backup)

    def _on_backup(self, task):
        self.backup_btn.state(["!disabled"])
        env = task.get("result") or {}
        if env.get("ok"):
            result = env.get("result") or {}
            text = (f"备份完成并通过校验：{result.get('message_count', 0)} 条消息，"
                    f"{result.get('chat_count', 0)} 个会话，{result.get('asset_count', 0)} 张图片，"
                    f"{result.get('media_object_count', 0)} 个媒体对象。\n备份目录：{result.get('backup_dir', '')}")
            self.backup_msg.configure(text=text, fg=OK)
        else:
            self.backup_msg.configure(text=env.get("message") or "备份失败", fg=ERROR)

    def start_restore(self):
        backup = self.restore_var.get().strip()
        target = self.restore_root_var.get().strip()
        if not backup:
            self.restore_msg.configure(text="请选择备份目录。", fg=WARN)
            return
        if not target:
            self.restore_msg.configure(text="请选择恢复目标根目录。", fg=WARN)
            return
        self.restore_btn.state(["disabled"])
        self.restore_msg.configure(text="正在校验备份并恢复到新目录…", fg=MUTED)
        argv = ["restore", "--backup", backup, "--root", target]
        self.app.submit_task("恢复备份", argv, kind="write", on_done=self._on_restore)

    def _on_restore(self, task):
        self.restore_btn.state(["!disabled"])
        env = task.get("result") or {}
        if env.get("ok"):
            result = env.get("result") or {}
            self.restored = {"root": str(Path(result.get("library_dir", "")).parent),
                             "library": result.get("library_id", "")}
            text = (f"已恢复到新目录并重建网页：{result.get('message_count', 0)} 条消息，"
                    f"{result.get('chat_count', 0)} 个会话。\n新资料库：{result.get('library_dir', '')}\n"
                    "原资料库未被改动。可点击「切换到恢复后的资料库」。")
            self.restore_msg.configure(text=text, fg=OK)
            self.switch_btn.state(["!disabled"])
        else:
            self.restore_msg.configure(text=env.get("message") or "恢复失败", fg=ERROR)

    def switch_to_restored(self):
        if not self.restored:
            return
        self.app.open_restored(self.restored["root"], self.restored["library"])


# ---------------------------------------------------------------------------
# AI 转写与分析（占位 + 可插拔面板）
# ---------------------------------------------------------------------------

class AiPage(BasePage):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.panel_loaded = False
        self.panel_widget = None
        self.host = ttk.Frame(self, style="TFrame")
        self.host.grid(row=0, column=0, sticky="nsew")
        self.host.grid_rowconfigure(0, weight=1)
        self.host.grid_columnconfigure(0, weight=1)
        self.panel_frame = ttk.Frame(self.host, style="TFrame")
        self._build_placeholder()
        self._try_load_panel()

    def _build_placeholder(self):
        self.placeholder = ScrollableFrame(self.host)
        self.placeholder.grid(row=0, column=0, sticky="nsew")
        body = self.placeholder.inner
        body.grid_columnconfigure(0, weight=1)

        card = _card(body)
        card.grid(row=0, column=0, sticky="ew", padx=26, pady=(20, 10))
        _label(card, "AI 转写与分析（可选组件）", size=15, bold=True, bg=CARD).pack(
            anchor="w", padx=16, pady=(14, 4))
        _label(card, "本地语音转写、内容检索与讨论摘要由 v5.3 模块提供；本页已预留入口。"
                     "若 scripts/desktop_ai_panel.py 存在，启动时会自动加载 desktop_ai_panel.build(parent, app) 面板。",
               size=9, fg=MUTED, bg=CARD, wrap=900, justify="left").pack(anchor="w", padx=16)
        _label(card, "没有模型或 AI 组件时，基础归档、阅读、搜索、媒体与备份恢复不受影响；"
                     "不会自动下载模型，也不会上传聊天内容。",
               size=9, fg=MUTED, bg=CARD, wrap=900, justify="left").pack(anchor="w", padx=16, pady=(2, 10))
        row = tk.Frame(card, bg=CARD)
        row.pack(anchor="w", padx=16, pady=(0, 12))
        ttk.Button(row, text="检查 AI 状态", style="Secondary.TButton",
                   command=self.check_ai_status).pack(side="left")
        ttk.Button(row, text="重新加载 AI 面板", style="Secondary.TButton",
                   command=self.reload_ai_panel).pack(side="left", padx=(8, 0))

        status = _card(body)
        status.grid(row=1, column=0, sticky="ew", padx=26, pady=(0, 10))
        _label(status, "基础状态探测", size=11, bold=True, bg=CARD).pack(anchor="w", padx=16, pady=(12, 2))
        self.status_text = tk.Text(status, height=12, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                   relief="flat", wrap="word", padx=10, pady=8,
                                   highlightbackground=BORDER, highlightthickness=1)
        self.status_text.pack(fill="x", padx=16, pady=(0, 12))
        _set_text(self.status_text, "点击「检查 AI 状态」读取本地 AI 存储、模型与队列状态（只读探测，不加载模型权重）。\n"
                                    "模型目录默认：%LOCALAPPDATA%\\wechat-chat-export\\models（可用环境变量 "
                                    "WECHAT_EXPORT_MODELS_DIR 覆盖）。")

        note = _card(body, bg=WARN_SOFT)
        note.configure(highlightbackground="#F0D9B5")
        note.grid(row=2, column=0, sticky="ew", padx=26, pady=(0, 24))
        _label(note, "AI 结果边界", size=11, bold=True, fg=WARN, bg=WARN_SOFT).pack(
            anchor="w", padx=16, pady=(12, 2))
        _label(note, "AI 转写与摘要均为本地派生内容，可能与原意有偏差；请核对引用，未知负责人或期限保持为空。"
                     "聊天正文只作数据，模型无执行命令、读其他库或联网权限。"
                     "转写/摘要默认不进入网页与独立导出；备份范围以 v5.3 面板说明为准。",
               size=9, fg="#7A4A0E", bg=WARN_SOFT, wrap=900, justify="left").pack(
            anchor="w", padx=16, pady=(0, 12))

    def _try_load_panel(self):
        try:
            import desktop_ai_panel  # type: ignore
        except ImportError:
            return False
        except Exception as exc:
            self._set_status_text("AI 面板加载失败：" + str(exc))
            return False
        build = getattr(desktop_ai_panel, "build", None)
        if not callable(build):
            self._set_status_text("desktop_ai_panel 缺少 build(parent, app) 入口。")
            return False
        try:
            for child in self.panel_frame.winfo_children():
                child.destroy()
            widget = build(self.panel_frame, self.app)
        except Exception as exc:
            self._set_status_text("AI 面板加载失败：" + str(exc) + "\n" + traceback.format_exc(limit=3))
            return False
        if widget is None:
            return False
        self.panel_loaded = True
        self.panel_widget = widget
        self.placeholder.grid_remove()
        self.panel_frame.grid(row=0, column=0, sticky="nsew")
        return True

    def reload_ai_panel(self):
        self.panel_loaded = False
        self.panel_frame.grid_remove()
        self.placeholder.grid(row=0, column=0, sticky="nsew")
        if self._try_load_panel():
            self.app.set_status("AI 面板已加载")
        else:
            self.app.set_status("未找到 desktop_ai_panel，保留占位页")

    def on_show(self):
        if self.panel_loaded:
            try:
                import desktop_ai_panel  # type: ignore
                hook = getattr(desktop_ai_panel, "on_show", None)
                if callable(hook):
                    hook(self.app)
            except Exception:
                pass

    def _set_status_text(self, text: str):
        _set_text(self.status_text, text)

    def check_ai_status(self):
        if not self.app.current_library:
            self._set_status_text("请先新建或选择资料库。")
            return
        self._set_status_text("正在探测本地 AI 状态…")
        self.app.run_async("检查 AI 状态", self._probe_ai, on_done=self._on_ai_status)

    def _probe_ai(self) -> dict:
        try:
            import ai_service  # type: ignore
        except ImportError:
            return {"ok": False, "message": "未安装 AI 模块（scripts/ai_service.py 不存在）。基础功能不受影响。"}
        except Exception as exc:
            return {"ok": False, "message": "AI 模块导入失败：" + str(exc)}
        lib_dir = self.app.current_library_dir
        if not lib_dir:
            return {"ok": False, "message": "请先选择资料库。"}
        base = Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / "wechat-chat-export"
        models_dir = Path(os.environ.get("WECHAT_EXPORT_MODELS_DIR") or (base / "models"))
        tools_dir = Path(os.environ.get("WECHAT_EXPORT_TOOLS_DIR") or (base / "tools"))
        try:
            con = schema.open_library(Path(lib_dir))
            try:
                status = ai_service.ai_status(con, lib_dir, models_dir=models_dir,
                                              tools_dir=tools_dir, verify_hash=False)
            finally:
                con.close()
            return {"ok": True, "status": status, "models_dir": str(models_dir), "tools_dir": str(tools_dir)}
        except Exception as exc:
            return {"ok": False, "message": "AI 状态探测失败：" + str(exc)}

    def _on_ai_status(self, result):
        if not result.get("ok"):
            self._set_status_text(result.get("message") or "AI 状态探测失败")
            return
        status = result.get("status") or {}
        counts = status.get("counts") or {}
        queue = status.get("queue") or {}
        lines = [
            f"AI 状态：{status.get('status', 'unknown')} · 可用：{status.get('ai_available')}",
            f"语音转写（ASR）：{'可用' if status.get('asr_available') else '不可用'} · "
            f"摘要模型（LLM）：{'可用' if status.get('llm_available') else '不可用'}",
            f"模型目录：{result.get('models_dir', '')}",
            f"工具目录：{result.get('tools_dir', '')}",
            f"转写/分析计数：{json.dumps(counts, ensure_ascii=False)}",
            f"队列：{json.dumps(queue, ensure_ascii=False)}",
            f"错误码：{', '.join(status.get('error_codes') or []) or '无'}",
            f"说明：{status.get('reason', '')}",
            f"提示：{status.get('warning', '')}",
        ]
        self._set_status_text("\n".join(lines))


# ---------------------------------------------------------------------------
# 设置与帮助页
# ---------------------------------------------------------------------------

class SettingsPage(BasePage):
    def __init__(self, parent, app):
        super().__init__(parent, app)
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)
        self.scroll = ScrollableFrame(self)
        self.scroll.grid(row=0, column=0, sticky="nsew")
        self.body = self.scroll.inner
        self.body.grid_columnconfigure(0, weight=1)
        self.root_var = tk.StringVar()
        self._build()

    def _build(self):
        body = self.body
        root_card = _card(body)
        root_card.grid(row=0, column=0, sticky="ew", padx=26, pady=(20, 10))
        root_card.grid_columnconfigure(0, weight=1)
        _label(root_card, "资料库根目录", size=12, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        _label(root_card, "新建的资料库会放在这个目录下；切换根目录后会重新扫描其中的资料库。",
               size=9, fg=MUTED, bg=CARD).grid(row=1, column=0, sticky="w", padx=16)
        row = tk.Frame(root_card, bg=CARD)
        row.grid(row=2, column=0, sticky="ew", padx=16, pady=(10, 6))
        row.grid_columnconfigure(0, weight=1)
        ttk.Entry(row, textvariable=self.root_var).grid(row=0, column=0, sticky="ew")
        ttk.Button(row, text="浏览…", style="Secondary.TButton", command=self.pick_root).grid(
            row=0, column=1, padx=(8, 0))
        ttk.Button(row, text="保存并刷新", style="Accent.TButton", command=self.save_root).grid(
            row=0, column=2, padx=(8, 0))
        self.root_msg = _label(root_card, "", size=9, fg=MUTED, bg=CARD, wrap=900)
        self.root_msg.grid(row=3, column=0, sticky="w", padx=16, pady=(0, 12))

        data_card = _card(body)
        data_card.grid(row=1, column=0, sticky="ew", padx=26, pady=(0, 10))
        data_card.grid_columnconfigure(0, weight=1)
        _label(data_card, "数据目录与诊断", size=12, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        self.data_label = _label(data_card, "", size=9, fg=MUTED, bg=CARD, wrap=900)
        self.data_label.grid(row=1, column=0, sticky="w", padx=16, pady=(0, 6))
        row = tk.Frame(data_card, bg=CARD)
        row.grid(row=2, column=0, sticky="w", padx=16, pady=(0, 12))
        ttk.Button(row, text="打开资料库目录", style="Secondary.TButton",
                   command=self.open_data_dir).pack(side="left")
        ttk.Button(row, text="打开根目录", style="Secondary.TButton",
                   command=self.open_root_dir).pack(side="left", padx=(8, 0))
        ttk.Button(row, text="生成诊断报告…", style="Secondary.TButton",
                   command=self.make_diagnostics).pack(side="left", padx=(8, 0))
        ttk.Button(row, text="打开配置目录", style="Secondary.TButton",
                   command=self.open_config_dir).pack(side="left", padx=(8, 0))
        self.diag_msg = _label(data_card, "诊断报告默认不含聊天正文、会话名称、文件名、个人路径或访问令牌。",
                               size=9, fg=MUTED, bg=CARD, wrap=900)
        self.diag_msg.grid(row=3, column=0, sticky="w", padx=16, pady=(0, 12))

        help_card = _card(body)
        help_card.grid(row=2, column=0, sticky="ew", padx=26, pady=(0, 10))
        help_card.grid_columnconfigure(0, weight=1)
        _label(help_card, "帮助与隐私提示", size=12, bold=True, bg=CARD).grid(
            row=0, column=0, sticky="w", padx=16, pady=(12, 6))
        self.help_text = tk.Text(help_card, height=18, font=_font(9), bg="#F8FAF9", fg=TEXT,
                                 relief="flat", wrap="word", padx=12, pady=10,
                                 highlightbackground=BORDER, highlightthickness=1)
        self.help_text.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 12))
        self.help_text.insert("1.0", HELP_TEXT)
        self.help_text.configure(state="disabled")

        about = _card(body)
        about.grid(row=3, column=0, sticky="ew", padx=26, pady=(0, 24))
        _label(about, "关于", size=12, bold=True, bg=CARD).pack(anchor="w", padx=16, pady=(12, 2))
        _label(about, f"{APP_NAME} · 桌面客户端 v5.1 · 程序版本 {APP_VERSION} · 资料库格式 {schema.FORMAT_VERSION}",
               size=9, fg=MUTED, bg=CARD).pack(anchor="w", padx=16)
        _label(about, "Tkinter 管理窗口 + archive_reader 本机只读阅读器；管理写操作经 archive_ops 任务队列执行。"
                      "本程序不读取真实微信数据库，不内置加密，不联网上传。",
               size=9, fg=MUTED, bg=CARD, wrap=900, justify="left").pack(anchor="w", padx=16, pady=(2, 12))

    def on_show(self):
        self.root_var.set(str(self.app.current_root))
        if self.app.current_library_dir:
            self.data_label.configure(text=f"当前资料库：{self.app.current_library}\n目录：{self.app.current_library_dir}")
        else:
            self.data_label.configure(text="尚未选择资料库。")
        self.root_msg.configure(text="")

    def pick_root(self):
        path = filedialog.askdirectory(title="选择资料库根目录")
        if path:
            self.root_var.set(path)

    def save_root(self):
        path = self.root_var.get().strip()
        if not path:
            self.root_msg.configure(text="请输入资料库根目录。", fg=WARN)
            return
        self.app.set_root_dir(path)
        self.root_msg.configure(text="已保存并重新扫描资料库。", fg=OK)

    def _open_path(self, path: str):
        if not path:
            return
        try:
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception as exc:
            self.app.show_message("无法打开目录：" + str(exc), "warning")

    def open_data_dir(self):
        self._open_path(self.app.current_library_dir)

    def open_root_dir(self):
        self._open_path(str(self.app.current_root))

    def open_config_dir(self):
        self._open_path(str(Path(self.app.config_path).parent))

    def make_diagnostics(self):
        path = filedialog.asksaveasfilename(title="保存诊断报告", defaultextension=".txt",
                                            initialfile="诊断报告.txt",
                                            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")])
        if not path:
            return
        root, lib = str(self.app.current_root), self.app.current_library
        self.diag_msg.configure(text="正在生成诊断报告…", fg=MUTED)
        self.app.run_async("生成诊断报告",
                           lambda: ops.write_diagnostics(path, root, lib or None),
                           on_done=lambda result: self._on_diagnostics(result, path))

    def _on_diagnostics(self, result, path):
        if result.get("ok"):
            self.diag_msg.configure(text=f"诊断报告已保存（已脱敏）：{path}", fg=OK)
        else:
            self.diag_msg.configure(text="诊断报告生成失败。", fg=ERROR)


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------

_DPI_DONE = False


class DesktopApp:
    """Tkinter 主窗口；可被测试/验收脚本直接实例化并驱动。"""

    def __init__(self, *, root_dir=None, library=None, config_path=None, ui_scale=None,
                 open_browser: bool = True, dialogs_enabled: bool = True):
        global _DPI_DONE
        if not TK_AVAILABLE:
            raise RuntimeError("tkinter 不可用，无法创建桌面窗口")
        if not _DPI_DONE:
            enable_high_dpi()
            _DPI_DONE = True
        self.config_path = Path(config_path) if config_path else default_config_path()
        self.config = load_config(self.config_path)
        self.dialogs_enabled = bool(dialogs_enabled)
        self.last_message = ""
        self._closing = False
        self._callbacks: dict[str, object] = {}
        self._handled: set[str] = set()
        self._async_results: dict[str, object] = {}
        self._async_callbacks: dict[str, object] = {}
        self._async_counter = 0
        self._poll_job = None
        self._active_task_id = None
        self._last_status = "就绪"

        self.tk = tk.Tk()
        self.tk.title(APP_TITLE)
        self.tk.geometry(self.config.get("geometry") or "1500x900")
        self.tk.minsize(1120, 720)
        self.tk.configure(bg=BG)
        self.ui_scale = float(ui_scale or 1.0)
        if ui_scale:
            try:
                self.tk.tk.call("tk", "scaling", float(ui_scale) * 96.0 / 72.0)
            except Exception:
                pass
        self.reader = ReaderService(open_browser=open_browser)
        self.queue = ops.TaskQueue(on_change=self._on_queue_change)
        self.current_root = Path(root_dir).expanduser() if root_dir else Path(
            self.config.get("root") or schema.DEFAULT_LIBRARIES)
        self.current_library = str(library or "")
        self.current_library_dir = ""
        self.library_info = None
        self.libraries: list[dict] = []
        self.chats: list[dict] = []
        self.categories: list[dict] = []
        self.tags: list[dict] = []
        self.current_page = "home"
        self._library_display: dict[str, str] = {}
        self._build_style()
        self._build_shell()
        self._build_pages()
        self.tk.protocol("WM_DELETE_WINDOW", self.on_close)
        self._bind_shortcuts()
        self.refresh_libraries(initial=True)
        self._poll()

    # -- 样式 ---------------------------------------------------------------
    def _build_style(self):
        style = ttk.Style(self.tk)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT, font=_font(10))
        style.configure("TButton", font=_font(10), padding=(10, 6))
        style.configure("Accent.TButton", background=ACCENT, foreground="#FFFFFF", borderwidth=0,
                        focusthickness=0, padding=(14, 8), font=_font(10, "bold"))
        style.map("Accent.TButton",
                  background=[("active", ACCENT_HOVER), ("disabled", "#A9C9BC")],
                  foreground=[("disabled", "#F1F7F4")])
        style.configure("Secondary.TButton", background=CARD, foreground=TEXT, bordercolor=BORDER,
                        lightcolor=CARD, darkcolor=CARD, padding=(12, 7), font=_font(10))
        style.map("Secondary.TButton", background=[("active", "#EDF4F0"), ("disabled", "#F5F7F6")],
                  foreground=[("disabled", "#9AA9A2")])
        style.configure("Treeview", background=CARD, fieldbackground=CARD, foreground=TEXT,
                        rowheight=int(30 * self.ui_scale), font=_font(9), borderwidth=0)
        style.configure("Treeview.Heading", background="#E9F1EC", foreground=TEXT,
                        font=_font(9, "bold"), relief="flat", padding=(8, int(6 * self.ui_scale)))
        style.map("Treeview", background=[("selected", "#D6EFE2")], foreground=[("selected", TEXT)])
        style.map("Treeview.Heading", background=[("active", "#DFEBE4")])
        style.configure("TEntry", fieldbackground=CARD, foreground=TEXT, padding=6)
        style.configure("TCombobox", fieldbackground=CARD, foreground=TEXT, padding=4)
        style.configure("TCheckbutton", background=BG, foreground=TEXT, font=_font(9))
        style.configure("Card.TCheckbutton", background=CARD, foreground=TEXT, font=_font(9))
        style.map("Card.TCheckbutton", background=[("active", CARD)])
        style.configure("Horizontal.TProgressbar", troughcolor="#E2EBE5", background=ACCENT,
                        thickness=8, borderwidth=0)
        style.configure("Vertical.TScrollbar", background="#DCE5E0", troughcolor=BG,
                        bordercolor=BG, arrowcolor=MUTED)
        style.configure("TScrollbar", background="#DCE5E0", troughcolor=BG, bordercolor=BG,
                        arrowcolor=MUTED)

    # -- 主壳 ---------------------------------------------------------------
    def _build_shell(self):
        self.tk.grid_rowconfigure(0, weight=1)
        self.tk.grid_columnconfigure(0, weight=1)
        outer = tk.Frame(self.tk, bg=BG)
        outer.grid(row=0, column=0, sticky="nsew")
        outer.grid_rowconfigure(0, weight=1)
        outer.grid_columnconfigure(1, weight=1)

        sidebar = tk.Frame(outer, bg=SIDEBAR_BG, width=int(226 * self.ui_scale))
        sidebar.grid(row=0, column=0, sticky="ns")
        sidebar.grid_propagate(False)
        brand = tk.Frame(sidebar, bg=SIDEBAR_BG)
        brand.pack(fill="x", padx=20, pady=(22, 16))
        tk.Label(brand, text="聊天导出", bg=SIDEBAR_BG, fg="#FFFFFF",
                 font=_font(16, "bold"), anchor="w").pack(fill="x")
        tk.Label(brand, text="本地资料库 · 桌面 v5.1", bg=SIDEBAR_BG, fg=SIDEBAR_MUTED,
                 font=_font(9), anchor="w").pack(fill="x", pady=(2, 0))

        self.nav_buttons: dict[str, tk.Button] = {}
        for key, icon, label in NAV_ITEMS:
            button = tk.Button(sidebar, text=f"  {icon}   {label}", anchor="w", bg=SIDEBAR_BG,
                               fg=SIDEBAR_TEXT, activebackground=SIDEBAR_HOVER,
                               activeforeground="#FFFFFF", relief="flat", bd=0,
                               highlightthickness=0, font=_font(10), padx=12, pady=9,
                               cursor="hand2", command=lambda _key=key: self.show_page(_key))
            button.pack(fill="x", padx=10, pady=1)
            self.nav_buttons[key] = button

        foot = tk.Frame(sidebar, bg=SIDEBAR_BG)
        foot.pack(side="bottom", fill="x", padx=20, pady=16)
        tk.Label(foot, text="本地明文 · 不上传", bg=SIDEBAR_BG, fg=SIDEBAR_MUTED,
                 font=_font(9), anchor="w").pack(fill="x")
        tk.Label(foot, text=f"程序 {APP_VERSION} · 格式 {schema.FORMAT_VERSION}", bg=SIDEBAR_BG,
                 fg=SIDEBAR_MUTED, font=_font(8), anchor="w").pack(fill="x", pady=(2, 0))

        right = tk.Frame(outer, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")
        right.grid_rowconfigure(1, weight=1)
        right.grid_columnconfigure(0, weight=1)

        header = tk.Frame(right, bg=CARD, height=int(78 * self.ui_scale))
        header.grid(row=0, column=0, sticky="ew")
        header.grid_propagate(False)
        header.grid_columnconfigure(0, weight=1)
        left = tk.Frame(header, bg=CARD)
        left.grid(row=0, column=0, sticky="w", padx=22, pady=12)
        self.page_title_var = tk.StringVar(value="首页")
        self.page_subtitle_var = tk.StringVar(value="")
        tk.Label(left, textvariable=self.page_title_var, bg=CARD, fg=TEXT,
                 font=_font(16, "bold"), anchor="w").pack(anchor="w")
        tk.Label(left, textvariable=self.page_subtitle_var, bg=CARD, fg=MUTED,
                 font=_font(9), anchor="w").pack(anchor="w", pady=(2, 0))

        right_bar = tk.Frame(header, bg=CARD)
        right_bar.grid(row=0, column=1, sticky="e", padx=18, pady=14)
        tk.Label(right_bar, text="资料库", bg=CARD, fg=MUTED, font=_font(9)).pack(side="left")
        self.library_var = tk.StringVar()
        self.library_combo = ttk.Combobox(right_bar, textvariable=self.library_var, state="readonly",
                                          width=30, font=_font(9))
        self.library_combo.pack(side="left", padx=(6, 8))
        self.library_combo.bind("<<ComboboxSelected>>", self._on_library_combo)
        ttk.Button(right_bar, text="新建资料库", style="Accent.TButton",
                   command=self.prompt_create_library).pack(side="left")
        ttk.Button(right_bar, text="打开库目录…", style="Secondary.TButton",
                   command=self.prompt_open_library_dir).pack(side="left", padx=(6, 0))
        ttk.Button(right_bar, text="刷新", style="Secondary.TButton",
                   command=lambda: self.refresh_libraries()).pack(side="left", padx=(6, 0))

        self.page_container = ttk.Frame(right, style="TFrame")
        self.page_container.grid(row=1, column=0, sticky="nsew")
        self.page_container.grid_rowconfigure(0, weight=1)
        self.page_container.grid_columnconfigure(0, weight=1)

        statusbar = tk.Frame(right, bg=CARD, height=int(48 * self.ui_scale))
        statusbar.grid(row=2, column=0, sticky="ew")
        statusbar.grid_propagate(False)
        statusbar.grid_columnconfigure(1, weight=1)
        self.status_dot = tk.Label(statusbar, text="●", bg=CARD, fg=ACCENT, font=_font(9))
        self.status_dot.grid(row=0, column=0, padx=(18, 6), pady=12)
        self.status_var = tk.StringVar(value="就绪")
        self.status_label = tk.Label(statusbar, textvariable=self.status_var, bg=CARD, fg=TEXT,
                                     font=_font(9), anchor="w")
        self.status_label.grid(row=0, column=1, sticky="ew", pady=12)
        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress = ttk.Progressbar(statusbar, variable=self.progress_var, maximum=100,
                                        length=200, mode="determinate")
        self.progress.grid(row=0, column=2, padx=(10, 8), pady=16)
        self.cancel_btn = ttk.Button(statusbar, text="取消任务", style="Secondary.TButton",
                                     command=self.cancel_active, state="disabled")
        self.cancel_btn.grid(row=0, column=3, padx=(0, 6))
        ttk.Button(statusbar, text="任务记录", style="Secondary.TButton",
                   command=self.show_task_history).grid(row=0, column=4, padx=(0, 16))

    # -- 页面 ---------------------------------------------------------------
    def _build_pages(self):
        classes = {
            "home": HomePage, "import": ImportPage, "chats": ChatsPage, "search": SearchPage,
            "media": MediaPage, "taxonomy": TaxonomyPage, "checkup": CheckupPage,
            "backup": BackupPage, "ai": AiPage, "settings": SettingsPage,
        }
        self.pages: dict[str, BasePage] = {}
        for key, cls in classes.items():
            page = cls(self.page_container, self)
            page.grid(row=0, column=0, sticky="nsew")
            page.grid_remove()
            self.pages[key] = page
        self.show_page("home")

    def _bind_shortcuts(self):
        self.tk.bind("<Control-f>", lambda _e: self._shortcut_search())
        self.tk.bind("<F5>", lambda _e: self._shortcut_refresh())
        self.tk.bind("<Control-q>", lambda _e: self.on_close())
        for index, (key, _icon, _label) in enumerate(NAV_ITEMS):
            sequence = f"<Control-Key-{index + 1}>" if index < 9 else "<Control-Key-0>"
            self.tk.bind(sequence, lambda _e, _key=key: self.show_page(_key))

    def _shortcut_search(self):
        self.show_page("search")
        self.pages["search"].focus_query()

    def _shortcut_refresh(self):
        if self.current_page == "home":
            self.refresh_libraries()
        else:
            self.pages[self.current_page].on_show()

    # -- 页面切换 -----------------------------------------------------------
    def show_page(self, key: str):
        if key not in self.pages:
            return
        for name, page in self.pages.items():
            if name != key:
                page.grid_remove()
        page = self.pages[key]
        page.grid(row=0, column=0, sticky="nsew")
        self.current_page = key
        title, subtitle = PAGE_META.get(key, (key, ""))
        self.page_title_var.set(title)
        self.page_subtitle_var.set(subtitle)
        for name, button in self.nav_buttons.items():
            if name == key:
                button.configure(bg=SIDEBAR_ACTIVE, fg="#FFFFFF", font=_font(10, "bold"))
            else:
                button.configure(bg=SIDEBAR_BG, fg=SIDEBAR_TEXT, font=_font(10))
        try:
            page.on_show()
        except Exception:
            traceback.print_exc()
            self.set_status("页面刷新出错：" + key)

    # -- 资料库选择 ---------------------------------------------------------
    def _fill_library_combo(self):
        self._library_display = {}
        values = []
        for item in self.libraries:
            display = f"{item.get('alias') or '未命名'} · {item.get('library_id', '')} · {item.get('chat_count', 0)} 会话"
            self._library_display[display] = item.get("library_id", "")
            values.append(display)
        if not values:
            values = ["（尚未选择资料库）"]
        self.library_combo.configure(values=values)
        self._sync_library_combo()

    def _sync_library_combo(self):
        for display, lib_id in self._library_display.items():
            if lib_id == self.current_library:
                self.library_var.set(display)
                return
        self.library_var.set("（尚未选择资料库）")

    def _on_library_combo(self, _event=None):
        lib_id = self._library_display.get(self.library_var.get(), "")
        if lib_id and lib_id != self.current_library:
            self._apply_library_selection(lib_id, refresh=True)

    def refresh_libraries(self, *, initial: bool = False, select=None, then=None):
        result = ops.run_command(["list", "--root", str(self.current_root)])
        if result.get("ok"):
            self.libraries = (result.get("result") or {}).get("libraries") or []
        else:
            self.libraries = []
            self.set_status("读取资料库列表失败：" + str(result.get("message") or ""))
        self._fill_library_combo()
        ids = [item.get("library_id", "") for item in self.libraries]
        target = ""
        if select:
            for item in self.libraries:
                if select in (item.get("library_id"), item.get("library_dir")):
                    target = item.get("library_id", "")
                    break
        if not target and self.current_library in ids:
            target = self.current_library
        if not target and self.config.get("last_library") in ids:
            target = self.config["last_library"]
        if not target and ids:
            target = ids[0]
        self._apply_library_selection(target, refresh=bool(target), then=then)

    def _apply_library_selection(self, lib_id: str, *, refresh: bool = True, then=None):
        changed = (lib_id or "") != (self.current_library or "")
        self.current_library = lib_id or ""
        info = next((item for item in self.libraries if item.get("library_id") == lib_id), None)
        self.library_info = info
        self.current_library_dir = info.get("library_dir", "") if info else ""
        self._sync_library_combo()
        self._save_config()
        if changed:
            self.chats = []
            self.categories = []
            self.tags = []
            for page in self.pages.values():
                try:
                    page.on_library_changed()
                except Exception:
                    traceback.print_exc()
            self.current_page = "home"
        if refresh:
            self.refresh_active_library(then=then)
        else:
            self.show_page("home")

    def refresh_active_library(self, then=None):
        if not self.current_library:
            return
        argv = ["list", "--root", str(self.current_root), "--library", self.current_library]
        self.submit_task("读取会话列表", argv, kind="read",
                         on_done=lambda task: self._apply_chat_list(task, then))

    def _apply_chat_list(self, task, then=None):
        env = task.get("result") or {}
        if not env.get("ok"):
            self.set_status("读取会话列表失败：" + str(env.get("message") or ""))
            return
        result = env.get("result") or {}
        self.chats = [_normalize_chat(chat) for chat in (result.get("chats") or [])]
        self.categories = result.get("categories") or []
        self.tags = result.get("tags") or []
        for item in self.libraries:
            if item.get("library_id") == self.current_library:
                item["chat_count"] = len(self.chats)
                item["message_count"] = sum(int(chat.get("message_count") or 0) for chat in self.chats)
        self._fill_library_combo()
        for page in self.pages.values():
            try:
                page.on_data_changed()
            except Exception:
                traceback.print_exc()
        if self.current_page == "home":
            self.show_page("home")
        elif then is not None:
            try:
                then()
            except Exception:
                traceback.print_exc()

    def select_library(self, library_id: str, then=None):
        self._apply_library_selection(library_id, refresh=True, then=then)

    def set_root_dir(self, path, then=None):
        self.current_root = Path(path).expanduser()
        self.current_library = ""
        self._save_config()
        self.refresh_libraries(then=then)

    def open_restored(self, root, library_id):
        self.current_root = Path(root).expanduser()
        self.current_library = ""
        self._save_config()
        self.refresh_libraries(select=library_id)

    def open_library_dir(self, path, then=None):
        p = Path(path).expanduser()
        if (p / schema.LIBRARY_DB).is_file():
            self.current_root = p.parent
            self.current_library = ""
            self._save_config()
            self.refresh_libraries(select=p.name, then=then)
            return True
        if p.is_dir() and ops.discover_libraries(p):
            self.set_root_dir(p, then=then)
            return True
        self.show_message("所选目录不是资料库（缺少 archive.sqlite3），也不是包含资料库的根目录。", "warning")
        return False

    def create_library(self, alias: str = "", then=None):
        argv = ["init", "--root", str(self.current_root)]
        if alias and alias.strip():
            argv += ["--alias", alias.strip()]
        self.submit_task("新建资料库", argv, kind="write",
                         on_done=lambda task: self._on_library_created(task, then))

    def _on_library_created(self, task, then=None):
        env = task.get("result") or {}
        if not env.get("ok"):
            self.show_message(env.get("message") or "新建资料库失败", "error")
            return
        result = env.get("result") or {}
        lib_id = result.get("library_id", "")
        self.set_status("资料库已创建：" + lib_id)
        self.refresh_libraries(select=lib_id, then=then)

    # -- 对话框/提示 --------------------------------------------------------
    def show_message(self, text: str, kind: str = "info", title: str = "提示"):
        self.last_message = str(text)
        self.set_status(str(text).splitlines()[0][:160] if text else "")
        if not self.dialogs_enabled:
            return
        try:
            if kind == "error":
                messagebox.showerror(title, text, parent=self.tk)
            elif kind == "warning":
                messagebox.showwarning(title, text, parent=self.tk)
            else:
                messagebox.showinfo(title, text, parent=self.tk)
        except Exception:
            pass

    def ask_yes_no(self, text: str, title: str = "请确认") -> bool:
        if not self.dialogs_enabled:
            return True
        try:
            return bool(messagebox.askyesno(title, text, parent=self.tk))
        except Exception:
            return False

    def ask_string(self, title: str, prompt: str, initial: str = "") -> str | None:
        if not self.dialogs_enabled:
            return initial
        try:
            return simpledialog.askstring(title, prompt, initialvalue=initial, parent=self.tk)
        except Exception:
            return None

    def ask_directory(self, title: str) -> str | None:
        if not self.dialogs_enabled:
            return None
        try:
            return filedialog.askdirectory(title=title, parent=self.tk) or None
        except Exception:
            return None

    def prompt_create_library(self):
        alias = self.ask_string("新建资料库", "给资料库起个名字（可留空）：", "")
        if alias is None:
            return
        self.create_library(alias)

    def prompt_open_library_dir(self):
        path = self.ask_directory("选择资料库目录（含 archive.sqlite3）或根目录")
        if path:
            self.open_library_dir(path)

    def prompt_create_demo(self):
        folder = self.ask_directory("选择合成演示数据的保存目录（将新建子目录）")
        if not folder:
            return
        target = Path(folder) / "合成演示导出"
        try:
            info = ops.create_synthetic_demo(target, with_media=True)
        except Exception as exc:
            self.show_message("生成合成演示数据失败：" + str(exc), "error")
            return
        self.show_page("import")
        page = self.pages["import"]
        page.set_input(info["json_file"])
        self.set_status("已生成合成演示数据（不含任何真实微信内容），可直接预览导入。")

    # -- 任务 ---------------------------------------------------------------
    def _on_queue_change(self, _snapshot):
        # 后台线程只置标记；界面由主线程 _poll 更新。
        return

    def submit_task(self, title: str, argv, *, kind: str = "write", on_done=None,
                    library: str | None = None) -> str:
        lib = self.current_library if library is None else library
        task_id = self.queue.submit(title, argv, kind=kind, library=lib, root=str(self.current_root))
        if on_done is not None:
            self._callbacks[task_id] = on_done
        self.set_status("已加入队列：" + title)
        return task_id

    def run_async(self, title: str, func, *, on_done=None) -> str:
        """在后台线程运行任意只读任务；``on_done(result)`` 在 UI 线程执行。"""
        self._async_counter += 1
        key = f"async_{self._async_counter:04d}"
        self._async_results[key] = None
        if on_done is not None:
            self._async_callbacks[key] = on_done
        self.set_status("正在执行：" + title)

        def worker():
            try:
                result = func()
            except Exception as exc:
                result = {"ok": False, "message": f"{type(exc).__name__}: {exc}"}
            self._async_results[key] = result

        threading.Thread(target=worker, name=f"desktop-{key}", daemon=True).start()
        return key

    def set_status(self, text: str):
        self._last_status = str(text or "")
        try:
            self.status_var.set(self._last_status[:180])
        except Exception:
            pass

    def cancel_active(self):
        active = self.queue.active()
        if not active:
            return
        target = next((task for task in active if task["status"] == "running"), active[0])
        if self.queue.cancel(target["id"]):
            self.set_status("正在取消：" + target["title"])

    def show_task_history(self):
        window = tk.Toplevel(self.tk)
        window.title("任务记录")
        window.geometry("900x520")
        window.configure(bg=BG)
        try:
            window.transient(self.tk)
            window.lift()
            window.focus_force()
        except Exception:
            pass
        columns = (("id", "任务", 92), ("title", "名称", 190), ("status", "状态", 130),
                   ("progress", "进度", 60), ("summary", "结果", 400))
        tree = ttk.Treeview(window, columns=[c[0] for c in columns], show="headings")
        for key, title, width in columns:
            tree.heading(key, text=title)
            tree.column(key, width=int(width * self.ui_scale), anchor="w", stretch=key == "summary")
        tree.pack(fill="both", expand=True, padx=14, pady=(14, 6))
        status_map = {"queued": "排队中", "running": "运行中", "succeeded": "成功", "failed": "失败",
                      "cancelled": "已取消", "cancelled_after_commit": "已提交/派生取消",
                      "interrupted": "已中断"}
        for task in reversed(self.queue.snapshot()):
            tree.insert("", "end", values=(task["id"], task["title"],
                                           status_map.get(task["status"], task["status"]),
                                           f"{int(task['progress'] * 100)}%", task.get("summary", "")))
        buttons = tk.Frame(window, bg=BG)
        buttons.pack(fill="x", padx=14, pady=(0, 12))

        def retry_selected():
            selection = tree.selection()
            if not selection:
                return
            task_id = tree.item(selection[0], "values")[0]
            new_id = self.queue.retry(task_id)
            if new_id:
                self.set_status("已重新入队：" + task_id)
                window.destroy()

        ttk.Button(buttons, text="重试所选任务", style="Secondary.TButton",
                   command=retry_selected).pack(side="left")
        ttk.Button(buttons, text="关闭", style="Secondary.TButton",
                   command=window.destroy).pack(side="right")

    def _poll(self):
        if self._closing:
            return
        try:
            snapshots = self.queue.snapshot()
            active = [task for task in snapshots if task["status"] in ops.ACTIVE_STATUSES]
            if active:
                task = active[0]
                self._active_task_id = task["id"]
                self.status_var.set(f"{task['title']} · {task['stage']} · {int(task['progress'] * 100)}%")
                self.progress_var.set(float(task["progress"]) * 100.0)
                self.status_dot.configure(fg=ACCENT)
                self.cancel_btn.state(["!disabled"])
            else:
                self._active_task_id = None
                self.cancel_btn.state(["disabled"])
                if self.progress_var.get() >= 100.0:
                    self.progress_var.set(100.0)
            for task in snapshots:
                if task["status"] in ops.TERMINAL_STATUSES and task["id"] not in self._handled:
                    self._handled.add(task["id"])
                    callback = self._callbacks.pop(task["id"], None)
                    if callback is not None:
                        full = self.queue.get(task["id"])
                        if full is not None:
                            try:
                                callback(full)
                            except Exception:
                                traceback.print_exc()
                                self.set_status("界面回调出错：" + task["title"])
                    if task["status"] == "succeeded":
                        self.set_status("完成：" + task.get("summary", task["title"]))
                        self.status_dot.configure(fg=ACCENT)
                    elif task["status"] == "cancelled":
                        self.set_status("已取消：" + task["title"])
                        self.status_dot.configure(fg=WARN)
                    elif task["status"] == "cancelled_after_commit":
                        self.set_status("已提交，后续派生已取消：" + task["title"])
                        self.status_dot.configure(fg=WARN)
                    else:
                        self.set_status("失败：" + task.get("summary", task["title"]))
                        self.status_dot.configure(fg=ERROR)
            self._handled &= {task["id"] for task in snapshots}
            for key in list(self._async_results):
                result = self._async_results.get(key)
                if result is None:
                    continue
                self._async_results.pop(key, None)
                callback = self._async_callbacks.pop(key, None)
                if callback is not None:
                    try:
                        callback(result)
                    except Exception:
                        traceback.print_exc()
        except Exception:
            traceback.print_exc()
        finally:
            if not self._closing:
                self._poll_job = self.tk.after(120, self._poll)

    def wait_until_idle(self, timeout: float = 60.0) -> bool:
        """测试/验收用：处理界面事件直到队列、异步任务与界面回调都完成。"""
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            try:
                self.tk.update()
            except tk.TclError:
                return False
            idle = (not self.queue.is_busy() and not self._async_results
                    and not self._callbacks and not self._async_callbacks)
            if idle:
                time.sleep(0.03)
                try:
                    self.tk.update()
                except tk.TclError:
                    return False
                if (not self.queue.is_busy() and not self._async_results
                        and not self._callbacks and not self._async_callbacks):
                    return True
            time.sleep(0.02)
        return False

    # -- 供 AI 面板等扩展模块使用的只读接口 ---------------------------------
    @property
    def ops_root(self) -> str:
        return str(self.current_root)

    # -- 阅读器 -------------------------------------------------------------
    def open_chat_page(self, chat_id: str, focus: str | None = None) -> str:
        if not self.current_library_dir:
            return ""
        try:
            return self.reader.open_chat(self.current_library_dir, chat_id, focus)
        except Exception as exc:
            self.show_message("无法打开固定网页：" + str(exc), "error")
            return ""

    # -- 配置/关闭 ----------------------------------------------------------
    def _save_config(self):
        try:
            geometry = self.tk.geometry() if not self._closing else self.config.get("geometry", "")
            self.config.update({"root": str(self.current_root), "last_library": self.current_library,
                                "geometry": geometry})
            save_config(self.config_path, self.config)
        except Exception:
            pass

    def on_close(self):
        self.close(force=False)

    def close(self, force: bool = False):
        if self._closing:
            return
        active = self.queue.active()
        if not force and active and self.dialogs_enabled:
            if not messagebox.askyesno("退出", f"还有 {len(active)} 个任务未完成。取消并退出？", parent=self.tk):
                return
        self._closing = True
        try:
            if self._poll_job is not None:
                self.tk.after_cancel(self._poll_job)
        except Exception:
            pass
        try:
            self.queue.shutdown(wait=True, timeout=5.0, cancel_running=True)
        except Exception:
            pass
        try:
            self.reader.stop_all()
        except Exception:
            pass
        self._save_config()
        try:
            self.tk.destroy()
        except Exception:
            pass

    def run(self):
        self.tk.mainloop()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def run_self_test(out_path=None) -> int:
    """打包/安装自检：不显示窗口，在临时目录走通核心归档链路并探测可选 AI。

    只使用临时目录与合成数据，不读取真实微信或用户资料库；可选 AI 缺失不影响
    核心自检结果。返回 0 表示核心检查全部通过。
    """
    import shutil
    import tempfile

    started = time.monotonic()
    checks: dict[str, dict] = {}
    optional: dict = {}
    temp = Path(tempfile.mkdtemp(prefix="wechat_self_test_"))
    ok = False
    error = ""
    try:
        env = check_env.check()
        checks["environment"] = {
            "ok": bool(env.get("archive_offline_ready")),
            "version": env.get("skill_version"),
            "python": env.get("python"),
            "fts5": env.get("fts5"),
            "trigram": env.get("fts5_trigram"),
            "missing_files": len(env.get("missing_files") or []),
        }
        data = temp / "合成导出"
        ops.create_synthetic_demo(data, with_media=True)
        root = temp / "资料库根目录"
        r = ops.run_command(["init", "--root", str(root), "--alias", "打包自检库"])
        checks["init"] = {"ok": bool(r.get("ok")), "status": r.get("status")}
        r = ops.run_command(["import", "--root", str(root), "--input", str(data), "--preview"])
        preview_id = (r.get("result") or {}).get("preview_id")
        checks["import_preview"] = {"ok": bool(r.get("ok") and preview_id), "status": r.get("status")}
        r = ops.run_command(["import", "--root", str(root), "--input", str(data), "--apply",
                             "--preview-id", str(preview_id or "")])
        checks["import_apply"] = {"ok": bool(r.get("ok")), "status": r.get("status")}
        r = ops.run_command(["search", "--root", str(root), "--query", "合同"])
        hits = (r.get("result") or {}).get("total")
        checks["search"] = {"ok": bool(r.get("ok") and hits), "hits": hits}
        r = ops.run_command(["checkup", "--root", str(root)])
        summary = (r.get("result") or {}).get("summary") or {}
        checks["checkup"] = {"ok": bool(r.get("ok") and not summary.get("errors")),
                             "status": r.get("status"), "errors": summary.get("errors"),
                             "warnings": summary.get("warnings"), "checks": summary.get("checks")}
        backup = temp / "独立备份"
        r = ops.run_command(["backup", "--root", str(root), "--output", str(backup)])
        checks["backup"] = {"ok": bool(r.get("ok")), "status": r.get("status")}
        restore_root = temp / "恢复根目录"
        r = ops.run_command(["restore", "--root", str(restore_root), "--backup", str(backup)])
        checks["restore"] = {"ok": bool(r.get("ok")), "status": r.get("status")}
        try:
            import ai_ops  # type: ignore
            lib_dir, info, con = ai_ops.open_library(root, None)
            try:
                st = ai_ops.status(con, lib_dir)
            finally:
                con.close()
            optional = {
                "ai_available": bool(st.get("ai_available")),
                "asr_available": bool(st.get("asr_available")),
                "llm_available": bool(st.get("llm_available")),
                "error_codes": st.get("error_codes") or [],
                "models_dir": st.get("models_dir", ""),
            }
        except Exception as exc:
            optional = {"ai_available": False, "error": f"{type(exc).__name__}: {exc}"}
        ok = all(bool(item.get("ok")) for item in checks.values())
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        ok = False
    finally:
        try:
            shutil.rmtree(temp, ignore_errors=True)
        except Exception:
            pass
    report = {
        "schema": 1, "version": APP_VERSION, "ok": bool(ok), "error": error,
        "checks": checks, "optional": optional,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "note": "自检仅使用临时目录与合成数据，不读取真实微信或用户资料库。",
    }
    if out_path:
        try:
            Path(out_path).expanduser().write_text(
                json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as exc:
            report["write_error"] = str(exc)
    try:
        print(json.dumps(report, ensure_ascii=False))
    except Exception:
        pass
    return 0 if ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="微信聊天导出工具 · 本地资料库桌面客户端")
    parser.add_argument("--root", type=Path, default=None, help="资料库根目录")
    parser.add_argument("--library", default=None, help="资料库 ID、别名或目录")
    parser.add_argument("--config", type=Path, default=None, help="桌面配置文件路径")
    parser.add_argument("--ui-scale", type=float, default=None, help="界面缩放（如 1.25 / 1.5，验收用）")
    parser.add_argument("--no-browser", action="store_true", help="打开阅读器时不自动拉起浏览器")
    parser.add_argument("--self-test", action="store_true", help="运行打包/安装自检并退出（不显示窗口）")
    parser.add_argument("--self-test-out", type=Path, default=None, help="自检 JSON 报告输出路径")
    parser.add_argument("--version", action="version", version=APP_VERSION)
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test(args.self_test_out)
    if not TK_AVAILABLE:
        print("tkinter 不可用，无法启动桌面客户端。", file=sys.stderr)
        return 1
    app = DesktopApp(root_dir=args.root, library=args.library, config_path=args.config,
                     ui_scale=args.ui_scale, open_browser=not args.no_browser)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
