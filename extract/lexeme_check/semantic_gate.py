# encoding: utf8
"""多语言语义角色闸门：Open Multilingual Wordnet（OMW）。

设计要点：

- 语义后端只回答「这个角色的 lemma 能否沿上位关系到达配置允许的根概念」；
- 需要校验哪些角色、允许哪些词网根概念，全部来自各语料类型目录下的
  ``role_lexeme.json5``，本模块不再写死角色或义原类型；
- 查询一律使用句法后端给出的 **lemma**（而不是原词），并按语言选择词网；
- ``PROPN`` / ``PRON`` 在配置的 ``skip_upos`` 中时跳过校验（专名/代词不依赖词网）；
- 词网查不到词条时按 ``oov`` 策略处理：默认 ``uncertain``——记为疑惑并放行，
  只有「查到了义项但没有命中允许的根概念」才判为不合格；
- 词网/数据/关系依赖故障抛 ``SemanticGateUnavailable``，属于工程故障，必须中止本轮，
  不能伪装成 OOV 或普通语义不通过。
"""

from __future__ import annotations

import importlib
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import json5

from utils.settings import config
from utils.corpus import language_check
from utils.corpus.corpus_metadata import corpus_type_dir_name, normalize_corpus_type
from extract.lexeme_check import wordnet_resources

# 兼容旧调用方：原先的 HowNet 异常名仍可用，但语义已泛化为「语义闸门不可用」。
class SemanticGateUnavailable(RuntimeError):
    """语义资源不可用（缺依赖、词网未下载、数据库/关系损坏等）。

    这是工程故障，调用方必须中止本轮，不能静默当作「没有义项」。
    """


HowNetUnavailable = SemanticGateUnavailable


class SemanticConfigError(ValueError):
    """``role_lexeme.json5`` 非法；启动阶段直接失败，不静默降级。"""


class RoleQuery(str):
    """语义查询对象：既是原词字符串，也携带 lemma / upos / language。

    继承 ``str`` 是为了兼容既有 ``gate.check("词")`` 调用与测试桩；
    新代码应通过 ``.lemma`` 取值，确保查询的是词形还原后的形式。
    """

    __slots__ = ("lemma", "upos", "language")

    def __new__(
        cls,
        word: Any,
        *,
        lemma: str | None = None,
        upos: str | None = None,
        language: str | None = None,
    ) -> "RoleQuery":
        text = str(word or "").strip()
        obj = super().__new__(cls, text)
        obj.lemma = str(lemma).strip() if lemma else text
        obj.upos = str(upos or "").strip().upper()
        obj.language = language
        return obj

    @property
    def word(self) -> str:
        """原词（表面形式），仅用于证据输出，不用于词网查询。"""
        return str(self)


@dataclass(frozen=True)
class LexemeRoot:
    """一个词网根概念选择器（按英文 lemma + 词性解析）。"""

    lemma: str
    pos: str = "n"


@dataclass(frozen=True)
class RolePolicy:
    """单个语义角色的校验政策。"""

    role: str
    enabled: bool
    concepts: tuple[str, ...] = ()
    roots: tuple[LexemeRoot, ...] = ()
    skip_upos: frozenset[str] = frozenset()
    oov: str = config.SEMANTIC_OOV_POLICY
    pos: str | None = "n"

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "concepts": list(self.concepts),
            "omw_roots": [f"{root.lemma}:{root.pos}" for root in self.roots],
            "skip_upos": sorted(self.skip_upos),
            "oov": self.oov,
            "pos": self.pos,
        }


@dataclass(frozen=True)
class SemanticPolicy:
    """一份 ``role_lexeme.json5`` 的解析结果。"""

    kind: str
    version: int
    path: Path
    concepts: dict[str, dict[str, Any]]
    roles: dict[str, RolePolicy]

    def role(self, name: str) -> RolePolicy | None:
        return self.roles.get(name)


def _reject_constant(value: str) -> Any:
    raise SemanticConfigError(f"配置中不允许 NaN/Infinity：{value}")


def _load_json5(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SemanticConfigError(f"无法读取语义配置 {path}：{exc}") from exc
    try:
        return json5.loads(text, allow_duplicate_keys=False, parse_constant=_reject_constant)
    except SemanticConfigError:
        raise
    except Exception as exc:  # noqa: BLE001 —— 统一转成配置错误，附路径
        raise SemanticConfigError(f"解析 JSON5 失败 {path}：{exc}") from exc


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SemanticConfigError(f"{where} 必须是对象，实际是 {type(value).__name__}")
    return value


def _string_list(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    if not isinstance(value, (list, tuple)):
        raise SemanticConfigError(f"{where} 必须是字符串或字符串数组")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise SemanticConfigError(f"{where} 的每一项必须是非空字符串")
        result.append(item.strip())
    return tuple(dict.fromkeys(result))


def _parse_roots(value: Any, where: str) -> tuple[LexemeRoot, ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise SemanticConfigError(f"{where} 必须是非空数组")
    roots: list[LexemeRoot] = []
    for index, item in enumerate(value):
        item_where = f"{where}[{index}]"
        if isinstance(item, str):
            if not item.strip():
                raise SemanticConfigError(f"{item_where} 必须是非空字符串")
            roots.append(LexemeRoot(lemma=item.strip(), pos="n"))
            continue
        obj = _mapping(item, item_where)
        unknown = set(obj) - {"lemma", "pos"}
        if unknown:
            raise SemanticConfigError(
                f"{item_where} 含未知字段 {sorted(unknown)}；只允许 lemma/pos"
            )
        lemma = obj.get("lemma")
        if not isinstance(lemma, str) or not lemma.strip():
            raise SemanticConfigError(f"{item_where}.lemma 必须是非空字符串")
        pos = obj.get("pos", "n")
        if not isinstance(pos, str) or not pos:
            raise SemanticConfigError(f"{item_where}.pos 必须是非空字符串")
        roots.append(LexemeRoot(lemma=lemma.strip(), pos=pos))
    return tuple(roots)


def _parse_concepts(value: Any, where: str) -> dict[str, dict[str, Any]]:
    raw = _mapping(value, where)
    if not raw:
        raise SemanticConfigError(f"{where} 不能为空")
    concepts: dict[str, dict[str, Any]] = {}
    for name, body in raw.items():
        if not isinstance(name, str) or not name:
            raise SemanticConfigError(f"{where} 的概念名必须是非空字符串")
        body_obj = _mapping(body, f"{where}.{name}")
        unknown = set(body_obj) - {"omw", "hownet"}
        if unknown:
            raise SemanticConfigError(
                f"{where}.{name} 含未知字段 {sorted(unknown)}；只允许 omw/hownet"
            )
        omw = _mapping(body_obj.get("omw"), f"{where}.{name}.omw")
        roots = _parse_roots(omw.get("roots"), f"{where}.{name}.omw.roots")
        hownet = body_obj.get("hownet")
        if hownet is not None:
            hownet = _mapping(hownet, f"{where}.{name}.hownet")
            _string_list(hownet.get("roots"), f"{where}.{name}.hownet.roots")
        concepts[name] = {"omw_roots": roots, "hownet": hownet or {}}
    return concepts


def _canonical_kind(kind: str | None, path: str | Path | None = None) -> str:
    """配置目录名规范化：别名 -> 目录名，自定义目录名原样保留。"""
    raw: str | None = kind
    if raw is None and path is not None:
        raw = corpus_type_dir_name(path)
    if raw is None:
        raw = ""
    try:
        return normalize_corpus_type(raw)
    except ValueError:
        return str(raw).strip()


def load_role_lexeme(path: str | Path, *, kind: str | None = None) -> SemanticPolicy:
    """读取并严格校验一份 ``role_lexeme.json5``。"""
    policy_path = Path(path)
    data = _mapping(_load_json5(policy_path), str(policy_path))
    unknown = set(data) - {"version", "concepts", "roles"}
    if unknown:
        raise SemanticConfigError(
            f"{policy_path} 含未知顶层字段 {sorted(unknown)}；只允许 version/concepts/roles"
        )
    version = data.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise SemanticConfigError(f"{policy_path}.version 必须是 >=1 的整数")
    concepts = _parse_concepts(data.get("concepts"), f"{policy_path}.concepts")
    roles_raw = _mapping(data.get("roles"), f"{policy_path}.roles")

    roles: dict[str, RolePolicy] = {}
    for name, body in roles_raw.items():
        if name not in ("figure", "ground", "event"):
            raise SemanticConfigError(
                f"{policy_path}.roles 含未知角色 {name!r}；只允许 figure/ground/event"
            )
        where = f"{policy_path}.roles.{name}"
        obj = _mapping(body, where)
        unknown = set(obj) - {"enabled", "any_of", "skip_upos", "oov", "pos"}
        if unknown:
            raise SemanticConfigError(
                f"{where} 含未知字段 {sorted(unknown)}；"
                "只允许 enabled/any_of/skip_upos/oov/pos"
            )
        enabled = obj.get("enabled", True)
        if not isinstance(enabled, bool):
            raise SemanticConfigError(f"{where}.enabled 必须是布尔值")
        concept_names = _string_list(obj.get("any_of"), f"{where}.any_of")
        skip_upos = frozenset(
            item.upper() for item in _string_list(
                obj.get("skip_upos", sorted(config.SEMANTIC_SKIP_UPOS)),
                f"{where}.skip_upos",
            )
        )
        oov = obj.get("oov", config.SEMANTIC_OOV_POLICY)
        if oov not in ("uncertain", "reject"):
            raise SemanticConfigError(f"{where}.oov 只允许 uncertain/reject")
        pos = obj.get("pos", "n")
        if pos is not None and pos not in ("n", "v", "a", "r", "s"):
            raise SemanticConfigError(f"{where}.pos 只允许 n/v/a/r/s 或 null")
        roots: list[LexemeRoot] = []
        for concept in concept_names:
            if concept not in concepts:
                raise SemanticConfigError(
                    f"{where}.any_of 引用了未定义概念 {concept!r}；"
                    f"已定义：{sorted(concepts)}"
                )
            roots.extend(concepts[concept]["omw_roots"])
        if enabled and not roots:
            raise SemanticConfigError(f"{where} 已启用但没有可用的词网根概念")
        roles[name] = RolePolicy(
            role=name,
            enabled=enabled,
            concepts=concept_names,
            roots=tuple(roots),
            skip_upos=skip_upos,
            oov=oov,
            pos=pos,
        )

    if "figure" not in roles:
        raise SemanticConfigError(f"{policy_path}.roles 必须声明 figure")
    return SemanticPolicy(
        kind=_canonical_kind(kind, policy_path),
        version=version,
        path=policy_path,
        concepts=concepts,
        roles=roles,
    )


_POLICY_CACHE: dict[tuple[str, str, int], SemanticPolicy] = {}


def load_role_lexeme_cached(path: str | Path, *, kind: str | None = None) -> SemanticPolicy:
    """按路径 + 规范目录名 + mtime 缓存；不同身份的同路径文件不串用。"""
    policy_path = Path(path)
    try:
        mtime = policy_path.stat().st_mtime_ns
    except OSError as exc:
        raise SemanticConfigError(f"找不到语义配置 {policy_path}：{exc}") from exc
    canonical_kind = _canonical_kind(kind, policy_path)
    key = (str(policy_path.resolve()), canonical_kind, mtime)
    cached = _POLICY_CACHE.get(key)
    if cached is None:
        cached = load_role_lexeme(policy_path, kind=canonical_kind)
        _POLICY_CACHE[key] = cached
    return cached


def _role_lexeme_path_for(kind: str) -> Path:
    canonical = normalize_corpus_type(kind)
    path = config.role_lexeme_path(canonical)
    resolved = Path(path)
    if not resolved.is_absolute():
        resolved = Path(config._PROJECT_ROOT) / resolved
    return resolved


def default_role_policy(kind: str, role: str) -> RolePolicy | None:
    """按配置目录名读取默认 ``role_lexeme.json5`` 中的角色政策。

    自定义目录走 ``config_files/<目录>/extract/role_lexeme.json5``；文件缺失时由
    ``load_role_lexeme_cached`` 报错，绝不回退到其他目录。
    """
    canonical = normalize_corpus_type(kind)
    return load_role_lexeme_cached(_role_lexeme_path_for(canonical), kind=canonical).role(role)


def policy_snapshot(kind: str) -> dict[str, Any]:
    """当前语义口径的可序列化快照，供语料与日志留痕。"""
    canonical = normalize_corpus_type(kind)
    resolved = _role_lexeme_path_for(canonical)
    policy = load_role_lexeme_cached(resolved, kind=canonical)
    return {
        "kind": policy.kind,
        "version": policy.version,
        "path": policy.path.as_posix(),
        "provider": "wordnet",
        "language_lexicons": {
            iso3: profile.wn_lexicon for iso3, profile in language_check.LANGUAGE_PROFILES.items()
        },
        "anchor_lexicon": config.WORDNET_ANCHOR_LEXICON,
        "roles": {name: spec.as_dict() for name, spec in policy.roles.items()},
        "verb_filtering": bool(policy.roles.get("event") and policy.roles["event"].enabled),
        "reference_filtering": bool(
            policy.roles.get("ground") and policy.roles["ground"].enabled
        ),
    }


def roots_text(kind: str, role: str) -> str:
    """角色允许的根概念的人类可读文本（用于拒绝明细）。"""
    spec = default_role_policy(kind, role)
    if spec is None or not spec.roots:
        return "（未配置）"
    return "、".join(sorted({f"{root.lemma}.{root.pos}" for root in spec.roots}))


def _ili_id(synset: Any) -> str | None:
    ili = getattr(synset, "ili", None)
    # wn 1.x 的 ``Synset.ili`` 直接返回 ILI 字符串（如 "i90002"）；
    # 兼容未来可能的对象形式。
    if isinstance(ili, str):
        return ili or None
    value = getattr(ili, "id", None)
    return str(value) if value else None


def _synset_label(synset: Any) -> str:
    """给路径证据用的可读标签；优先 lemma，其次 synset id。"""
    try:
        lemmas = synset.lemmas()
    except Exception:  # noqa: BLE001 —— 仅影响证据文本
        lemmas = ()
    if lemmas:
        name = str(lemmas[0])
        return name[:120]
    return str(getattr(synset, "id", "?"))


def _lookup_root_synsets(wordnet: Any, lemma: str, pos: str) -> list[Any]:
    """按英文 lemma 查根概念义项，兼容下划线/连字符写法。

    配置沿用了 Princeton WordNet 的下划线写法（``physical_entity``），而 OMW 2.0
    的 WN-LMF 数据把多词 lemma 存成空格分词形式（``physical entity``），且没有
    填充 ``normalized_form``，所以 ``wn`` 不会自动把两者视为同一词。先按原样查，
    查不到再把 ``_``/``-`` 换成空格重试。
    """
    synsets = list(wordnet.synsets(lemma, pos=pos))
    if synsets:
        return synsets
    relaxed = lemma.replace("_", " ").replace("-", " ").strip()
    if relaxed and relaxed != lemma:
        synsets = list(wordnet.synsets(relaxed, pos=pos))
    return synsets


class WordNetGate:
    """基于 Open Multilingual Wordnet 的语义闸门。

    构造时会按语言 + 配置自动准备词网（缺包则下载），并解析根概念。
    ``kind`` 决定读取哪份 ``role_lexeme.json5``（localization/direction）。
    """

    provider_name = "wordnet"

    def __init__(
        self,
        kind: str,
        *,
        language: str | None = None,
        policy: SemanticPolicy | None = None,
        lexicon: str | None = None,
        anchor_lexicon: str | None = None,
        data_dir: str | Path | None = None,
        wn_module: Any | None = None,
        ensure_resources: bool = True,
        allow_download: bool = True,
        prepare_resources: bool = True,
        force_load: bool = False,
        profile_dir: str | Path | None = None,
    ) -> None:
        self.kind = _canonical_kind(kind)
        self.language = language_check.normalize_language(language or language_check.DEFAULT_LANGUAGE)
        profile = language_check.language_profile(self.language)
        if policy is None:
            if profile_dir is not None:
                path = Path(profile_dir) / "extract" / config.ROLE_LEXEME_FILENAME
            else:
                path = _role_lexeme_path_for(self.kind)
            policy = load_role_lexeme_cached(path, kind=self.kind)
        self.policy = policy
        self.lexicon = lexicon or profile.wn_lexicon
        self.expand_lexicon = anchor_lexicon or profile.wn_expand
        self.data_dir = Path(data_dir or config.WORDNET_DATA_DIR).expanduser()
        self.allow_download = allow_download
        self.prepare_resources = prepare_resources
        self._wn_module = wn_module
        self._wordnet: Any | None = None
        self._anchor_wordnet: Any | None = None
        self._root_cache: dict[tuple[tuple[str, str], ...], tuple[frozenset[str], frozenset[str]]] = {}
        self._root_ilis: frozenset[str] = frozenset()
        self._root_ids: frozenset[str] = frozenset()
        self._word_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._word_cache_limit = int(config.SEMANTIC_WORD_CACHE_MAX_SIZE)
        self._max_nodes = int(config.SEMANTIC_ANCESTOR_CACHE_MAX_SIZE)
        self._enabled_roles = tuple(
            role for role in self.policy.roles.values() if role.enabled
        )
        # 全部角色关闭时默认不加载词网；但资源就绪校验（force_load）仍要能探针。
        if ensure_resources and (self._enabled_roles or force_load):
            self._ensure_loaded()

    # ------------------------------------------------------------------
    # 资源准备
    # ------------------------------------------------------------------

    @property
    def wn(self) -> Any:
        if self._wn_module is None:
            try:
                self._wn_module = importlib.import_module("wn")
            except Exception as exc:  # noqa: BLE001 —— 缺依赖是环境问题
                raise SemanticGateUnavailable(
                    f"无法导入 wn（Open Multilingual Wordnet 客户端）：{exc!r}"
                ) from exc
        return self._wn_module

    @property
    def root_ilis(self) -> frozenset[str]:
        """已启用角色解析出的根概念 ILI 集合（只读，供就绪校验与日志使用）。"""
        return self._root_ilis

    def _ensure_loaded(self) -> None:
        wn = self.wn
        try:
            self.data_dir = wordnet_resources.configure(
                wn, self.data_dir, create=self.prepare_resources
            )
            if self.prepare_resources:
                wordnet_resources.ensure(
                    (self.lexicon, self.expand_lexicon),
                    self.data_dir,
                    allow_download=self.allow_download,
                    log=print,
                    wn_module=wn,
                )
        except wordnet_resources.WordNetResourceError as exc:
            raise SemanticGateUnavailable(str(exc)) from exc
        try:
            self._wordnet = wn.Wordnet(
                lexicon=self.lexicon,
                expand=(
                    self.expand_lexicon
                    if self.expand_lexicon and self.expand_lexicon != self.lexicon
                    else None
                ),
            )
            # 根概念统一在英文锚定词网中解析，再用 ILI 跨语言比较。
            self._anchor_wordnet = wn.Wordnet(lexicon=self.expand_lexicon or self.lexicon)
        except Exception as exc:  # noqa: BLE001
            raise SemanticGateUnavailable(
                f"加载词网失败（lexicon={self.lexicon!r}, "
                f"expand={self.expand_lexicon!r}）：{exc!r}"
            ) from exc
        # 启动时校验所有启用角色的根概念，缺配置立即失败。
        for spec in self._enabled_roles:
            self._roots_for(spec)
        self._root_ilis = frozenset().union(
            *(value[0] for value in self._root_cache.values())
        ) if self._root_cache else frozenset()
        self._root_ids = frozenset().union(
            *(value[1] for value in self._root_cache.values())
        ) if self._root_cache else frozenset()

    def _roots_for(self, spec: RolePolicy) -> tuple[frozenset[str], frozenset[str]]:
        """解析并缓存某个角色的根概念集合；不同角色绝不共用并集。"""
        key = tuple((root.lemma, root.pos) for root in spec.roots)
        cached = self._root_cache.get(key)
        if cached is not None:
            return cached
        anchor = self._anchor_wordnet
        if anchor is None:
            raise SemanticGateUnavailable("词网尚未加载，无法解析根概念")
        ili_ids: set[str] = set()
        root_ids: set[str] = set()
        missing: list[str] = []
        for root in spec.roots:
            try:
                synsets = _lookup_root_synsets(anchor, root.lemma, root.pos)
            except Exception as exc:  # noqa: BLE001
                raise SemanticGateUnavailable(
                    f"查询根概念 {root.lemma!r} 失败：{exc!r}"
                ) from exc
            if not synsets:
                missing.append(f"{root.lemma}:{root.pos}")
                continue
            for synset in synsets:
                ili = _ili_id(synset)
                if ili:
                    ili_ids.add(ili)
                else:
                    root_ids.add(str(getattr(synset, "id", "")))
        if missing:
            raise SemanticGateUnavailable(
                f"角色 {spec.role!r} 的根概念在锚定词网中不存在："
                + "、".join(sorted(set(missing)))
            )
        if not ili_ids and not root_ids:
            raise SemanticGateUnavailable(
                f"角色 {spec.role!r} 没有解析出任何根概念"
            )
        value = (
            frozenset(ili_ids),
            frozenset(item for item in root_ids if item),
        )
        self._root_cache[key] = value
        return value

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def role_policy(self, role: str) -> RolePolicy | None:
        return self.policy.role(role)

    def check_role(self, role: str, query: str | RoleQuery) -> dict[str, Any]:
        """按角色政策检查一个 lemma；返回可直接 JSON 序列化的证据。"""
        spec = self.policy.role(role)
        if spec is None or not spec.enabled:
            return {
                "ok": None,
                "reason": "not_checked",
                "role": role,
                "provider": self.provider_name,
                "language": self.language,
            }
        query = query if isinstance(query, RoleQuery) else RoleQuery(
            query, language=self.language
        )
        upos = query.upos.upper()
        if upos and upos in spec.skip_upos:
            return {
                "ok": True,
                "reason": "upos_exempt",
                "role": role,
                "provider": self.provider_name,
                "language": self.language,
                "lemma": query.lemma,
                "upos": upos,
                "skipped": True,
                "uncertain": False,
                "path": [],
            }
        lemma = (query.lemma or str(query)).strip()
        prefix = {"figure": "target", "ground": "reference"}.get(role, role)
        if not lemma:
            return self._uncertain_or_reject(
                spec, role, prefix, lemma, upos, reason="empty_lemma"
            )
        cache_key = (
            role,
            lemma,
            upos,
            spec.pos,
            tuple((root.lemma, root.pos) for root in spec.roots),
            self.lexicon,
            spec.oov,
        )
        cached = self._word_cache.get(cache_key)
        if cached is not None:
            self._word_cache.move_to_end(cache_key)
            return dict(cached)
        result = self._check_lemma(spec, role, prefix, lemma, upos)
        self._word_cache[cache_key] = result
        while len(self._word_cache) > self._word_cache_limit:
            self._word_cache.popitem(last=False)
        return dict(result)

    def _base(self, role: str, lemma: str, upos: str) -> dict[str, Any]:
        return {
            "role": role,
            "provider": self.provider_name,
            "language": self.language,
            "lexicon": self.lexicon,
            "lemma": lemma,
            "upos": upos,
            "skipped": False,
        }

    def _uncertain_or_reject(
        self,
        spec: RolePolicy,
        role: str,
        prefix: str,
        lemma: str,
        upos: str,
        *,
        reason: str,
    ) -> dict[str, Any]:
        if spec.oov == "reject":
            return self._base(role, lemma, upos) | {
                "ok": False,
                "reason": f"{prefix}_no_sense",
                "uncertain": False,
                "sense_id": None,
                "synset_id": None,
                "ili": None,
                "lexeme": None,
                "sememe": None,
                "root": None,
                "path": [],
            }
        return self._base(role, lemma, upos) | {
            "ok": True,
            "reason": "uncertain_no_lexeme",
            "uncertain": True,
            "sense_id": None,
            "synset_id": None,
            "ili": None,
            "lexeme": None,
            "sememe": None,
            "root": None,
            "path": [],
            "detail": reason,
        }

    def _check_lemma(
        self, spec: RolePolicy, role: str, prefix: str, lemma: str, upos: str
    ) -> dict[str, Any]:
        wordnet = self._wordnet
        if wordnet is None:
            raise SemanticGateUnavailable("词网尚未加载")
        try:
            synsets = wordnet.synsets(lemma, pos=spec.pos)
        except Exception as exc:  # noqa: BLE001 —— 数据库/关系异常是工程故障
            raise SemanticGateUnavailable(
                f"查询词网词条 {lemma!r} 失败：{exc!r}"
            ) from exc
        if not synsets:
            return self._uncertain_or_reject(
                spec, role, prefix, lemma, upos, reason="no_lexeme"
            )

        root_ilis, root_ids = self._roots_for(spec)
        first = synsets[0]
        first_id = str(getattr(first, "id", ""))
        first_ili = _ili_id(first)
        crosses_anchor = self.expand_lexicon and self.expand_lexicon != self.lexicon
        for synset in synsets:
            # OMW 的非英语词网往往只提供词条与 ILI 链接；上位关系由英文锚定词网提供。
            # 先在锚定词网中按 ILI 找到同一概念再上溯，避免依赖 expand 的 *INFERRED* 占位。
            candidates = [synset]
            ili = _ili_id(synset)
            if crosses_anchor and ili and self._anchor_wordnet is not None:
                try:
                    anchored = self._anchor_wordnet.synsets(ili=ili)
                except Exception as exc:  # noqa: BLE001 —— 关系/索引异常是工程故障
                    raise SemanticGateUnavailable(
                        f"按 ILI {ili!r} 查询锚定词网失败：{exc!r}"
                    ) from exc
                if anchored:
                    candidates = list(anchored)
            for candidate in candidates:
                match = self._ancestor_match(candidate, root_ilis, root_ids)
                if match is not None:
                    label, path = match
                    return self._base(role, lemma, upos) | {
                        "ok": True,
                        "reason": "ok",
                        "uncertain": False,
                        "sense_id": str(getattr(synset, "id", "")),
                        "synset_id": str(getattr(synset, "id", "")),
                        "ili": _ili_id(synset),
                        "lexeme": label,
                        "sememe": label,
                        "root": label,
                        "path": path,
                    }
        return self._base(role, lemma, upos) | {
            "ok": False,
            "reason": f"{prefix}_not_physical",
            "uncertain": False,
            "sense_id": first_id,
            "synset_id": first_id,
            "ili": first_ili,
            "lexeme": _synset_label(first),
            "sememe": _synset_label(first),
            "root": None,
            "path": [],
            "detail": f"lemma={lemma!r} 有词网义项，但没有义项到达允许的根概念",
        }

    def _ancestor_match(
        self, synset: Any, root_ilis: frozenset[str], root_ids: frozenset[str]
    ) -> tuple[str, list[str]] | None:
        """沿 hypernym 上溯，返回 (命中根标签, 路径) 或 None。"""
        start_ili = _ili_id(synset)
        if start_ili and start_ili in root_ilis:
            label = _synset_label(synset)
            return label, [label]
        start_id = str(getattr(synset, "id", ""))
        if start_id and start_id in root_ids:
            label = _synset_label(synset)
            return label, [label]

        queue: deque[tuple[Any, list[str]]] = deque([(synset, [_synset_label(synset)])])
        seen: set[str] = set()
        visited = 0
        while queue and visited < self._max_nodes:
            node, path = queue.popleft()
            node_key = str(getattr(node, "id", "")) or _synset_label(node)
            if node_key in seen:
                continue
            seen.add(node_key)
            visited += 1
            try:
                parents = node.hypernyms()
            except Exception as exc:  # noqa: BLE001 —— 关系损坏属于工程故障
                raise SemanticGateUnavailable(
                    f"读取 {node_key!r} 的上位关系失败：{exc!r}"
                ) from exc
            for parent in parents:
                parent_ili = _ili_id(parent)
                parent_id = str(getattr(parent, "id", ""))
                parent_label = _synset_label(parent)
                next_path = path + [parent_label]
                if (parent_ili and parent_ili in root_ilis) or (
                    parent_id and parent_id in root_ids
                ):
                    return parent_label, next_path
                queue.append((parent, next_path))
        return None

    # ------------------------------------------------------------------
    # 资源探针（与角色政策无关）
    # ------------------------------------------------------------------

    def probe(self, lemma: str, *, pos: str | None = "n") -> dict[str, Any]:
        """验证「lemma → ILI → 英文锚定 → 上位边」这条资源链路真的能跑通。

        与 :meth:`check_role` 不同，这里不经过角色政策：不受 ``skip_upos``、角色
        开关、OOV 策略或「启用了哪些根概念」影响。它回答的是「下载到的词网数据
        是否可用」，因此即使 policy 一个角色都没启用也应当能跑。

        必需条件：源义项带 ILI、非英语词网能按该 ILI 在英文锚定词网找到对应义项、
        该义项至少有一条上位边并且上位关系可读。根概念是否可达由闸门构造时
        （:meth:`_roots_for`）单独校验，不在这里重复。
        """
        wordnet = self._wordnet
        if wordnet is None:
            raise SemanticGateUnavailable("词网尚未加载，无法执行语义探针")
        text = str(lemma or "").strip()
        base: dict[str, Any] = {
            "provider": self.provider_name,
            "language": self.language,
            "lexicon": self.lexicon,
            "lemma": text,
        }
        if not text:
            return base | {"ok": False, "reason": "empty_lemma", "path": []}
        try:
            synsets = wordnet.synsets(text, pos=pos)
        except Exception as exc:
            raise SemanticGateUnavailable(f"探针查询 {text!r} 失败：{exc!r}") from exc
        if not synsets:
            return base | {"ok": False, "reason": "no_lexeme", "path": []}

        crosses_anchor = bool(
            self.expand_lexicon and self.expand_lexicon != self.lexicon
        )
        saw_ili = False
        saw_anchor = False
        saw_edge = False
        for synset in synsets:
            ili = _ili_id(synset)
            if not ili:
                continue  # 没有 ILI 就无法参与跨语言对齐
            saw_ili = True
            node = synset
            if crosses_anchor:
                try:
                    anchored = self._anchor_wordnet.synsets(ili=ili)
                except Exception as exc:
                    raise SemanticGateUnavailable(
                        f"探针按 ILI {ili!r} 查询锚定词网失败：{exc!r}"
                    ) from exc
                if not anchored:
                    continue
                saw_anchor = True
                node = anchored[0]
            try:
                parents = node.hypernyms()
            except Exception as exc:
                raise SemanticGateUnavailable(
                    f"探针读取 {ili!r} 的上位关系失败：{exc!r}"
                ) from exc
            if not parents:
                continue
            saw_edge = True
            path = [_synset_label(node), _synset_label(parents[0])]
            # 再读一层，确认关系表不是只有个别孤立边。
            try:
                grandparents = parents[0].hypernyms()
            except Exception as exc:
                raise SemanticGateUnavailable(
                    f"探针继续上溯 {ili!r} 失败：{exc!r}"
                ) from exc
            if grandparents:
                path.append(_synset_label(grandparents[0]))
            return base | {
                "ok": True,
                "reason": "ok",
                "ili": ili,
                "parent": path[1],
                "path": path,
            }
        if not saw_ili:
            reason = "no_ili"
        elif crosses_anchor and not saw_anchor:
            reason = "no_anchor_match"
        elif not saw_edge:
            reason = "no_hypernym"
        else:  # pragma: no cover —— 逻辑上不可达
            reason = "no_plumbing"
        return base | {"ok": False, "reason": reason, "path": []}

    # ------------------------------------------------------------------
    # 兼容旧接口
    # ------------------------------------------------------------------

    def _as_query(self, word: Any) -> RoleQuery:
        if isinstance(word, RoleQuery):
            return word
        return RoleQuery(word, language=self.language)

    def check(self, word: Any) -> dict[str, Any]:
        """参照物检查（localization.ground）。"""
        return self.check_role("ground", self._as_query(word))

    def check_located(self, word: Any) -> dict[str, Any]:
        """目标物检查（localization.figure）。"""
        return self.check_role("figure", self._as_query(word))

    def check_target(self, word: Any) -> dict[str, Any]:
        """趋向动词目标物检查（direction.figure）。"""
        return self.check_role("figure", self._as_query(word))


__all__ = [
    "HowNetUnavailable",
    "LexemeRoot",
    "RolePolicy",
    "RoleQuery",
    "SemanticConfigError",
    "SemanticGateUnavailable",
    "SemanticPolicy",
    "WordNetGate",
    "default_role_policy",
    "load_role_lexeme",
    "load_role_lexeme_cached",
    "policy_snapshot",
    "roots_text",
]
