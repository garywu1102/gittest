#!/usr/bin/env python3
"""
ClipNote - 桌面剪贴板历史记录与搜索工具

自动记录所有复制的文本，支持搜索、收藏、一键复制回剪贴板。
运行在系统托盘中，轻量不干扰日常工作。

Usage:
    python clipnote.py          # 启动程序
    python clipnote.py --reset  # 重置数据库（清空所有记录）
"""

__version__ = "1.0.0"

import tkinter as tk
from tkinter import ttk, messagebox
import sqlite3
import threading
import time
import os
import sys
import json
from datetime import datetime
import hashlib
import queue
import logging
from pathlib import Path

# ── Optional dependencies ──────────────────────────────────────────
try:
    import pyperclip
except ImportError:
    pyperclip = None

try:
    import pystray
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    pystray = None

# ── Constants ──────────────────────────────────────────────────────
APP_NAME = "ClipNote"
APP_DISPLAY = "ClipNote - 剪贴板便签"
DB_FILENAME = "clipnote.db"
CONFIG_FILENAME = "clipnote_config.json"
POLL_INTERVAL_MS = 800          # 剪贴板检测间隔（毫秒）
DEFAULT_MAX_HISTORY = 500       # 最大保存记录数
MAX_PREVIEW_LENGTH = 100        # 列表项预览文字长度
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
PLACEHOLDER_TEXT = "🔍 搜索剪贴板历史..."
LOCAL_DIR = Path(__file__).parent.resolve()


def get_data_dir() -> str:
    """跨平台的应用数据目录"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get(
            "XDG_DATA_HOME",
            os.path.join(os.path.expanduser("~"), ".local", "share"),
        )
    path = os.path.join(base, APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


DATA_DIR = get_data_dir()
DB_PATH = os.path.join(DATA_DIR, DB_FILENAME)
CONFIG_PATH = os.path.join(DATA_DIR, CONFIG_FILENAME)

# ── Logging ────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(os.path.join(DATA_DIR, "clipnote.log"), encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(APP_NAME)


# ═══════════════════════════════════════════════════════════════════
#  Database
# ═══════════════════════════════════════════════════════════════════

class Database:
    """SQLite 数据库管理器 —— 存储和检索剪贴板条目"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.conn: sqlite3.Connection | None = None
        self._connect()
        self._create_tables()

    def _connect(self):
        self.conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")

    def _create_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS clips (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                content     TEXT    NOT NULL,
                content_hash TEXT   NOT NULL UNIQUE,
                created_at  TEXT    NOT NULL,
                updated_at  TEXT    NOT NULL,
                is_pinned   INTEGER NOT NULL DEFAULT 0,
                is_favorite INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_clips_hash    ON clips(content_hash);
            CREATE INDEX IF NOT EXISTS idx_clips_created  ON clips(updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_clips_pinned   ON clips(is_pinned    DESC);
        """)
        self.conn.commit()

    # ── CRUD ────────────────────────────────────────────────────────

    def add_clip(self, content: str) -> bool:
        """新增或更新时间戳。返回 True 表示首次插入。"""
        h = hashlib.sha256(content.encode("utf-8")).hexdigest()
        now = datetime.now().strftime(DATE_FORMAT)
        try:
            cur = self.conn.execute(
                """INSERT OR IGNORE INTO clips (content, content_hash, created_at, updated_at)
                   VALUES (?, ?, ?, ?)""",
                (content, h, now, now),
            )
            if cur.rowcount == 0:
                # 已存在 → 更新时间戳（顶到顶部）
                self.conn.execute(
                    "UPDATE clips SET updated_at = ? WHERE content_hash = ?", (now, h)
                )
            self.conn.commit()
            return cur.rowcount > 0
        except sqlite3.Error as e:
            log.error("DB add_clip: %s", e)
            return False

    def search(self, query: str = "", limit: int = 200) -> list[sqlite3.Row]:
        """搜索（LIKE 模糊匹配），已置顶优先、按更新时间倒序"""
        pattern = f"%{query}%"
        try:
            cur = self.conn.execute(
                """SELECT id, content, content_hash, created_at, is_pinned, is_favorite
                   FROM clips
                   WHERE (? = '' OR content LIKE ? OR content LIKE ?)
                   ORDER BY is_pinned DESC, updated_at DESC
                   LIMIT ?""",
                (query, pattern, pattern, limit),
            )
            return cur.fetchall()
        except sqlite3.Error as e:
            log.error("DB search: %s", e)
            return []

    def toggle_pin(self, clip_id: int):
        self._toggle_bool(clip_id, "is_pinned")

    def toggle_favorite(self, clip_id: int):
        self._toggle_bool(clip_id, "is_favorite")

    def _toggle_bool(self, clip_id: int, column: str):
        try:
            self.conn.execute(
                f"UPDATE clips SET {column} = CASE WHEN {column} THEN 0 ELSE 1 END WHERE id = ?",
                (clip_id,),
            )
            self.conn.commit()
        except sqlite3.Error as e:
            log.error("DB toggle %s: %s", column, e)

    def delete_clip(self, clip_id: int):
        try:
            self.conn.execute("DELETE FROM clips WHERE id = ?", (clip_id,))
            self.conn.commit()
        except sqlite3.Error as e:
            log.error("DB delete: %s", e)

    def delete_unpinned(self):
        try:
            self.conn.execute("DELETE FROM clips WHERE is_pinned = 0")
            self.conn.commit()
        except sqlite3.Error as e:
            log.error("DB delete_unpinned: %s", e)

    def get_clip(self, clip_id: int) -> sqlite3.Row | None:
        try:
            return self.conn.execute(
                "SELECT * FROM clips WHERE id = ?", (clip_id,)
            ).fetchone()
        except sqlite3.Error as e:
            log.error("DB get_clip: %s", e)
            return None

    def get_stats(self) -> dict:
        try:
            total = self.conn.execute("SELECT COUNT(*) FROM clips").fetchone()[0]
            pinned = self.conn.execute(
                "SELECT COUNT(*) FROM clips WHERE is_pinned = 1"
            ).fetchone()[0]
            today = datetime.now().strftime("%Y-%m-%d")
            today_cnt = self.conn.execute(
                "SELECT COUNT(*) FROM clips WHERE date(created_at) = ?", (today,)
            ).fetchone()[0]
            return {"total": total, "pinned": pinned, "today": today_cnt}
        except sqlite3.Error:
            return {"total": 0, "pinned": 0, "today": 0}

    def close(self):
        if self.conn:
            self.conn.close()


# ═══════════════════════════════════════════════════════════════════
#  Clipboard Monitor
# ═══════════════════════════════════════════════════════════════════

class ClipboardMonitor:
    """后台线程轮询剪贴板变化"""

    def __init__(self, db: Database, callback, interval_ms: int = POLL_INTERVAL_MS):
        self.db = db
        self.callback = callback          # 有新内容时通知 GUI
        self.interval = interval_ms / 1000.0
        self._last_hash: str | None = None
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        log.info("剪贴板监控已启动")

    def stop(self):
        self._running = False
        if self._thread:
            self._thread.join(timeout=2)

    def _get_text(self) -> str:
        if pyperclip:
            try:
                return pyperclip.paste()
            except Exception:
                pass
        return ""

    def _loop(self):
        while self._running:
            try:
                text = self._get_text()
                if text and text.strip():
                    h = hashlib.sha256(text.encode("utf-8")).hexdigest()
                    if h != self._last_hash:
                        self._last_hash = h
                        self.db.add_clip(text)
                        if self.callback:
                            self.callback(text)
            except Exception as e:
                log.debug("监控循环异常: %s", e)
            time.sleep(self.interval)


# ═══════════════════════════════════════════════════════════════════
#  GUI Application
# ═══════════════════════════════════════════════════════════════════

class ClipNoteApp:
    """主应用程序"""

    def __init__(self):
        self.root = tk.Tk()
        self.root.title(APP_DISPLAY)
        self.root.withdraw()                     # 初始化期间隐藏

        # ── 数据库 & 配置 ──
        self.db = Database(DB_PATH)
        self.settings = self._load_settings()

        # ── 界面 ──
        self._build_ui()
        self._bind_hotkeys()
        self._apply_theme()

        # ── 剪贴板监控 ──
        self._clip_queue: queue.Queue[str] = queue.Queue()
        self.monitor = ClipboardMonitor(
            self.db,
            callback=self._on_new_clip,
            interval_ms=self.settings.get("poll_interval", POLL_INTERVAL_MS),
        )
        self.monitor.start()
        self.root.after(1000, self._drain_queue)

        # ── 系统托盘 ──
        self._tray_icon = None
        self._init_tray()

        # ── 启动 ──
        self._refresh_list()
        if self.settings.get("show_on_start", True):
            self.root.after(200, self.show_window)

        log.info("ClipNote 就绪 — 数据目录: %s", DATA_DIR)

    # ──────────────────────── 生命周期 ───────────────────────────────

    def run(self):
        self.root.mainloop()

    def _quit(self):
        log.info("正在退出 ClipNote ...")
        self.monitor.stop()
        self._save_settings()
        if self._tray_icon:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
        self.db.close()
        self.root.quit()
        self.root.destroy()

    # ──────────────────────── 配置 ───────────────────────────────────

    def _load_settings(self) -> dict:
        defaults = {
            "theme": "light",
            "max_history": DEFAULT_MAX_HISTORY,
            "poll_interval": POLL_INTERVAL_MS,
            "show_on_start": True,
            "auto_minimize": True,
            "window_geometry": "760x540",
        }
        try:
            if os.path.exists(CONFIG_PATH):
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    defaults.update(json.load(f))
        except Exception as e:
            log.error("加载配置失败: %s", e)
        return defaults

    def _save_settings(self):
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(self.settings, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log.error("保存配置失败: %s", e)

    # ──────────────────────── 界面构建 ───────────────────────────────

    def _build_ui(self):
        g = self.settings.get("window_geometry", "760x540")
        self.root.geometry(g)
        self.root.minsize(520, 360)

        # ── 图标 ──
        self._set_icon()

        # ── 顶层容器 ──
        outer = ttk.Frame(self.root, padding=8)
        outer.pack(fill=tk.BOTH, expand=True)

        # ── 搜索栏 ──
        top = ttk.Frame(outer)
        top.pack(fill=tk.X, pady=(0, 6))

        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self._refresh_list())
        self.search_entry = ttk.Entry(
            top, textvariable=self.search_var,
            font=("Microsoft YaHei UI", 11) if sys.platform == "win32" else ("", 11),
        )
        self.search_entry.insert(0, PLACEHOLDER_TEXT)
        self.search_entry.bind("<FocusIn>", self._on_search_focus)
        self.search_entry.bind("<FocusOut>", self._on_search_focus)
        self.search_entry.bind("<Escape>", lambda e: self._clear_search())
        self.search_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4)

        self.info_label = ttk.Label(top, font=("", 9), foreground="gray")
        self.info_label.pack(side=tk.RIGHT, padx=(8, 0))

        # ── 列表 ──
        cols = ("preview", "time", "marker")
        self.tree = ttk.Treeview(
            outer, columns=cols, show="headings",
            selectmode="browse",
        )
        self.tree.heading("preview", text="内容预览")
        self.tree.heading("time", text="时间")
        self.tree.heading("marker", text="")
        self.tree.column("preview", width=460, minwidth=200, stretch=True)
        self.tree.column("time", width=140, minwidth=90, stretch=False)
        self.tree.column("marker", width=36, minwidth=36, stretch=False, anchor="center")

        vsb = ttk.Scrollbar(outer, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<Double-1>", self._copy_selected)
        self.tree.bind("<Return>", self._copy_selected)
        self.tree.bind("<Button-3>", self._context_menu)
        self.tree.bind("<Control-c>", self._copy_selected)

        # ── 底栏 ──
        bot = ttk.Frame(outer)
        bot.pack(fill=tk.X, pady=(6, 0))

        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bot, textvariable=self.status_var, font=("", 9)).pack(side=tk.LEFT)

        ttk.Button(bot, text="清除非收藏", command=self._clear_unpinned, width=12).pack(
            side=tk.RIGHT, padx=(4, 0)
        )
        ttk.Button(bot, text="设置", command=self._settings_dialog, width=8).pack(
            side=tk.RIGHT, padx=(4, 0)
        )
        ttk.Button(bot, text="刷新", command=self._refresh_list, width=8).pack(
            side=tk.RIGHT, padx=(4, 0)
        )

        # ── 窗口事件 ──
        self.root.protocol("WM_DELETE_WINDOW", self._on_hide)

    def _set_icon(self):
        """生成简单图标"""
        try:
            if Image:
                img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
                d = ImageDraw.Draw(img)
                # 剪贴板外形
                d.rectangle([12, 8, 52, 56], fill="#2563EB", outline="#1D4ED8", width=2)
                d.rectangle([16, 4, 48, 12], fill="#2563EB", outline="#1D4ED8", width=2)
                # 横线
                for y in (22, 30, 38):
                    d.rectangle([20, y, 44, y + 2], fill="white")
                self.root.iconphoto(True, tk.PhotoImage(img))
        except Exception:
            pass

    def _bind_hotkeys(self):
        self.root.bind("<Control-f>", lambda e: self.search_entry.focus_set())
        self.root.bind("<Control-q>", lambda e: self._quit())
        self.root.bind("<Escape>", lambda e: self._on_escape())

    # ──────────────────────── 系统托盘 ───────────────────────────────

    def _init_tray(self):
        if not (pystray and Image):
            log.info("系统托盘不可用（需安装 pystray + Pillow）")
            return
        try:
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rectangle([12, 8, 52, 56], fill="#2563EB", outline="#1D4ED8", width=2)
            d.rectangle([16, 4, 48, 12], fill="#2563EB", outline="#1D4ED8", width=2)
            for y in (22, 30, 38):
                d.rectangle([20, y, 44, y + 2], fill="white")

            menu = pystray.Menu(
                pystray.MenuItem("显示 ClipNote", lambda: self.root.after(0, self.show_window)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", lambda: self.root.after(0, self._quit)),
            )
            self._tray_icon = pystray.Icon(APP_NAME, img, APP_DISPLAY, menu)
            threading.Thread(target=self._tray_icon.run, daemon=True).start()
            log.info("系统托盘图标已创建")
        except Exception as e:
            log.warning("托盘初始化失败: %s", e)

    # ──────────────────────── 窗口显示 / 隐藏 ────────────────────────

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.search_entry.focus_set()
        self._refresh_list()

    def _on_hide(self):
        self.settings["window_geometry"] = self.root.geometry()
        self._save_settings()
        if self._tray_icon:
            self.root.withdraw()
        else:
            self.root.iconify()

    def _on_escape(self):
        txt = self.search_var.get()
        if txt and txt != PLACEHOLDER_TEXT:
            self._clear_search()
        else:
            self._on_hide()

    # ──────────────────────── 搜索 ───────────────────────────────────

    def _on_search_focus(self, event):
        if event.type == tk.EventType.FocusIn:
            if self.search_var.get() == PLACEHOLDER_TEXT:
                self.search_var.set("")
        else:
            if not self.search_var.get().strip():
                self.search_var.set(PLACEHOLDER_TEXT)

    def _clear_search(self):
        self.search_var.set("")
        self._refresh_list()
        self.search_entry.focus_set()

    # ──────────────────────── 列表刷新 ───────────────────────────────

    def _refresh_list(self):
        query = self.search_var.get()
        if query == PLACEHOLDER_TEXT:
            query = ""

        for item in self.tree.get_children():
            self.tree.delete(item)

        rows = self.db.search(query, limit=self.settings["max_history"])

        for r in rows:
            cid, content, _, created_at, pinned, fav = (
                r["id"],
                r["content"],
                r["content_hash"],
                r["created_at"],
                r["is_pinned"],
                r["is_favorite"],
            )
            preview = content.replace("\n", " ").strip()
            if len(preview) > MAX_PREVIEW_LENGTH:
                preview = preview[:MAX_PREVIEW_LENGTH] + "…"

            try:
                dt = datetime.strptime(created_at, DATE_FORMAT)
                time_str = dt.strftime("%m-%d  %H:%M")
            except ValueError:
                time_str = created_at

            marker = "📌" if pinned else ("⭐" if fav else "")

            # 用 iid 存 clip_id，方便后续操作
            self.tree.insert("", "end", iid=str(cid), values=(preview, time_str, marker))

        stats = self.db.get_stats()
        self.info_label.config(
            text=f"共 {stats['total']} 条  · 今日 {stats['today']}  · 收藏 {stats['pinned']}"
        )
        self.status_var.set(f"显示 {len(rows)} 条记录")

    # ──────────────────────── 复制 ───────────────────────────────────

    def _copy_selected(self, event=None):
        sel = self.tree.selection()
        if not sel:
            return
        cid = int(sel[0])
        row = self.db.get_clip(cid)
        if not row:
            return
        content = row["content"]

        if pyperclip:
            try:
                pyperclip.copy(content)
            except Exception:
                self._tk_copy(content)
        else:
            self._tk_copy(content)

        self.status_var.set(f"✅ 已复制: {content[:60]}…" if len(content) > 60 else f"✅ 已复制: {content}")

        if self.settings.get("auto_minimize", True):
            self.root.after(400, self._on_hide)

    def _tk_copy(self, text: str):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()

    # ──────────────────────── 右键菜单 ───────────────────────────────

    def _context_menu(self, event):
        sel = self.tree.selection()
        if not sel:
            return
        cid = int(sel[0])
        row = self.db.get_clip(cid)
        if not row:
            return

        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(
            label="📋 复制", command=self._copy_selected,
        )
        menu.add_command(
            label="📌 取消置顶" if row["is_pinned"] else "📌 置顶",
            command=lambda: (self.db.toggle_pin(cid), self._refresh_list()),
        )
        menu.add_command(
            label="⭐ 取消收藏" if row["is_favorite"] else "⭐ 收藏",
            command=lambda: (self.db.toggle_favorite(cid), self._refresh_list()),
        )
        menu.add_separator()
        menu.add_command(
            label="📝 查看全文",
            command=lambda: self._show_detail(cid),
        )
        menu.add_separator()
        menu.add_command(
            label="❌ 删除",
            command=lambda: self._delete_item(cid),
        )
        menu.post(event.x_root, event.y_root)

    # ──────────────────────── 操作 ───────────────────────────────────

    def _delete_item(self, cid: int):
        if messagebox.askyesno("确认删除", "确定删除这条记录？", parent=self.root):
            self.db.delete_clip(cid)
            self._refresh_list()

    def _clear_unpinned(self):
        stats = self.db.get_stats()
        n = stats["total"] - stats["pinned"]
        if n <= 0:
            messagebox.showinfo("提示", "没有可清除非收藏项", parent=self.root)
            return
        if messagebox.askyesno(
            "确认清除",
            f"将删除 {n} 条非收藏记录，确定？",
            parent=self.root,
        ):
            self.db.delete_unpinned()
            self._refresh_list()
            messagebox.showinfo("完成", "已清除非收藏记录", parent=self.root)

    def _show_detail(self, cid: int):
        row = self.db.get_clip(cid)
        if not row:
            return
        win = tk.Toplevel(self.root)
        win.title("完整内容")
        win.geometry("620x420")
        win.transient(self.root)
        win.minsize(400, 250)

        txt = tk.Text(win, wrap=tk.WORD, font=("Consolas", 10) if sys.platform == "win32" else ("", 10))
        txt.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        txt.insert("1.0", row["content"])
        txt.config(state=tk.DISABLED)

        btn_frame = ttk.Frame(win)
        btn_frame.pack(fill=tk.X, padx=10, pady=(0, 10))
        ttk.Button(
            btn_frame, text="复制内容",
            command=lambda: (
                self._tk_copy(row["content"]),
                win.destroy(),
                self.status_var.set("✅ 已复制到剪贴板"),
            ),
        ).pack(side=tk.RIGHT)

    # ──────────────────────── 剪贴板消息队列 ─────────────────────────

    def _on_new_clip(self, text: str):
        self._clip_queue.put(text)

    def _drain_queue(self):
        try:
            while True:
                self._clip_queue.get_nowait()
                if self.root.winfo_viewable():
                    q = self.search_var.get()
                    if not q or q == PLACEHOLDER_TEXT:
                        self._refresh_list()
        except queue.Empty:
            pass
        finally:
            self.root.after(1000, self._drain_queue)

    # ──────────────────────── 设置对话框 ─────────────────────────────

    def _settings_dialog(self):
        d = tk.Toplevel(self.root)
        d.title("设置")
        d.geometry("420x360")
        d.transient(self.root)
        d.resizable(False, False)

        ttk.Label(d, text="ClipNote 设置", font=("", 14, "bold")).pack(pady=(14, 6))

        f = ttk.Frame(d, padding=20)
        f.pack(fill=tk.BOTH, expand=True)

        # 最大记录数
        ttk.Label(f, text="最大记录数:").grid(row=0, column=0, sticky="w", pady=5)
        max_v = tk.StringVar(value=str(self.settings["max_history"]))
        ttk.Spinbox(f, from_=100, to=5000, textvariable=max_v, width=10).grid(
            row=0, column=1, sticky="w", pady=5, padx=10
        )

        # 检测间隔
        ttk.Label(f, text="检测间隔 (ms):").grid(row=1, column=0, sticky="w", pady=5)
        intv_v = tk.StringVar(value=str(self.settings["poll_interval"]))
        ttk.Spinbox(f, from_=200, to=5000, increment=100, textvariable=intv_v, width=10).grid(
            row=1, column=1, sticky="w", pady=5, padx=10
        )

        # 启动时显示
        show_v = tk.BooleanVar(value=self.settings["show_on_start"])
        ttk.Checkbutton(f, text="启动时显示主窗口", variable=show_v).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=5
        )

        # 复制后最小化
        auto_v = tk.BooleanVar(value=self.settings["auto_minimize"])
        ttk.Checkbutton(f, text="复制后自动最小化", variable=auto_v).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=5
        )

        # 主题
        ttk.Label(f, text="主题:").grid(row=4, column=0, sticky="w", pady=5)
        th_v = tk.StringVar(value=self.settings["theme"])
        ttk.Combobox(f, textvariable=th_v, values=["light", "dark"], width=8, state="readonly").grid(
            row=4, column=1, sticky="w", pady=5, padx=10
        )

        ttk.Separator(f, orient="horizontal").grid(
            row=5, column=0, columnspan=2, sticky="ew", pady=14
        )

        stats = self.db.get_stats()
        ttk.Label(f, text=f"📊  共 {stats['total']} 条记录  ·  收藏 {stats['pinned']}").grid(
            row=6, column=0, columnspan=2, sticky="w", pady=2
        )

        # 按钮
        bf = ttk.Frame(d)
        bf.pack(fill=tk.X, pady=(0, 12))

        def save():
            self.settings["max_history"] = int(max_v.get())
            self.settings["poll_interval"] = int(intv_v.get())
            self.settings["show_on_start"] = show_v.get()
            self.settings["auto_minimize"] = auto_v.get()
            self.settings["theme"] = th_v.get()
            self.monitor.interval = self.settings["poll_interval"] / 1000.0
            self._save_settings()
            self._apply_theme()
            d.destroy()

        ttk.Button(bf, text="保存", command=save).pack(side=tk.RIGHT, padx=4)
        ttk.Button(bf, text="取消", command=d.destroy).pack(side=tk.RIGHT, padx=4)

    # ──────────────────────── 主题 ───────────────────────────────────

    def _apply_theme(self):
        theme = self.settings.get("theme", "light")
        style = ttk.Style()
        try:
            if theme == "dark":
                style.theme_use("clam")
                bg, fg, sel = "#2b2b2b", "#e8e8e8", "#404040"
                self.root.configure(bg=bg)
                for cl in ("Treeview", "Treeview.Heading"):
                    style.configure(cl, background=bg, foreground=fg, fieldbackground=bg)
                style.map("Treeview", background=[("selected", sel)])
                style.configure("TLabel", background=bg, foreground=fg)
                style.configure("TFrame", background=bg)
                style.configure("TButton", background=sel, foreground=fg)
            else:
                style.theme_use("vista" if sys.platform == "win32" else "clam")
                style.configure("Treeview", rowheight=26)
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════
#  Entry Point
# ═══════════════════════════════════════════════════════════════════

def _reset_db():
    """重置数据库（--reset 选项）"""
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
        print(f"✅ 数据库已重置: {DB_PATH}")
    else:
        print("数据库不存在，无需重置。")


def main():
    if "--reset" in sys.argv:
        _reset_db()
        return

    log.info("=" * 50)
    log.info("ClipNote v%s  启动", __version__)
    log.info("数据目录: %s", DATA_DIR)

    if not pyperclip:
        log.warning("⚠ pyperclip 未安装 — 请执行 pip install pyperclip")

    try:
        app = ClipNoteApp()
        app.run()
    except Exception as e:
        log.critical("启动失败", exc_info=True)
        messagebox.showerror(
            "启动错误",
            f"ClipNote 启动失败:\n\n{e}\n\n请查看日志了解详情。\n日志: {DATA_DIR}",
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
