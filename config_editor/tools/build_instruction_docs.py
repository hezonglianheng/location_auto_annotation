# encoding: utf8
"""将 instructions/config_files 下的说明 Markdown 构建为离线 HTML 文档。

输入限定为仓库内受信任的说明文档；使用 ``markdown-raw_html`` 禁用原始 HTML，
避免 Markdown 中嵌入未过滤的脚本/iframe 标签。

脚本仅使用 Python 标准库，可从任意工作目录执行：
    python config_editor/tools/build_instruction_docs.py
    python config_editor/tools/build_instruction_docs.py --pandoc D:/anaconda/Scripts/pandoc.exe

输入：
    instructions/config_files/role_lexeme.md
    instructions/config_files/dependency_rules.md
输出：
    resource/editor_instruction/role_lexeme.html
    resource/editor_instruction/dependency_rules.html
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

DOCS: tuple[tuple[str, str], ...] = (
    ("role_lexeme.md", "角色词汇说明"),
    ("dependency_rules.md", "依存规则说明"),
)


def resolve_pandoc(explicit: str | None) -> str:
    """定位 pandoc 可执行文件；找不到时返回清晰错误。"""
    candidate = explicit or "pandoc"
    found = shutil.which(candidate)
    if found:
        return found
    if explicit:
        msg = (
            f"找不到 Pandoc 可执行文件：{explicit}。"
            "请确认 --pandoc 指向有效的 pandoc 路径，或将其加入 PATH。"
        )
    else:
        msg = (
            "PATH 中找不到 pandoc。请安装 Pandoc（建议 2.12 及以上），"
            "将 pandoc 加入 PATH，或使用 --pandoc 指定可执行文件路径，"
            "例如 --pandoc D:/anaconda/Scripts/pandoc.exe。"
        )
    raise RuntimeError(msg)


def build_docs(pandoc: str, root: Path) -> list[Path]:
    tools_dir = root / "config_editor" / "tools"
    template = tools_dir / "instruction_template.html"
    lua_filter = tools_dir / "rewrite_instruction_links.lua"

    for required in (template, lua_filter):
        if not required.is_file():
            raise RuntimeError(f"缺少构建所需文件：{required}")

    source_dir = root / "instructions" / "config_files"
    output_dir = root / "resource" / "editor_instruction"
    output_dir.mkdir(parents=True, exist_ok=True)

    outputs: list[Path] = []
    for filename, title in DOCS:
        source = source_dir / filename
        if not source.is_file():
            raise RuntimeError(f"缺少说明文档：{source}")

        output = output_dir / (Path(filename).stem + ".html")
        cmd = [
            pandoc,
            str(source),
            "-f",
            "markdown-raw_html",
            "-t",
            "html5",
            "--standalone",
            "--toc",
            "--toc-depth=3",
            "--template",
            str(template),
            "--lua-filter",
            str(lua_filter),
            "--metadata",
            "lang=zh-CN",
            "--metadata",
            f"title={title}",
            "--output",
            str(output),
        ]
        result = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode != 0:
            stderr = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(
                f"Pandoc 构建 {filename} 失败（退出码 {result.returncode}）：\n{stderr}"
            )
        outputs.append(output)
    return outputs


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="将 instructions/config_files 下的说明 Markdown 转换为离线 HTML 文档。"
    )
    parser.add_argument(
        "--pandoc",
        default=None,
        metavar="PATH",
        help=(
            "pandoc 可执行文件路径；默认使用 shutil.which('pandoc') "
            "在 PATH 中查找。例如 D:/anaconda/Scripts/pandoc.exe"
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        pandoc = resolve_pandoc(args.pandoc)
        root = Path(__file__).resolve().parents[2]
        outputs = build_docs(pandoc, root)
    except RuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"错误：无法执行 Pandoc：{exc}", file=sys.stderr)
        return 1

    for output in outputs:
        print(f"已生成：{output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
