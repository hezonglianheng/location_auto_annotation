"""python extract / python -m extract [原 sentence_extract.py 参数]。"""
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv=None):
    from extract import cli

    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
