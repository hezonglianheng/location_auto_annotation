# encoding: utf8
"""JSON5 文档：结构化数据 + 按路径保存的注释。

设计取舍
--------
项目现有的 ``json5`` 库只负责“数据”，不保留注释。本模块在它之上增加一个轻量
注释扫描器：注释按“下一个结构元素”的路径归属（文件头、对象键、数组下标、容器
尾部、文件尾）。表单修改后用同一份注释映射重新渲染，因此注释不会因为改一个字段
而丢失。

代价是表单保存会规范化排版（缩进、引号、尾逗号不保证与原文件逐字一致）。如果只
在预览里改注释、不动表单，则可以直接保存原文本，排版保持不变。
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import json5

PathKey = tuple[str | int, ...]


class Json5DocumentError(ValueError):
    """JSON5 无法解析或注释扫描失败。"""


def _reject_constant(value: str) -> Any:
    raise Json5DocumentError(f"配置中不允许 NaN/Infinity：{value}")


@dataclass
class CommentSet:
    """按路径归属的注释。"""

    leading: dict[PathKey, list[str]] = field(default_factory=dict)
    trailing: dict[PathKey, list[str]] = field(default_factory=dict)
    footer: list[str] = field(default_factory=list)

    def add_leading(self, path: PathKey, comments: Iterable[str]) -> None:
        items = [item for item in comments if item.strip()]
        if items:
            self.leading.setdefault(tuple(path), []).extend(items)

    def add_trailing(self, path: PathKey, comments: Iterable[str]) -> None:
        items = [item for item in comments if item.strip()]
        if items:
            self.trailing.setdefault(tuple(path), []).extend(items)

    def copy(self) -> CommentSet:
        return CommentSet(
            leading={path: list(items) for path, items in self.leading.items()},
            trailing={path: list(items) for path, items in self.trailing.items()},
            footer=list(self.footer),
        )


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str
    start: int
    end: int


def _scan(text: str) -> list[_Token]:
    """把 JSON5 切成结构/字符串/注释 token；不解释数值与标识符。"""
    tokens: list[_Token] = []
    i = 0
    length = len(text)
    while i < length:
        char = text[i]
        if char.isspace():
            i += 1
            continue
        if text.startswith("//", i):
            end = text.find("\n", i)
            if end < 0:
                end = length
            tokens.append(_Token("line_comment", text[i:end].rstrip("\r"), i, end))
            i = end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                raise Json5DocumentError("块注释 /* 未闭合")
            end += 2
            tokens.append(_Token("block_comment", text[i:end], i, end))
            i = end
            continue
        if char in "\"'":
            quote = char
            end = i + 1
            while end < length:
                if text[end] == "\\":
                    end += 2
                    continue
                if text[end] == quote:
                    end += 1
                    break
                end += 1
            else:
                raise Json5DocumentError("字符串未闭合")
            tokens.append(_Token("string", text[i:end], i, end))
            i = end
            continue
        if char in "{}[]:,":
            tokens.append(_Token("punct", char, i, i + 1))
            i += 1
            continue
        end = i
        while end < length:
            current = text[end]
            if current.isspace() or current in "{}[]:,":
                break
            if text.startswith("//", end) or text.startswith("/*", end):
                break
            end += 1
        if end == i:  # 理论上不会发生；避免死循环
            end += 1
        tokens.append(_Token("word", text[i:end], i, end))
        i = end
    tokens.append(_Token("eof", "", length, length))
    return tokens


def _decode_string(raw: str) -> str:
    try:
        value = json5.loads(raw)
    except Exception:  # noqa: BLE001 —— 键名解码失败时退回原文
        value = raw[1:-1] if len(raw) >= 2 else raw
    return value if isinstance(value, str) else str(value)


def _key_value(token: _Token) -> str:
    if token.kind == "string":
        return _decode_string(token.value)
    return token.value


class _CommentParser:
    """递归下降扫描 JSON5 结构，只记录注释与路径，不构造数据。"""

    def __init__(self, text: str) -> None:
        self.tokens = _scan(text)
        self.index = 0
        self.pending: list[str] = []
        self.comments = CommentSet()

    def parse(self) -> CommentSet:
        self._collect()
        if self._peek().kind == "punct" and self._peek().value in "{[":
            self._value(())
        else:
            self._flush_leading(())
            if self._peek().kind != "eof":
                self._consume()
        self._collect()
        if self.pending:
            self.comments.footer.extend(self.pending)
            self.pending.clear()
        return self.comments

    def _peek(self) -> _Token:
        return self.tokens[self.index]

    def _consume(self) -> _Token:
        token = self.tokens[self.index]
        self.index += 1
        return token

    def _collect(self) -> None:
        while self._peek().kind in {"line_comment", "block_comment"}:
            self.pending.append(self._consume().value)

    def _flush_leading(self, path: PathKey) -> None:
        if self.pending:
            self.comments.add_leading(path, self.pending)
            self.pending.clear()

    def _flush_trailing(self, path: PathKey) -> None:
        if self.pending:
            self.comments.add_trailing(path, self.pending)
            self.pending.clear()

    def _value(self, path: PathKey) -> None:
        self._collect()
        self._flush_leading(path)
        token = self._peek()
        if token.kind == "punct" and token.value == "{":
            self._object(path)
        elif token.kind == "punct" and token.value == "[":
            self._array(path)
        elif token.kind != "eof":
            self._consume()

    def _object(self, path: PathKey) -> None:
        self._consume()  # {
        while True:
            self._collect()
            token = self._peek()
            if token.kind == "eof":
                raise Json5DocumentError("对象未闭合")
            if token.kind == "punct" and token.value == "}":
                self._flush_trailing(path)
                self._consume()
                return
            if token.kind not in {"string", "word"}:
                # 非法/暂不支持的键；跳过以免死循环，后续 json5.loads 会给出正式错误
                self._consume()
                continue
            key = _key_value(self._consume())
            key_path = path + (key,)
            self._flush_leading(key_path)
            self._collect()
            if self._peek().kind == "punct" and self._peek().value == ":":
                self._consume()
            self._value(key_path)
            self._collect()
            token = self._peek()
            if token.kind == "punct" and token.value == ",":
                self._consume()
                continue
            if token.kind == "punct" and token.value == "}":
                self._flush_trailing(path)
                self._consume()
                return
            # 非法结构：交给 json5.loads 报错，这里只保证扫描能结束
            if token.kind != "eof":
                self._consume()

    def _array(self, path: PathKey) -> None:
        self._consume()  # [
        index = 0
        while True:
            self._collect()
            token = self._peek()
            if token.kind == "eof":
                raise Json5DocumentError("数组未闭合")
            if token.kind == "punct" and token.value == "]":
                self._flush_trailing(path)
                self._consume()
                return
            item_path = path + (index,)
            self._value(item_path)
            index += 1
            self._collect()
            token = self._peek()
            if token.kind == "punct" and token.value == ",":
                self._consume()
                continue
            if token.kind == "punct" and token.value == "]":
                self._flush_trailing(path)
                self._consume()
                return
            if token.kind != "eof":
                self._consume()


def _indent(level: int) -> str:
    return "    " * level


def _comment_lines(comment: str, level: int) -> list[str]:
    lines = comment.splitlines() or [comment]
    return [_indent(level) + line.strip() for line in lines if line.strip()]


def _literal(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float)):
        return json.dumps(value, ensure_ascii=False, allow_nan=False)
    raise TypeError(f"无法序列化的值类型：{type(value).__name__}")


def _render(
    value: Any,
    path: PathKey,
    level: int,
    comments: CommentSet,
    lines: list[str],
    *,
    prefix: str = "",
) -> None:
    for comment in comments.leading.get(path, ()):
        lines.extend(_comment_lines(comment, level))

    if isinstance(value, dict):
        if not value and not comments.trailing.get(path):
            lines.append(_indent(level) + prefix + "{}")
            return
        lines.append(_indent(level) + prefix + "{")
        items = list(value.items())
        for position, (key, item) in enumerate(items):
            child_path = path + (str(key),)
            child_prefix = _indent(level + 1) + json.dumps(str(key), ensure_ascii=False) + ": "
            _render(item, child_path, level + 1, comments, lines, prefix=child_prefix)
            if position < len(items) - 1:
                lines[-1] += ","
        for comment in comments.trailing.get(path, ()):
            lines.extend(_comment_lines(comment, level + 1))
        lines.append(_indent(level) + "}")
        return

    if isinstance(value, (list, tuple)):
        if not value and not comments.trailing.get(path):
            lines.append(_indent(level) + prefix + "[]")
            return
        lines.append(_indent(level) + prefix + "[")
        for position, item in enumerate(value):
            _render(item, path + (position,), level + 1, comments, lines, prefix=_indent(level + 1))
            if position < len(value) - 1:
                lines[-1] += ","
        for comment in comments.trailing.get(path, ()):
            lines.extend(_comment_lines(comment, level + 1))
        lines.append(_indent(level) + "]")
        return

    lines.append(_indent(level) + prefix + _literal(value))


def _fingerprint(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _identities(value: Any, index: int) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """返回（主身份，完整身份）。

    主身份用于同源条目的唯一候选回退；完整身份把整个对象纳入比较，避免
    “同 source 不同 backend”这类重复主键互相抢注释。
    """
    if isinstance(value, dict):
        for key in ("id", "RIGHT_ID", "key", "lemma"):
            item = value.get(key)
            if isinstance(item, str) and item:
                primary = (
                    ("lemma", item, str(value.get("pos", "")))
                    if key == "lemma"
                    else (key, item)
                )
                return primary, (primary, _fingerprint(value))
        for key in ("source", "suffix"):
            item = value.get(key)
            if isinstance(item, str) and item:
                primary = (key, item)
                return primary, (primary, _fingerprint(value))
        return ("index", index), ("index", index)
    if isinstance(value, (str, int, float, bool)) or value is None:
        identity = ("scalar", json.dumps(value, ensure_ascii=False, sort_keys=True))
        return identity, identity
    return ("index", index), ("index", index)


def remap_comments(
    comments: CommentSet,
    old_data: Any,
    new_data: Any,
) -> CommentSet:
    """按结构身份迁移注释；删除的子树注释丢弃，移动/重命名的子树跟随。

    数组优先用 ``id``/``RIGHT_ID``/``source``/``suffix``/``key``/``lemma`` 匹配；
    没有稳定标识的数组才退回下标。对象键在“恰好删除一个、新增一个”时视为重命名。
    """
    result = CommentSet(footer=list(comments.footer))

    def carry(old_path: PathKey, new_path: PathKey) -> None:
        if old_path in comments.leading:
            result.leading[new_path] = list(comments.leading[old_path])
        if old_path in comments.trailing:
            result.trailing[new_path] = list(comments.trailing[old_path])

    def walk(old_value: Any, new_value: Any, old_path: PathKey, new_path: PathKey) -> None:
        carry(old_path, new_path)
        if isinstance(old_value, dict) and isinstance(new_value, dict):
            old_keys = list(old_value)
            removed = [key for key in old_keys if key not in new_value]
            added = [key for key in new_value if key not in old_value]
            rename = (
                {removed[0]: added[0]}
                if len(removed) == 1 and len(added) == 1
                else {}
            )
            for key in old_keys:
                target_key = key if key in new_value else rename.get(key)
                if target_key is None:
                    continue
                walk(
                    old_value[key],
                    new_value[target_key],
                    old_path + (key,),
                    new_path + (target_key,),
                )
            return
        if isinstance(old_value, list) and isinstance(new_value, list):
            old_ids = [_identities(item, index) for index, item in enumerate(old_value)]
            new_ids = [_identities(item, index) for index, item in enumerate(new_value)]
            stable = any(primary[0] != "index" for primary, _full in old_ids + new_ids)
            mapping: dict[int, int] = {}
            used: set[int] = set()

            # 第一阶段：长度不变时，先保留“同一位置且完整结构相同”的项。
            # 这能避免把逐字改名时临时重复的 ID 误判成结构移动。
            if len(old_value) == len(new_value):
                for old_index, (_primary, full) in enumerate(old_ids):
                    if new_ids[old_index][1] == full:
                        mapping[old_index] = old_index
                        used.add(old_index)

            # 第二阶段：完整结构精确匹配，避免重复主键抢先消耗正确目标。
            for old_index, (_primary, full) in enumerate(old_ids):
                if old_index in mapping:
                    continue
                for new_index, (_new_primary, new_full) in enumerate(new_ids):
                    if new_index not in used and new_full == full:
                        mapping[old_index] = new_index
                        used.add(new_index)
                        break

            # 第三阶段：主身份唯一候选（例如只改了 backend/词性条件）。
            for old_index, (primary, _full) in enumerate(old_ids):
                if old_index in mapping:
                    continue
                candidates = [
                    new_index
                    for new_index, (new_primary, _new_full) in enumerate(new_ids)
                    if new_index not in used and new_primary == primary
                ]
                if len(candidates) == 1:
                    mapping[old_index] = candidates[0]
                    used.add(candidates[0])

            # 第四阶段：没有稳定标识、或长度不变的重命名，按下标回退。
            for old_index in range(len(old_ids)):
                if old_index in mapping:
                    continue
                if (
                    (not stable or len(old_value) == len(new_value))
                    and old_index < len(new_value)
                    and old_index not in used
                ):
                    mapping[old_index] = old_index
                    used.add(old_index)

            for old_index in sorted(mapping):
                target_index = mapping[old_index]
                walk(
                    old_value[old_index],
                    new_value[target_index],
                    old_path + (old_index,),
                    new_path + (target_index,),
                )

    walk(old_data, new_data, (), ())
    return result


def render_json5(data: Any, comments: CommentSet | None = None) -> str:
    """把数据渲染成 JSON5 文本，并按路径重新插入注释。"""
    comment_set = comments or CommentSet()
    lines: list[str] = []
    _render(data, (), 0, comment_set, lines)
    for comment in comment_set.footer:
        lines.extend(_comment_lines(comment, 0))
    return "\n".join(lines).rstrip() + "\n"


@dataclass(frozen=True)
class Json5Document:
    """一份 JSON5 文档的不可变快照。"""

    text: str
    data: Any
    comments: CommentSet

    @classmethod
    def from_text(cls, text: str) -> Json5Document:
        try:
            data = json5.loads(
                text,
                allow_duplicate_keys=False,
                parse_constant=_reject_constant,
            )
        except Json5DocumentError:
            raise
        except Exception as exc:
            raise Json5DocumentError(f"JSON5 解析失败：{exc}") from exc
        try:
            comments = _CommentParser(text).parse()
        except Json5DocumentError:
            raise
        except Exception as exc:
            raise Json5DocumentError(f"JSON5 注释扫描失败：{exc}") from exc
        return cls(text=text, data=data, comments=comments)

    @classmethod
    def from_data(cls, data: Any, comments: CommentSet | None = None) -> Json5Document:
        comment_set = comments.copy() if comments is not None else CommentSet()
        return cls(text=render_json5(data, comment_set), data=data, comments=comment_set)

    def with_data(self, data: Any, old_data: Any | None = None) -> Json5Document:
        comments = (
            remap_comments(self.comments, old_data, data)
            if old_data is not None
            else self.comments.copy()
        )
        return type(self).from_data(data, comments)

    def with_text(self, text: str) -> Json5Document:
        return type(self).from_text(text)
