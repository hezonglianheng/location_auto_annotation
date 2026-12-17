# encoding: utf8
"""启动阶段的语言/模型预检。

只做“读得到本地元数据”的检查，避免为了预检提前联网或下载模型：

- Stanza：模型目录已有 ``resources.json`` 时，校验请求语言、package 与处理器；
- spaCy：本地模型目录（显式路径、项目缓存、已安装包）存在时，校验模型声明语言。

真正下载前的兜底校验由 ``model_downloads.ensure_*`` 完成，两者共用
``stanza_language`` / ``spacy_language`` 的实现，错误类型一致。
"""

from __future__ import annotations

from pathlib import Path

from utils.settings import config
from utils.corpus import language_check
from syntax_backend.types import BackendSettings


def check(settings: BackendSettings) -> None:
    """按当前后端做一次轻量预检；未显式指定语言时直接返回。

    Raises:
        ModelLanguageMismatch: 本地元数据与输入语言明确不一致，或元数据自相矛盾。
    """
    if not settings.language_explicit:
        return
    raw = settings.language_tag or settings.iso_language
    if not raw:
        return
    parsed = language_check.parse_language(raw)
    backend = str(settings.backend or "").strip().lower()
    if backend == "stanza":
        _check_stanza(settings, parsed)
    elif backend == "spacy":
        _check_spacy(settings, parsed)


def _check_stanza(settings: BackendSettings, parsed: language_check.ParsedLanguage) -> None:
    model_dir = Path(settings.model_dir or config.STANZA_MODEL_DIR).expanduser()
    if not (model_dir / "resources.json").is_file():
        # 清单缺失时下载入口会先取清单再校验；这里不联网。
        return
    from syntax_backend.stanza_language import STANZA_PROCESSORS, check_language

    check_language(
        language_check.stanza_language_code(parsed),
        settings.language or None,
        model_dir=model_dir,
        package=settings.package or "default",
        processors=STANZA_PROCESSORS,
        allow_fetch=False,
    )


def _check_spacy(settings: BackendSettings, parsed: language_check.ParsedLanguage) -> None:
    expected = language_check.spacy_language_code(parsed)
    model = settings.model_name or parsed.profile.spacy_model
    raw = Path(model).expanduser()
    from syntax_backend.model_downloads import (
        _installed_spacy_model_dir,
        _is_spacy_model_dir,
    )

    if raw.is_dir():
        # 不完整目录交给下载入口报“模型目录不完整”，避免误报语言不一致。
        if _is_spacy_model_dir(raw):
            from syntax_backend.spacy_language import check_model_language

            check_model_language(raw, expected)
        return

    root = Path(settings.spacy_model_dir or config.SPACY_MODEL_DIR).expanduser()
    cached = root / model
    if _is_spacy_model_dir(cached):
        from syntax_backend.spacy_language import check_model_language

        check_model_language(cached, expected)
        return

    # 已安装为 Python 包时也提前检查；找不到完整模型则留给下载入口处理。
    installed = _installed_spacy_model_dir(model)
    if installed is not None:
        from syntax_backend.spacy_language import check_model_language

        check_model_language(installed, expected)
