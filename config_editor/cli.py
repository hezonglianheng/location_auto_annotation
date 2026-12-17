# encoding: utf8
"""config_editor 的轻量 CLI：``--help`` 不导入 NiceGUI / spaCy / torch。"""

from __future__ import annotations

import argparse
import ipaddress
import socket
import sys
import webbrowser
from pathlib import Path

from utils.corpus.corpus_metadata import (
    ProfileError,
    discover_profiles,
    normalize_corpus_type,
    resolve_profile,
)

DEFAULT_HOST = "127.0.0.1"
_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m config_editor",
        description="在浏览器中可视化编辑 config_files 下的配置目录、规则、词表、标注材料与提示词文件",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python -m config_editor\n"
            "  python -m config_editor --corpus-type localization\n"
            "  python -m config_editor --corpus-type direction --port 8765\n"
            "  python -m config_editor --corpus-type my_profile\n"
            "\n"
            "--corpus-type 接受 config_files 下的配置目录名，旧别名（如 方位词、"
            "趋向动词、location、dir）仍可使用；省略时动态展示所有已发现的有效配置目录，"
            "并可在左侧“配置文件”栏底部新建配置目录（指定语言、空白模板或复制已有配置）。\n"
            "标注判定表 judge_table.csv 提供矩阵与源码视图；依赖/角色词汇页只读展示说明文档。\n"
            "编辑器只监听本机回环地址；没有图形浏览器时请改用 --no-browser 自行访问。\n"
        ),
    )
    parser.add_argument(
        "--corpus-type",
        default=None,
        metavar="配置目录",
        help="只编辑指定配置目录（支持旧别名与自定义合法目录名）；"
             "省略时展示 config_files 下所有带合法 config.json5 的配置目录",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"监听地址，默认 {DEFAULT_HOST}；只允许回环地址",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="监听端口，默认自动选择空闲端口",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="不自动打开浏览器（无图形环境/自动化测试用）",
    )
    return parser


def _is_loopback(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    # NiceGUI 的浏览器调度器按 IPv4 探测端口；明确只支持 IPv4 回环，避免 ::1 启动后
    # 自动打开永远不触发。
    return address.version == 4 and address.is_loopback


def _browser_available() -> bool:
    if sys.platform.startswith("linux"):
        import os

        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False
    try:
        controller = webbrowser.get()
    except webbrowser.Error:
        return False
    name = str(getattr(controller, "name", "")).casefold()
    return not any(
        token in name for token in ("www-browser", "links", "lynx", "w3m", "elinks")
    )


def _find_free_port(host: str) -> int:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not _is_loopback(args.host):
        parser.error(f"--host 只允许本机 IPv4 回环地址，收到 {args.host!r}")
    if args.port < 0 or args.port > 65535:
        parser.error(f"--port 必须在 0~65535 之间，收到 {args.port}")
    root = _PROJECT_ROOT
    if args.corpus_type:
        try:
            # 保留原始输入校验别名冲突/目录存在，再传规范目录名给界面。
            resolve_profile(root, args.corpus_type)
            corpus_types = [normalize_corpus_type(args.corpus_type)]
        except (ProfileError, ValueError) as exc:
            print(f"启动配置编辑器失败：{exc}", file=sys.stderr)
            return 2
    else:
        # None 表示未筛选：界面每次加载/刷新动态发现配置目录（含运行期间新建的）。
        corpus_types = None
    if not args.no_browser and not _browser_available():
        print(
            "没有可用的图形浏览器：配置编辑器只支持桌面环境。\n"
            "如确实需要在本机无浏览器环境下启动，请显式使用 --no-browser 并自行访问。",
            file=sys.stderr,
        )
        return 2
    port = args.port or _find_free_port(args.host)
    print(f"配置编辑器：http://{args.host}:{port}/", flush=True)
    try:
        from config_editor.ui.app import run_editor
    except ImportError as exc:
        print(
            "缺少配置编辑器依赖（NiceGUI）。请先运行：\n"
            "  uv sync --extra editor\n"
            f"原始错误：{exc}",
            file=sys.stderr,
        )
        return 2
    try:
        run_editor(
            root=root,
            corpus_types=corpus_types,
            host=args.host,
            port=port,
            show=not args.no_browser,
        )
    except (ValueError, OSError) as exc:
        print(f"启动配置编辑器失败：{exc}", file=sys.stderr)
        return 2
    return 0
