# encoding: utf8
"""python -m config_editor [参数]。"""

import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from config_editor import cli

    raise SystemExit(cli.main())
