# encoding: utf8
"""可选 spaCy 后端。

真实中文模型默认 ``zh_core_web_sm``，首次实际加载时若本地
``spacy_models/<模型名>/`` 不存在会自动下载。senter 用于分句，最终分析复用
已分词 Doc，不再次调用 tokenizer。
"""

from __future__ import annotations

from typing import Any, Sequence

import numpy as np

from utils.corpus import language_check
from syntax_backend.alignment import canonicalize_tokens
from syntax_backend.model_downloads import ensure_spacy_model
from syntax_backend.types import (
    BackendSettings,
    LexicalToken,
    ParsedSentence,
    TaggedSentence,
    TextBlock,
    TokenizedSentence,
)

_SEGMENT_COMPONENTS = ("tok2vec", "senter")


class SpacyBackend:
    def __init__(self, settings: BackendSettings, *, nlp: Any | None = None):
        self.settings = settings
        self._nlp = nlp

    @property
    def nlp(self) -> Any:
        if self._nlp is None:
            try:
                import spacy
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError("无法导入 spacy；请先安装 spacy>=3.8,<3.9") from exc
            profile = language_check.language_profile(
                self.settings.iso_language or self.settings.language
            )
            model = self.settings.model_name or profile.spacy_model
            expected_language = None
            if self.settings.language_explicit:
                raw = self.settings.language_tag or self.settings.iso_language
                if raw:
                    expected_language = language_check.spacy_language_code(raw)
            try:
                model_path = ensure_spacy_model(
                    model,
                    self.settings.spacy_model_dir,
                    **(
                        {"expected_language": expected_language}
                        if expected_language
                        else {}
                    ),
                )
                self._nlp = spacy.load(str(model_path), disable=["ner"])
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(
                    f"加载 spaCy 模型 {model!r} 失败；可先运行 "
                    f"`python -m utils.download.download_spacy_models --model {model}` 准备模型：{exc}"
                ) from exc
        return self._nlp

    def signature_payload(self) -> dict[str, Any]:
        try:
            import spacy

            version = spacy.__version__
        except Exception:  # noqa: BLE001
            version = "unavailable"
        return {
            "backend": "spacy",
            "spacy_version": version,
            "model": self.settings.model_name,
            "iso_language": self.settings.iso_language,
        }

    def _run(self, doc: Any, names: Sequence[str]) -> Any:
        nlp = self.nlp
        for name in names:
            component = nlp.get_pipe(name)
            doc = component(doc)
        return doc

    def segment(self, blocks: Sequence[TextBlock]) -> list[TokenizedSentence]:
        nlp = self.nlp
        units: list[TokenizedSentence] = []
        for block in blocks:
            doc = nlp.make_doc(block.text)
            doc = self._run(doc, [name for name in _SEGMENT_COMPONENTS if _has_pipe(nlp, name)])
            if not doc.has_annotation("SENT_START"):
                # 部分语言的 spaCy 模型没有 senter；退回规则分句，而不是直接失败。
                try:
                    from spacy.pipeline import Sentencizer

                    doc = Sentencizer(
                        punct_chars=["。", "！", "？", "!", "?", ".", "\n"]
                    )(doc)
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(f"spaCy 分句失败（模型缺少 senter）：{exc}") from exc
            if not doc.has_annotation("SENT_START"):
                raise RuntimeError("spaCy 未产生句界")
            prepared = []
            for sentence_no, sent in enumerate(doc.sents):
                raw_tokens = [
                    token
                    for token in sent
                    if not token.is_space and len(token.text) > 0
                ]
                if raw_tokens:
                    prepared.append((sentence_no, raw_tokens))
            previous_end = 0
            for prepared_index, (sentence_no, raw_tokens) in enumerate(prepared):
                # 首句保留块前导空白，末句保留块尾部空白；中间空白归后一句，
                # 保证句文本拼接回 block.text，且 token 坐标相对本句原文。
                sentence_start = 0 if prepared_index == 0 else previous_end
                last_token = raw_tokens[-1]
                token_end = last_token.idx + len(last_token.text)
                sentence_end = (
                    len(block.text) if prepared_index == len(prepared) - 1 else token_end
                )
                previous_end = sentence_end
                tokens = tuple(
                    LexicalToken(
                        text=token.text,
                        start=token.idx - sentence_start,
                        end=token.idx + len(token.text) - sentence_start,
                        lemma=(token.lemma_ or None),
                    )
                    for token in raw_tokens
                )
                units.append(
                    TokenizedSentence(
                        source=block.source,
                        text=block.text[sentence_start:sentence_end],
                        article_span=(
                            block.article_span[0] + sentence_start,
                            block.article_span[0] + sentence_end,
                        ),
                        tokens=tokens,
                        sentence_no=sentence_no,
                    )
                )
        return units

    def tag(self, units: Sequence[TokenizedSentence]) -> list[TaggedSentence]:
        result: list[TaggedSentence] = []
        nlp = self.nlp
        for unit in units:
            doc = self._document(unit)
            names = _ordered_pipes(
                nlp,
                {"tok2vec", "tagger", "morphologizer", "attribute_ruler"},
            )
            doc = self._run(doc, names)
            if not doc.has_annotation("POS"):
                raise RuntimeError("spaCy 模型没有 tagger/morphologizer，无法提供初次 POS")
            result.append(
                TaggedSentence(
                    unit=unit,
                    upos=tuple(token.pos_ or "X" for token in doc),
                    xpos=tuple(token.tag_ or "" for token in doc),
                )
            )
        return result

    def parse(self, units: Sequence[TaggedSentence]) -> list[ParsedSentence]:
        result: list[ParsedSentence] = []
        nlp = self.nlp
        for tagged in units:
            doc = self._document(tagged.unit, tagged=tagged)
            names = _ordered_pipes(
                nlp,
                {"tok2vec", "attribute_ruler", "lemmatizer", "parser"},
            )
            doc = self._run(doc, names)
            if not doc.has_annotation("DEP"):
                raise RuntimeError("spaCy 模型没有 parser，无法提供依存分析")
            words = [token for token in doc]
            if len(words) != len(tagged.unit.tokens):
                raise RuntimeError("spaCy 分析结果长度与 token 数不一致")
            lexical = []
            for index, (token, lexical_token) in enumerate(zip(words, tagged.unit.tokens)):
                lexical.append(
                    {
                        "text": lexical_token.text,
                        "start": lexical_token.start,
                        "end": lexical_token.end,
                        "upos": token.pos_ or "X",
                        "xpos": token.tag_ or "",
                        "lemma": token.lemma_ or lexical_token.text,
                        "head": token.head.i,
                        "dep": token.dep_ or "dep",
                        "annotation_source": "spacy",
                    }
                )
            tokens = canonicalize_tokens(tagged.unit.text, lexical, source="spacy")
            result.append(
                ParsedSentence(text=tagged.unit.text, tokens=tokens, analysis_signature="")
            )
        return result

    def _document(self, unit: TokenizedSentence, *, tagged: TaggedSentence | None = None) -> Any:
        from spacy.attrs import LEMMA, POS, TAG
        from spacy.tokens import Doc

        words = [token.text for token in unit.tokens]
        doc = Doc(self.nlp.vocab, words=words, spaces=[""] * len(words))
        attrs: list[int] = [POS, TAG]
        has_lemma = any(token.lemma for token in unit.tokens)
        if has_lemma:
            attrs.append(LEMMA)
        array = np.zeros((len(words), len(attrs)), dtype="uint64")
        if tagged is not None:
            for row, (upos, xpos) in enumerate(zip(tagged.upos, tagged.xpos)):
                array[row, 0] = doc.vocab.strings.add(upos)
                array[row, 1] = doc.vocab.strings.add(xpos)
        if has_lemma:
            lemma_col = attrs.index(LEMMA)
            for row, token in enumerate(unit.tokens):
                array[row, lemma_col] = doc.vocab.strings.add(token.lemma or token.text)
        doc.from_array(attrs, array)
        return doc


def _has_pipe(nlp: Any, name: str) -> bool:
    try:
        nlp.get_pipe(name)
    except Exception:  # noqa: BLE001
        return False
    return True


def _ordered_pipes(nlp: Any, names: set[str]) -> list[str]:
    """按模型实际管线顺序挑选组件，兼容 tagger / morphologizer 两种词性来源。"""
    return [name for name in nlp.pipe_names if name in names]
