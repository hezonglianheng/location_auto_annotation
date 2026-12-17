# encoding: utf8
"""语言输入的校验与转换（ISO 639 / BCP 47 / 项目别名）。

原先分散在 ``config.py`` 中的语言解析逻辑独立到本模块：config 只保留模型、
后端与词网资源等配置数据，这里负责把命令行/配置里的语言写法解析成项目内部
的 ISO 639-3 键，并给出 Stanza / spaCy / 词网所需的语言代码。

依赖方向固定为 ``language_check -> config``：本模块只读取
``config.WORDNET_ANCHOR_LEXICON`` 作为语言档案的默认扩展词网。``config``
不得反向导入本模块，否则会形成循环导入。
"""

from dataclasses import dataclass

from utils.settings import config
DEFAULT_LANGUAGE = "cmn"
"""默认语言（ISO 639-3）：普通话。"""


@dataclass(frozen=True)
class LanguageProfile:
    """一种语言在句法后端、spaCy 与词网之间的映射。"""

    iso3: str
    label: str
    stanza_code: str
    spacy_model: str
    spacy_lang: str
    wn_lexicon: str
    wn_expand: str = config.WORDNET_ANCHOR_LEXICON


LANGUAGE_PROFILES: dict[str, LanguageProfile] = {
    "cmn": LanguageProfile(
        iso3="cmn",
        label="中文（普通话）",
        stanza_code="zh-hans",
        spacy_model="zh_core_web_sm",
        spacy_lang="zh",
        wn_lexicon="omw-cmn:2.0",
    ),
    "eng": LanguageProfile(
        iso3="eng",
        label="English",
        stanza_code="en",
        spacy_model="en_core_web_sm",
        spacy_lang="en",
        wn_lexicon="omw-en:2.0",
    ),
    "jpn": LanguageProfile(
        iso3="jpn",
        label="日本語",
        stanza_code="ja",
        spacy_model="ja_core_news_sm",
        spacy_lang="ja",
        wn_lexicon="omw-ja:2.0",
    ),
}
"""中/英/日语言转换表；键为 ISO 639-3。新增语言时在这里补一项即可。"""

LANGUAGE_ALIASES: dict[str, str] = {
    # 可直接编辑的“用户写法 → 标准语言标签”别名表。
    # 键会被统一成小写、下划线转连字符后查找；值必须是 langcodes 可解析的
    # BCP 47 标签或 ISO 639 代码。新增项目内别名时只改这里即可，
    # 后端语言代码仍由 LANGUAGE_PROFILES 决定。
    #
    # 中文：cmn/zho/zh 都指向普通话；zh-Hans/zh-Hant 保留书写系统。
    "cmn": "cmn",
    "zh": "zh",
    "zho": "zh",
    "chi": "zh",
    "zh-hans": "zh-Hans",
    "zh-cn": "zh-CN",
    "zh-sg": "zh-SG",
    "zh-hant": "zh-Hant",
    "zh-tw": "zh-TW",
    "zh-hk": "zh-HK",
    "chinese": "zh",
    "中文": "cmn",
    "汉语": "cmn",
    "普通话": "cmn",
    # 英文
    "eng": "en",
    "en": "en",
    "english": "en",
    "英文": "en",
    "英语": "en",
    # 日文
    "jpn": "ja",
    "ja": "ja",
    "jp": "ja",
    "japanese": "ja",
    "日文": "ja",
    "日语": "ja",
    "日本語": "ja",
}
"""用户输入的语言别名；键为小写写法，值为标准语言标签。

后续增删语言写法只改这一张表，不需要改解析逻辑。
"""

_CHINESE_LANGUAGE_CODES = frozenset({"zh", "zho", "chi", "cmn"})


@dataclass(frozen=True)
class ParsedLanguage:
    """一次语言输入的解析结果。"""

    iso3: str
    """项目内部语言键（ISO 639-3）。"""
    script: str | None
    """ISO 15924 书写系统代码，例如 ``Hans`` / ``Hant``；非中文通常为 None。"""
    tag: str
    """规范化的 BCP 47 标签，例如 ``zh-Hant`` / ``en-US``。"""
    raw: str
    """用户原始输入。"""
    profile: LanguageProfile
    """对应的项目语言档案。"""


def _language_class():
    """延迟导入 langcodes，避免只读配置时加载额外依赖。"""
    from langcodes import Language

    return Language


def _normalize_script(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    return raw[:1].upper() + raw[1:].lower()


def _canonical_tag(language) -> str:
    try:
        return str(language)
    except Exception:  # noqa: BLE001 - 仅用于展示，失败时退回空串
        return ""


def parse_language(value: str | None = None) -> ParsedLanguage:
    """把命令行/配置里的语言写法解析成结构化结果。

    支持 ISO 639-1/2/3、BCP 47（``zh-Hans``、``zh-CN``、``en-US``）、
    项目 ``LANGUAGE_ALIASES`` 中的别名。项目的“支持语言”仍以
    ``LANGUAGE_PROFILES`` 为准：能识别但未配置的语言（例如 ``fr``）会报错。

    Raises:
        ValueError: 无法识别、不是合法语言标签，或不在项目支持范围内。
    """
    Language = _language_class()
    raw = str(value if value is not None else "").strip()
    if not raw:
        raw = DEFAULT_LANGUAGE
    key = raw.replace("_", "-").lower()
    tag = LANGUAGE_ALIASES.get(key, raw)
    try:
        language = Language.get(tag)
    except Exception as exc:
        raise ValueError(
            f"不支持的语言 {value!r}；可用 ISO 639-3："
            + "、".join(sorted(LANGUAGE_PROFILES))
            + "（也接受 zh/en/ja、zh-Hans、zh-TW、en-US 等写法）"
        ) from exc
    if not language.is_valid():
        raise ValueError(
            f"语言标签 {value!r} 不是合法的 BCP 47/ISO 639 代码；可用 ISO 639-3："
            + "、".join(sorted(LANGUAGE_PROFILES))
        )

    base = str(language.language or "").lower()
    if base in _CHINESE_LANGUAGE_CODES:
        iso3 = "cmn"
        script = _normalize_script(language.script)
        if script is None:
            # 中文语言代码本身不带简繁；用 CLDR likely-subtags 从地区推断，
            # 推断不到时按项目默认的简体处理。
            try:
                script = _normalize_script(language.maximize().script)
            except (LookupError, ValueError):
                script = None
        script = script or "Hans"
    else:
        try:
            iso3 = str(language.to_alpha3())
        except LookupError as exc:
            raise ValueError(f"语言 {value!r} 缺少 ISO 639-3 代码") from exc
        script = _normalize_script(language.script)

    profile = LANGUAGE_PROFILES.get(iso3)
    if profile is None:
        raise ValueError(
            f"语言 {value!r}（{iso3}）不在项目支持范围内；当前支持："
            + "、".join(f"{key}（{item.label}）" for key, item in LANGUAGE_PROFILES.items())
        )
    return ParsedLanguage(
        iso3=iso3,
        script=script,
        tag=_canonical_tag(language),
        raw=raw,
        profile=profile,
    )


def stanza_language_code(value: str | ParsedLanguage | None = None) -> str:
    """返回 Stanza 资源代码；中文按书写系统选择简/繁模型。"""
    parsed = value if isinstance(value, ParsedLanguage) else parse_language(value)
    if parsed.iso3 == "cmn":
        return "zh-hant" if (parsed.script or "").lower() == "hant" else "zh-hans"
    return parsed.profile.stanza_code


def spacy_language_code(value: str | ParsedLanguage | None = None) -> str:
    """返回 spaCy 语言类标识（``zh`` / ``en`` / ``ja``）。"""
    parsed = value if isinstance(value, ParsedLanguage) else parse_language(value)
    return parsed.profile.spacy_lang


def normalize_language(value: str | None) -> str:
    """把命令行/配置里的语言写法归一成 ISO 639-3（空值报错）。

    与 ``language_profile`` / ``parse_language`` 不同：这两个接口允许空值并回退
    默认语言，本函数保持严格校验，避免调用方漏传语言时被静默当成中文。

    Raises:
        ValueError: 语言为空或不在支持列表里；在下载任何资源前就失败。
    """
    if value is None or not str(value).strip():
        raise ValueError("语言不能为空；可用：" + "、".join(sorted(LANGUAGE_PROFILES)))
    return parse_language(value).iso3


def language_profile(value: str | None = None) -> LanguageProfile:
    """返回语言档案；None 或空值退回 ``DEFAULT_LANGUAGE``。"""
    return parse_language(value or DEFAULT_LANGUAGE).profile
