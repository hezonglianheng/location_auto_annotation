# encoding: utf8
"""NiceGUI 浏览器入口：定义主页面并启动本地服务。

页面函数在每个浏览器标签页里各执行一次，因此每个标签页都有独立的编辑状态；服务只在
本机回环地址上监听，浏览器启动交给 NiceGUI（内部用 ``webbrowser``），关闭用
``app.shutdown()``，三个桌面平台通用。
"""

from __future__ import annotations

import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from nicegui import app, ui

from config_editor.repository import Workspace
from config_editor.ui.editor import EditorPage

__all__ = ["run_editor"]


def run_editor(*, root: Path, corpus_types: list[str], host: str, port: int, show: bool) -> None:
    """启动配置编辑器的浏览器界面。

    Args:
        root: 项目根目录（``config_files`` 的上一级）。
        corpus_types: 要展示的配置目录名列表（可含旧别名）；为空时展示工作区发现的全部有效目录。
        host: 监听地址。
        port: 监听端口。
        show: 是否自动打开浏览器。
    """
    workspace = Workspace(root)
    selected = tuple(corpus_types) or workspace.corpus_types
    workspace.entries(selected)  # 启动前校验语料类型名，避免打开页面后才报错

    @ui.page("/")
    def index() -> None:
        EditorPage(workspace, selected).build()

    if show:
        def open_browser_when_ready() -> None:
            """在后台线程等本服务真正能响应页面，再打开浏览器。

            NiceGUI 的 startup 回调早于 uvicorn 开始监听；同步打开会让浏览器
            抢先请求一个尚未监听的端口。探测放到线程里，避免阻塞事件循环。
            """
            url = f"http://{host}:{port}/"

            def worker() -> None:
                deadline = time.monotonic() + 15.0
                ready = False
                # 回环探测不能走系统 HTTP 代理；否则配置了不可达代理时会误判失败。
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                while time.monotonic() < deadline:
                    try:
                        with (
                            socket.create_connection((host, port), timeout=0.5),
                            opener.open(url, timeout=1.0) as response,
                        ):
                            if response.headers.get("X-Nicegui-Content") == "page":
                                ready = True
                                break
                    except Exception:  # noqa: BLE001 —— 服务尚未监听时继续等待
                        time.sleep(0.1)
                if not ready:
                    print(
                        f"配置编辑器未能在 15 秒内开始监听 {url}；请检查端口是否被占用。",
                        file=sys.stderr,
                        flush=True,
                    )
                    app.shutdown()
                    return
                try:
                    opened = webbrowser.open(url)
                except Exception:  # noqa: BLE001 —— 打不开浏览器时按启动失败处理
                    opened = False
                if not opened:
                    print(
                        f"无法打开系统浏览器；请手动访问 {url}，"
                        "或改用 --no-browser 后自行打开。",
                        file=sys.stderr,
                        flush=True,
                    )
                    app.shutdown()

            threading.Thread(target=worker, name="config-editor-browser", daemon=True).start()

        app.on_startup(open_browser_when_ready)

    ui.run(
        host=host,
        port=port,
        # 浏览器由上面的 startup 回调打开，以便检查 webbrowser.open 的返回值；
        # 默认模式打不开就停止服务，不再静默监听。
        show=False,
        reload=False,
        title="配置编辑器",
        dark=None,
        show_welcome_message=False,
    )
