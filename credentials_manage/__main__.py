"""python credentials_manage / python -m credentials_manage [子命令]。

与 extract / replace / annotate / evaluate 同一套入口约定：把项目根放进
sys.path 后用**绝对导入**取包内模块。这样 `python credentials_manage`、
`python credentials_manage/__main__.py` 与 `python -m credentials_manage`
行为完全一致。
"""
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None):
    # --help 只需要轻量 CLI：keyring 在 credentials 里延迟导入，配置内容也只在
    # 参数解析成功后才读，所以这里导入 cli 不会拉起 langchain / torch。
    from credentials_manage import cli

    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
