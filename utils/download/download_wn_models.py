"""按语言准备 Open Multilingual Wordnet（OMW）词网到项目内的 wn_data/。

默认语言取 ``language_check.DEFAULT_LANGUAGE``（中文），语言解析与 ``extract --language``
一致：ISO 639-3（cmn/eng/jpn），也接受 zh/en/ja、zh-hans、中文名等别名。资源计划
由 ``extract.lexeme_check.wordnet_resources`` 统一编排：目标语言词网 + 英文锚定词网 + CILI
跨语言索引，版本全部取 ``language_check.LANGUAGE_PROFILES`` / ``config.WORDNET_CILI_RESOURCE``
里的固定 spec（如 ``omw-cmn:2.0``、``cili:1.0``），不使用 ``latest``。

设计要点：

- **固定版本**：目标语言词网与英文锚定词网的版本来自 ``language_check.LANGUAGE_PROFILES``，
  跨语言索引来自 ``config.WORDNET_CILI_RESOURCE``；脚本不写死版本号或下载 URL。
- **离线导入**：有外网的机器下载完 ``downloads/`` 后，可把归档拷到目标机器，用
  ``--archive`` 导入；``--offline`` 则保证绝不联网，缺资源直接报错退出。
- **来源清单**：每次成功准备都会写 ``resources.json``（spec、候选 URL、缓存归档、
  实际导入的归档路径与 SHA-256、导入时间），便于论文复现与数据版本复核。
- **就绪校验**：不只看文件存在——还会跑一条「冒烟词 → ILI → 英文锚定 → 上位链」
  的语义探针（``WordNetGate.probe``），探针不受 role_lexeme 角色开关影响。
- **不做字节级续传**：``wn`` 只支持「完整缓存复用 + 失败重下」，这里仅对可恢复的
  网络错误做有限次退避重试，不假装支持 HTTP Range 断点续传。

示例：
    python -m utils.download.download_wn_models
    python -m utils.download.download_wn_models --language eng
    python -m utils.download.download_wn_models --language jpn --bundle
    python -m utils.download.download_wn_models --offline --data-dir D:\\wn --archive D:\\archives\\omw-cmn-2.0.tar.xz
    python -m utils.download.download_wn_models --check-only --offline
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
if __package__ in (None, "") and str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from utils.settings import config
from utils.corpus import language_check
from utils.corpus.corpus_metadata import (
    CorpusTypeValue,
    ProfileError,
    raw_corpus_type,
    resolve_profile,
)
from extract.lexeme_check import semantic_gate
from extract.lexeme_check import wordnet_resources as resources


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m utils.download.download_wn_models",
        description=__doc__.split("\n\n")[0],
    )
    parser.add_argument(
        "--language",
        default=language_check.DEFAULT_LANGUAGE,
        help=f"语料语言（ISO 639-3：cmn/eng/jpn，也接受 zh/en/ja、中文名），默认 {language_check.DEFAULT_LANGUAGE}",
    )
    def _corpus_type(value: str) -> CorpusTypeValue:
        try:
            return CorpusTypeValue(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    parser.add_argument(
        "--kind",
        default="localization",
        type=_corpus_type,
        help="读取哪个配置目录下的 role_lexeme.json5 校验根概念（目录名或旧别名），默认 localization",
    )
    parser.add_argument(
        "--data-dir",
        default=config.WORDNET_DATA_DIR,
        help=f"词网数据目录，默认 {config.WORDNET_DATA_DIR}",
    )
    parser.add_argument(
        "--bundle",
        action="store_true",
        help="额外下载整包 OMW（omw:2.0，含多种语言）；成员是否够用仍按目标语言计划校验",
    )
    parser.add_argument(
        "--archive",
        action="append",
        metavar="PATH",
        help="导入本地词网归档（可重复）；需要严格不联网时配合 --offline",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="离线模式：绝不联网，缺少资源时报错退出",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="只报告资源状态与语义探针，不下载、不导入、不写来源清单",
    )
    parser.add_argument(
        "--no-cili",
        action="store_true",
        help="资源计划中不包含 CILI 跨语言索引（cili:1.0）",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=2,
        help="单个资源下载失败后的重试次数，默认 2",
    )
    return parser.parse_args(argv)


def _print_status(status: resources.ResourceStatus) -> None:
    """按统一格式打印一个资源的就绪状态。"""
    mark = "就绪" if status.ready else "缺失"
    print(f"[{mark}] {status.spec}  {status.detail}".rstrip())


def _verify_semantics(kind: str, iso3: str, data_dir: Path) -> int:
    """用语义探针验证下载到的数据真的能跑通；返回 0 或错误码 2。

    探针只校验资源链路（ILI、英文锚定、上位边），不依赖 role_lexeme 的角色开关；
    资源准备/导入已经在前面完成，这里禁止下载、也不重新准备资源。
    """
    gate = semantic_gate.WordNetGate(
        kind,
        language=iso3,
        data_dir=data_dir,
        allow_download=False,
        prepare_resources=False,
        force_load=True,
    )
    print(f"[校验] 根概念 {len(gate.root_ilis)} 个 ILI")
    lemmas = resources.smoke_lemmas(iso3)
    if not lemmas:
        print("[校验] 该语言未登记冒烟词，跳过语义探针")
        return 0
    for lemma in lemmas:
        result = gate.probe(lemma, pos="n")
        if result.get("ok"):
            print(
                f"[校验] 冒烟 {lemma} -> ok"
                f"（ILI {result.get('ili') or '?'}，上位 {result.get('parent') or '?'}）"
            )
            continue
        print(
            f"错误：冒烟词 {lemma!r} 未通过语义探针"
            f"（reason={result.get('reason')}）",
            file=sys.stderr,
        )
        return 2
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    # 1. 语言/配置目录解析必须在创建目录、联网或写文件之前完成。
    try:
        iso3 = language_check.normalize_language(args.language)
        raw_kind = raw_corpus_type(args.kind)
        resolve_profile(ROOT_DIR, raw_kind)
    except (ValueError, ProfileError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    try:
        # 2. 生成资源计划：目标语言词网 + 英文锚定词网 + CILI。
        profile = language_check.language_profile(iso3)
        data_dir = resources.resolve_data_dir(args.data_dir)
        plan = resources.build_plan(profile, include_ili=not args.no_cili)

        # 3. 先让用户看到实际使用的目录与计划。
        print(f"数据目录：{data_dir}")
        print(f"计划：{', '.join(plan)}")

        # 4. 只检查：查询状态 + 语义探针；不下载、不导入、不写清单，也不建库建目录。
        if args.check_only:
            wn = resources.import_wn()
            resources.configure(wn, data_dir, create=False)
            statuses = [resources.status_of(wn, spec) for spec in plan]
            for status in statuses:
                _print_status(status)
            if args.bundle:
                print("[提示] --check-only 不下载整包；整包成员按目标语言计划校验")
            missing = [status.spec for status in statuses if not status.ready]
            if missing:
                print(
                    f"错误：缺少词网资源：{'、'.join(missing)}（数据目录 {data_dir}）",
                    file=sys.stderr,
                )
                return 2
            return _verify_semantics(args.kind, iso3, data_dir)

        # 5. 离线归档先导入，再进入下载/就绪校验。
        wn = resources.import_wn()
        imported: list[resources.ImportedArchive] = []
        if args.archive:
            imported = resources.import_archives(
                args.archive, data_dir, log=print, wn_module=wn
            )

        # 6. 整包只是分发方式：先取回整包，成员仍由下面的计划校验。
        if args.bundle:
            bundle, bundle_record = resources.ensure_bundle(
                resources.bundle_spec(profile),
                data_dir,
                offline=args.offline,
                retries=args.retries,
                log=print,
                wn_module=wn,
            )
            print(f"[整包] {bundle.spec}  {bundle.detail}")
            if bundle_record is not None:
                imported.append(bundle_record)

        # 7. 确保计划内资源全部就绪（离线时不联网）。
        statuses = resources.ensure(
            plan,
            data_dir,
            offline=args.offline,
            allow_download=True,
            retries=args.retries,
            log=print,
            wn_module=wn,
        )
        for status in statuses:
            _print_status(status)

        # 8. 语义探针：闸门禁止联网，探针失败即视为资源不可用。
        code = _verify_semantics(args.kind, iso3, data_dir)
        if code != 0:
            return code

        # 9. 写来源清单，记录本轮实际使用的 spec 与导入归档。
        path = resources.write_manifest(
            data_dir, statuses, imported=imported, wn_module=wn
        )
        print(f"来源清单：{path}")
        return 0

    # 10. 资源/语义/文件系统故障统一转成退出码 2，不吞掉原因。
    except (
        resources.WordNetResourceError,
        semantic_gate.SemanticGateUnavailable,
        OSError,
    ) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
