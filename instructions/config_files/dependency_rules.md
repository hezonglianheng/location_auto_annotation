# 依存规则文件编写说明（`dependency_rules.json5`）

[项目说明](../../README.md) · [文档导航](../../README.md#文档导航) · [配置体系总览](README.md) · [语义角色词网配置编写说明](role_lexeme.md)

本文面向**规则编写者**，说明 `config_files/<语料类型>/extract/dependency_rules.json5` 的字段、语义、校验约束与排错方法。内容以当前实现为准：

- `extract/role_extract/rule_config.py`：JSON5 解析、字段校验、`kind` 推导、词表自动发现；
- `extract/role_extract/dependency_rules.py`：规则编译成 spaCy `DependencyMatcher`、锚点 `ORTH` 覆盖、完整匹配优先；
- `extract/role_extract/spatial_selection.py`：按规则/变体顺序回退与词网语义确认。

如果实现与本文不一致，**以代码为准**，并请同步更新本文。

---

## 1. 文件位置、语料类型与词表

### 1.1 目录决定语料类型，文件里不写 `kind`

规则文件固定命名为 `dependency_rules.json5`，放在：

```
config_files/localization/extract/dependency_rules.json5   # 方位词
config_files/direction/extract/dependency_rules.json5      # 趋向动词
```

加载时 `kind` 由**规则文件所在目录名**推导（`_derive_kind`，目录名取自 `corpus_type_dir_name`）：

- 目录名是 `localization` / `direction`（或 `loc`、`dir` 等旧别名，经 `normalize_corpus_type` 归一）时，`kind` 就是该配置目录名；现行布局 `config_files/<配置目录>/extract/` 会跳过固定的 `extract` 层再取配置目录名；
- 其他合法配置目录名（如自定义的 `english_loc`）也会原样成为 `kind`，执行入口同样接受；非法目录名（路径字符、保留名、旧别名冲突等）会被 `normalize_corpus_type` / 执行入口拒绝。

因此：

- **不要在文件里写 `kind`**。当前实现既不读取它，也不会因它报错，但写了没有任何效果，容易误导后来者。
- 文件移动目录会改变 `kind`，进而改变 `role_lexeme.json5` 的语义检查策略，复制规则时务必确认目标目录。

### 1.2 同目录必须恰好一份可用词表（新布局为 `vocab.json5`）

锚点词表**不能**在规则文件里指定路径，而是自动从规则文件所在目录发现（现行布局即 `config_files/<配置目录>/extract/`，规则与词表必须同在该目录）：

- 只扫描规则文件的**直接父目录**，不递归、不回退项目根或当前工作目录；
- 新布局统一使用 `vocab.json5`；为兼容尚未迁移的自定义配置，若没有 `vocab.json5` 而同目录只有唯一一份旧版 `*_vocab.json5`，仍会读取；
- `vocab.json5` 与任何 `*_vocab.json5` 并存、或旧版词表多于一份时直接报错，绝不静默择一；
- 没有任何可用词表 → 报错「规则 … 所在目录没有 `vocab.json5` 词表」；
- 词表内容必须是 **JSON5 字符串数组**，每项为非空字符串；重复项按首次出现去重；空数组会报错「锚点词表为空」。
- 词表里的词是**分词后精确匹配的 token 文本**（`token.text`），不是子串、不是前缀。多字词（如 `上面`）必须能被分词器切成一个 token；若实际会被切成多个 token，应在词表里收录切分后的形式，或用该配置目录下的分词修正表（`split_rules.json5`；默认表不存在时按空配置运行，不自动生成）调整切分。

```json5
// config_files/direction/extract/vocab.json5
[
    "上", "下", "进", "出", "过", "回", "来", "去",
]
```

词表同时决定两件事：

1. 锚点发现：句子里 `token.text ∈ 词表` 且通过 `anchors.upos` / `anchors.xpos` 过滤的 token 才是锚点；
2. 匹配：编译时会把 `anchor` 节点的 `RIGHT_ATTRS.ORTH` **强制覆盖**为 `{"IN": [词表全部词]}`，所以规则作者不需要（也不应该）在 anchor 上另写 `ORTH`。

> 旧 LTP 链路与 `*_expressions.json5` 规则已经移除。`dependency_rules.json5` 没有 `vocab_file` 字段；`anchors` 下写 `vocab_file` 不会生效，词表只能靠「同目录 `vocab.json5`（兼容唯一旧版 `*_vocab.json5`）」确定。

### 1.3 加载、校验与编译时机

- `load_rule_set(path)`：读 JSON5、做结构校验、发现词表、计算 `rule_hash`。**不加载任何 NLP 模型**。
- `DependencyRuleEngine(rule_set, backend, vocab)` 构造时才把规则编译进 `DependencyMatcher(validate=True)`。因此有些错误（如 `LEFT_ID` 引用了尚未定义的节点、节点里拼错键名、非法 `REL_OP`）会在编译阶段才暴露，而不是 `load_rule_set` 阶段。
- `rule_hash` 覆盖规则内容与词表文件哈希，写入提取输出的 manifest（`rules[].hash`）用于追溯「这批结果用的是哪份规则/词表」；它不是句法分析缓存的键（分析缓存按文本与后端设置复用，改规则不需要重跑句法分析）。

---

## 2. 顶层结构

顶层只能是对象，当前读取的键只有 `anchors` 与 `backends`：

| 路径 | 必填 | 类型 | 说明 |
| --- | --- | --- | --- |
| `anchors` | 是 | 对象 | 锚点约束；见 §3 |
| `backends` | 是 | 对象 | 至少一个后端；键只能是 `stanza` / `spacy`；见 §4 |

约束与注意：

- 顶层出现 `roles` 会被明确拒绝（旧格式遗留）：「不再支持顶层 roles；请把 required 写回各 variant.roles 的角色对象」。
- 其他未知顶层键目前被忽略。不要因此依赖它们；尤其不要写 `kind`、`anchors.vocab_file`，也不要期待任何「自动回退」字段。
- JSON5 允许 `//` 注释、尾逗号；但**不允许重复键**（`allow_duplicate_keys=False`），也不允许 `NaN` / `Infinity`。

最小骨架（只有必备字段）：

```json5
{
    "anchors": {},
    "backends": {
        "stanza": {
            "rules": [
                {
                    "id": "my_rule",
                    "variants": [
                        {
                            "id": "my_variant",
                            "pattern": [
                                {"RIGHT_ID": "anchor", "RIGHT_ATTRS": {}},
                                {
                                    "LEFT_ID": "anchor",
                                    "REL_OP": ">",
                                    "RIGHT_ID": "figure",
                                    "RIGHT_ATTRS": {"DEP": "nsubj"},
                                },
                            ],
                            "roles": {
                                "figure": {"node": "figure", "required": true},
                                "ground": {"node": null, "required": false},
                                "event": {"node": null, "required": false},
                            },
                        },
                    ],
                },
            ],
        },
    },
}
```

（只配了一个后端，因此只能在该后端上运行；见 §4。）

---

## 3. `anchors`：锚点

```json5
"anchors": {
    "upos": ["VERB"],   // 可省略、可空数组、也可写成单个字符串
    "xpos": [],         // 同上
}
```

| 字段 | 作用 | 取值 |
| --- | --- | --- |
| `upos` | 锚点 token 的 **UPOS**（粗粒度词性）必须命中其中之一 | 字符串或字符串数组；空数组/省略 = 不限 |
| `xpos` | 锚点 token 的 **XPOS**（语言/树库特有细粒度词性）必须命中其中之一 | 字符串或字符串数组；空数组/省略 = 不限 |

语义：

- 同一字段内是 **OR**（`["NOUN","PROPN"]` 表示二者之一）；
- 两个字段之间是 **AND**（都非空时必须同时满足）；
- **空数组或省略**表示该维度不限；写成 `null` 也等价于省略；
- 写成单个字符串时按一个元素的集合处理（如 `"upos": "VERB"`），此时必须是有效标签；写空字符串 `""` **不会**被当作不限，而是一个永远无法命中的标签，会把所有锚点过滤掉——宁可不写也不要写空串；数组元素必须是非空字符串（`[""]` 会直接报错）；
- 词表命中是前提，`upos` / `xpos` 是附加过滤。

实现细节（写规则时容易踩）：

- `find_anchors` 用 `token.pos_` 对 `upos`、用 `token.tag_` 对 `xpos` 做过滤。对 Stanza 和 spaCy 两个后端，项目构造的 `Doc` 都把后端 `upos` 写进 `POS`、`xpos` 写进 `TAG`（`syntax_backend/spacy_bridge.py`），所以 `TAG`/`xpos` 在两个后端都表示「细粒度词性」，不是 UPOS。
- `anchors.upos` / `xpos` 只在**锚点发现**阶段生效；匹配阶段不会再用它们过滤。若还想在匹配阶段约束锚点，可在 `anchor` 节点的 `RIGHT_ATTRS` 里写 `POS` / `TAG`（`ORTH` 除外，它会被词表覆盖）。
- 锚点词表里的词可能有多重词性。例如 `上` 既可能是方位词也可能是动词；如果 `upos` 为空，动词用法的 `上` 也会成为锚点，需要靠结构规则与词网过滤。direction 配置的 `extract/dependency_rules.json5` 在 `anchors` 中设置 `"upos": ["VERB"]`，正是为了排除方位词用法的 `上` / `下`。

---

## 4. `backends`：按后端分支，**没有自动回退**

```json5
"backends": {
    "stanza": { "rules": [ ... ] },
    "spacy":  { "rules": [ ... ] },
}
```

| 路径 | 必填 | 说明 |
| --- | --- | --- |
| `backends` | 是 | 至少配置一个后端 |
| `backends.<name>` | — | 键只允许 `stanza`、`spacy`（`SUPPORTED_BACKENDS`）；其他名字直接报错 |
| `backends.<name>.rules` | 是 | 非空数组 |

要点：

- 运行时**只使用当前后端**对应的分支（`RuleSet.rules_for(backend)`）。当前后端是 `spacy` 时，即使只配了 `stanza` 规则，也**不会**回退去用 Stanza 规则，而是报错「规则 … 没有为后端 'spacy' 配置规则；已配置：['stanza']」。
- 想同时支持两个后端，就必须写两份 `rules`。两个分支的规则 id 可以相同（`localization` 里两边都有 `locality_nominal_modifier`），也可以完全不同。
- 两个后端的标签体系可能不同，**不能简单复制**：
  - Stanza 中文模型输出 UD v2 风格依存标签（`obj`、`root`、`nmod`、`acl:relcl` 等）；
  - 项目当前使用的 spaCy 中文模型输出 OntoNotes 风格标签（`dobj`、`ROOT`、`nsubjpass`、`auxpass`、`name`、`neg` 等）。
  同一份规则直接复制到另一分支，常见结果是「结构明明对，却完全不命中」。
- 规则 id 的唯一性范围是**同一个后端内部**；不同后端可以重名。variant id 的唯一性范围是**同一条 rule 内部**。

现有例子（`config_files/direction/extract/dependency_rules.json5`）就体现了差异：Stanza 分支的 `ground` 写 `{"IN": ["obj", "iobj", "obl"]}`，spaCy 分支写成 `{"IN": ["obj", "dobj", "iobj", "obl"]}`，把 spaCy 的 `dobj` 也纳入。

---

## 5. `rules` 与 `variants`：数组顺序就是优先级

```json5
"rules": [
    {
        "id": "locality_nominal_modifier",
        "variants": [
            {"id": "..._single", "pattern": [ ... ], "roles": { ... }},
            {"id": "..._double", "pattern": [ ... ], "roles": { ... }},
        ],
    },
    { "id": "locality_in_small_clause", "variants": [ ... ] },
]
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `rules[].id` | 是 | 非空字符串；同一后端内唯一 |
| `rules[].variants` | 是 | 非空数组 |
| `variants[].id` | 是 | 非空字符串；同一 rule 内唯一 |
| `variants[].pattern` | 是 | 非空数组；见 §6 |
| `variants[].roles` | 是 | 对象；必须声明 `figure`；见 §7 |

顺序语义（务必理解）：

- 数组下标就是 `rule_order` / `variant_order`，**没有单独的 priority 字段**。
- 选择时按下标从小到大尝试：先规则 0 的所有变体，再规则 1……；同一规则内先变体 0，再变体 1……
- 某个锚点一旦有候选通过语义检查即停止，后面的规则/变体不再尝试。因此「更具体、更可靠」的规则应放在前面，「兜底/宽松」的规则放在后面。
- 变体顺序也影响「完整匹配优先」之外的取舍：同一锚点下，靠前的变体先被检查。

---

## 6. `pattern`：依赖模式

### 6.1 节点四键

`pattern` 是节点对象数组，每个节点描述一个 token 及其与已定义节点的关系：

| 键 | 必填 | 说明 |
| --- | --- | --- |
| `RIGHT_ID` | 是 | 本节点的唯一名字（非空字符串） |
| `RIGHT_ATTRS` | 否 | 本节点要匹配的 token 属性；省略或 `null` 等价 `{}`（匹配任意 token） |
| `LEFT_ID` | 除首节点外必填 | 已在前文定义过的节点名；引用未定义名字会在编译期报错 |
| `REL_OP` | 除首节点外必填 | 左右节点的依存/位置关系；见 §6.4 |

硬性规则：

- **恰好一个**节点的 `RIGHT_ID` 为 `"anchor"`（加载器检查数量；0 个或多个都报错）。
- 节点名不能重复。
- 一个节点必须先作为 `RIGHT_ID` 出现，之后才能作为 `LEFT_ID` 被引用。加载器不检查这一点，但 spaCy 编译时会失败，所以按「anchor 在最前，其余节点从已定义节点向外扩展」书写。
- `anchor` 节点建议写在数组第一位，且只写 `RIGHT_ID` + `RIGHT_ATTRS`。spaCy 要求**首节点**只含这两键（首节点带 `LEFT_ID`/`REL_OP` 会编译失败），但不要求首节点必须叫 `anchor`；把 anchor 放第一位是项目约定，便于阅读，也避免「首节点被当成锚点」的误解。
- `REL_OP`、`LEFT_ID` 拼错或缺失，通常也在编译期报错，而不是加载期。

### 6.2 `RIGHT_ATTRS` 常用键

`RIGHT_ATTRS` 的值就是 spaCy token pattern，常用键：

| 键 | 对应 token 属性 | 在本项目中的含义 |
| --- | --- | --- |
| `ORTH` | `token.orth_`（精确文本） | 精确词形；**anchor 上会被词表覆盖**，其他节点可用 |
| `POS` | `token.pos_` | **UPOS**（UD 粗粒度词性），如 `NOUN`、`VERB` |
| `TAG` | `token.tag_` | **XPOS**（语言/树库特有细粒度词性），如 `NN`、`VV`、`PN` |
| `DEP` | `token.dep_` | **DEPREL**（该节点到它自己 head 的依存关系），如 `nsubj`、`nmod:poss` |
| `LEMMA` | `token.lemma_` | 词元 |

语义区分（最常混的三项）：

- `POS` 是 **UPOS**，跨语言、粗粒度，取值见 §10.1；
- `TAG` 是 **XPOS**，由具体模型/树库决定，**不是 UPOS**。写 `"TAG": "NOUN"` 基本不会命中；用 `POS` 表达 UPOS。
- `DEP` 是**依存关系标签**，精确字符串匹配，包括子类型（`nmod` 与 `nmod:poss` 是两个不同字符串）。

补充：

- 属性值区分大小写；`POS`/`DEP` 用模型实际输出的字符串。
- matcher 支持的其他 token 属性（`LOWER`、`IS_PUNCT` 等）也能写，但本项目规则以 `ORTH`/`POS`/`TAG`/`DEP`/`LEMMA` 为主，避免引入与中文分词无关的假设。
- 标签值**不会**在加载阶段对照 UD 清单校验。写错（例如在 spaCy 分支把 `nsubjpass` 写成 UD 的 `nsubj:pass`，或反过来）不会报错，只会永远匹配不到。

### 6.3 `IN` / `NOT_IN` / `REGEX` 写法

单值：

```json5
{"POS": "VERB"}
{"DEP": "nsubj"}
```

集合（字段内 OR）：

```json5
{"POS": {"IN": ["NOUN", "PROPN", "PRON"]}}
{"DEP": {"IN": ["obj", "iobj", "obl"]}}
{"DEP": {"NOT_IN": ["punct", "dep"]}}
```

正则（作用于**单个 token** 的该属性字符串）：

```json5
{"TAG": {"REGEX": "^(NN|VV)"}}
{"LEMMA": {"REGEX": "^[一二三四五六七八九十]+$"}}
```

注意：

- `REGEX` 匹配的是单个 token 的属性值，不是整句文本；
- 集合与正则都是精确字符串层面的操作，`"IN": ["nmod"]` **不会**匹配 `nmod:poss`；
- 同一条边上的多个条件（如 `POS` 与 `DEP` 同时写）是 AND。

### 6.4 `REL_OP` 全表（以 spaCy DependencyMatcher 为准）

记 `LEFT_ID = A`、`RIGHT_ID = B`。表中「左/右」指节点在 `LEFT_ID` / `RIGHT_ID` 中的位置，不是语序。

| REL_OP | 语义（A 与 B 的关系） |
| --- | --- |
| `>` | A 是 B 的直接 head（B 是 A 的直接依存子节点） |
| `<` | A 是 B 的直接 dependent（B 是 A 的直接 head） |
| `>>` | A 是 B 的祖先：沿 head→dep 方向从 A 可到达 B（任意层级） |
| `<<` | A 是 B 的后代：沿 dep→head 方向从 A 可到达 B（任意层级） |
| `.` | A 紧邻在 B 之前（`A.i == B.i - 1`），且在同一依存树内 |
| `.*` | A 在 B 之前（`A.i < B.i`），且在同一依存树内 |
| `;` | A 紧邻在 B 之后（`A.i == B.i + 1`），且在同一依存树内 |
| `;*` | A 在 B 之后（`A.i > B.i`），且在同一依存树内 |
| `$+` | B 是 A 的右紧邻兄弟（同一 head，`A.i == B.i - 1`） |
| `$-` | B 是 A 的左紧邻兄弟（同一 head，`A.i == B.i + 1`） |
| `$++` | B 是 A 的右侧兄弟（同一 head，`A.i < B.i`） |
| `$--` | B 是 A 的左侧兄弟（同一 head，`A.i > B.i`） |
| `>+` | B 是 A 的右紧邻孩子（A 是 B 的 head，`A.i == B.i - 1`） |
| `>-` | B 是 A 的左紧邻孩子（A 是 B 的 head，`A.i == B.i + 1`） |
| `>++` | B 是 A 的右侧孩子（A 是 B 的 head，`A.i < B.i`） |
| `>--` | B 是 A 的左侧孩子（A 是 B 的 head，`A.i > B.i`） |
| `<+` | B 是 A 的右紧邻父节点（A 是 B 的 child，`A.i == B.i - 1`） |
| `<-` | B 是 A 的左紧邻父节点（A 是 B 的 child，`A.i == B.i + 1`） |
| `<++` | B 是 A 的右侧父节点（A 是 B 的 child，`A.i < B.i`） |
| `<--` | B 是 A 的左侧父节点（A 是 B 的 child，`A.i > B.i`） |

使用建议与限制：

- 位置类算子（`.`、`.*`、`;`、`;*`、`$+`、`$++`、`>+`、`>++`、`<+`、`<++` 等）要求两节点在**同一依存树**内；本项目每个 `Doc` 是一句，因此等价于「同一句内」。
- `>` / `<` 只检查直接弧，最省时也最稳定；链式/位置算子更容易造成大量候选，拖慢匹配。能写 `>` 就不要写 `>>`。
- `$+`/`$-`/`$++`/`$--` 描述的是兄弟关系，**不要求**两节点之间有直接弧。
- `anchor > figure` 的含义：`anchor` 是 `figure` 的**直接 head**（`figure` 是 `anchor` 的直接依存子节点）。反过来，`anchor < ground` 表示 `anchor` 是 `ground` 的 dependent，即 **`ground` 是 `anchor` 的 head**。
- 每个算子只约束「这一条边/位置关系」；`RIGHT_ATTRS.DEP` 是右节点到它自己 head 的标签，不一定等于这条边的标签（`>` 时两者恰好是同一条弧，`<` 或链式/位置算子时不是），详见 §10.5。

---

## 7. `roles`：figure / ground / event

```json5
"roles": {
    "figure": {"node": "figure", "required": true},
    "ground": {"node": "ground", "required": true, "span_mode": "head"},
    "event":  {"node": null, "required": false},
}
```

### 7.1 角色字段

| 键 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `node` | 是 | — | 该角色取哪个 pattern 节点（必须是已定义的 `RIGHT_ID`），或 `null` 表示本变体没有这个角色 |
| `required` | 否 | `true` | 该角色是否必须出现；`false` 表示节点可在匹配中省略 |
| `span_mode` | 否 | `"head"` | 角色取词范围：`head` / `subtree` / `filtered_subtree` |
| `allow_deps` | 否 | 空 | 仅 `filtered_subtree` 可用；允许递归穿过的 dep 标签 |

硬性约束：

- 角色名只允许 `figure`、`ground`、`event`；其他名字报错。
- 角色对象只允许上述四个键；未知键报错。
- `roles` 必须声明 `figure`，且 `figure` 必须 `required=true` 并指向真实节点（两种语料都强制，因为语义必检政策）。`figure` 不能是 `null`。
- `node` 为 `null` 时：`required` 必须是 `false`，且不允许写 `span_mode` / `allow_deps`。
- `node` 非 `null` 时必须能在该 variant 的 `pattern` 中找到。
- 建议三个角色都显式写出；省略某个角色名不会被当作错误（内部按「可选且缺失」处理），但可读性差，且容易掩盖「忘了写 figure 以外角色」的意图。

### 7.2 `span_mode`

| 值 | 取值方式 |
| --- | --- |
| `head`（默认） | 只取角色 head 这一个 token |
| `subtree` | 取 head 的整棵子树（`token.subtree`，含 head 自身） |
| `filtered_subtree` | 从 head 出发，只沿 `allow_deps` 中列出的 dep 递归向下，含 head 自身；遇到不在列表中的边就停止，不穿透 |

`filtered_subtree` 的 `allow_deps`：

- 必须是字符串或字符串数组；空值报错；
- 只有 `filtered_subtree` 允许写 `allow_deps`，其他模式写了报错；
- 匹配是**精确字符串**：`nmod` 不会匹配 `nmod:poss`，需要的话把子类型也列进去；
- 递归是逐层的：head → 允许 dep 的孩子 → 该孩子再按允许 dep 继续，未列出的边不会继续向下。

例如取「书」及其定语成分（不跨越「的」）：

```json5
"figure": {
    "node": "figure",
    "required": true,
    "span_mode": "filtered_subtree",
    "allow_deps": ["amod", "det", "nummod", "compound"],
}
```

角色值最终会记录 head token、token 下标、字符区间、`phrase` 与 `lemma`/`upos`；语义闸门使用 head token 的 `lemma` 查词网（`word` 仅用于显示与对齐）。**`span_mode` 主要影响导出/短语，不改变语义闸门的检查对象**。

### 7.3 可选节点（`required=false`）

- 可选性只由 `roles.*.required` 推导，不来自 pattern 里的其他标记。
- 可选节点必须是**拓扑叶节点**：pattern 中不能有任何节点把它作为 `LEFT_ID`（包括被另一个可选节点引用）。否则删掉它会切断其他节点，直接报错（错误信息带 `[optional_node_not_leaf]`）。
- `anchor` 不能是可选节点（任何引用 anchor 的角色写 `required=false` 都会报错）。
- 同一节点被多个角色引用时，这些角色的 `required` 必须一致。
- 每个 variant 的可选节点数 `n` 会展开成 `2^n` 个匹配模式；加载器限制 `2^n <= 8`，即**最多 3 个可选节点**。超过会报「可选节点组合数 … 超过上限 8」。
- 可选节点缺失时，对应角色为 `None`，不算失败；但**存在时**，凡是被该语料类型实际启用的词网检查，都与 required 角色一样有否决权（见 §9.3）。

例：`locality_nominal_modifier_double` 中 `ground` 是可选叶节点，规则可同时覆盖「桌子上面的书」和「上面的书」两种结构；而 `_single` 中 `ground` 被 `figure` 作为 `LEFT_ID` 引用，因此只能 required。

---

## 8. 校验约束清单（加载阶段）

按 `load_rule_set` 的实际检查顺序归纳：

1. 顶层是对象；出现顶层 `roles` → 报错。
2. `anchors` 是对象；`upos`/`xpos` 是字符串或字符串数组。
3. 同目录词表恰好一个；非空字符串数组；非空。
4. `backends` 是非空对象；键只能是 `stanza` / `spacy`；每个后端 `rules` 非空。
5. 每条 rule 有非空 `id`，同后端内不重复；至少一个 variant。
6. 每个 variant 有非空 `id`，同 rule 内不重复；`pattern` 非空；`roles` 是对象。
7. 每个 pattern 节点有非空 `RIGHT_ID` 且不重复；`RIGHT_ATTRS` 可省略/`null`/对象；恰好一个 `"anchor"`。
8. 每个角色名合法、对象字段合法；`figure` 必须存在且 required；`node` 必须存在或为 `null`；`null` 必须配 `required=false` 且不带 span 配置。
9. 同一节点不能被 required 值不同的角色引用。
10. 可选节点不能是 anchor；必须是叶节点；可选节点数不超过 3（`2^n <= 8`）。

编译阶段（`DependencyRuleEngine`）还会检查：`LEFT_ID` 必须已定义、`REL_OP` 合法、`RIGHT_ATTRS` 的键/值符合 spaCy pattern schema。**标签拼写是否正确不在校验范围内**。

---

## 9. 匹配、去重与选择

### 9.1 编译：完整模式与省略展开

- 每个 variant 先编译**完整模式**，再按省略 1 个、2 个……可选节点的顺序展开（`_omission_combinations`）。
- 展开后的模式只保留实际参与的节点，并与 `node_ids` 一一对齐，用于候选抽取。
- 编译时 `anchor` 节点的 `RIGHT_ATTRS.ORTH` 被覆盖为词表集合；其他属性保留。

### 9.2 候选：完整匹配优先

- 对同一原始 variant 的所有匹配，先做「完整优先」淘汰：若候选 X 的节点集合是候选 Y 的**严格超集**，且在所有公共节点上绑定到相同 token，则 Y 被丢弃（`_prefer_complete_matches`）。
- 该淘汰**只在同一 variant 内**进行；跨 variant、跨 rule 不做包含淘汰，而是靠顺序决定优先级。
- 候选排序键（`_sort_key`）依次为：
  1. `rule_order`（规则数组下标）
  2. `variant_order`（变体数组下标）
  3. `figure` 的 head token 下标
  4. `ground` 的 head token 下标
  5. `event` 的 head token 下标（缺失排最后）
  6. `anchor` 的 token 下标与 token 下标元组
- required 角色缺失的候选直接丢弃；可选角色缺失则保留为 `None`。

### 9.3 选择：首次通过即停止

`select_for_anchor` 对每个锚点：

1. 按规则数组顺序取规则；
2. 无结构匹配 → 记录 `no_structural_match`，试下一条规则；
3. 有候选 → 按上面的排序逐个做语义确认；
4. 第一个通过全部适用语义检查的候选被选中，**该锚点后续规则/候选不再尝试**；
5. 全部失败 → 该锚点 `rejected`。

语义检查的实际范围由各语料类型目录下的 `role_lexeme.json5` 控制（下表是仓库默认值）：

| 语料类型 | `figure` | `ground` | `event` |
| --- | --- | --- | --- |
| `localization` | 检查 | 检查 | 不检查 |
| `direction` | 检查 | 不检查 | 不检查 |

- 查询使用角色 head token 的 **lemma** 与 `upos`；`PROPN`/`PRON` 按配置跳过（`upos_exempt`）；
- 词网查不到词条时记为 `uncertain`（疑惑）并放行；查到义项但未命中根概念才否决；
- 可选角色**存在**时，若其检查结果为 `ok=false`，候选同样被否决；
- 可选角色**缺失**时记为 `optional_absent`，不算失败；
- 未启用角色记为 `not_checked`，不算失败；
- 语义资源不可用等工程异常会原样抛出，**不会**被当作语义不通过继续回退。

---

## 10. 标签体系

规则里的 `POS`、`TAG`、`DEP` 都是与模型输出做**精确字符串**比较。下面清单用于查阅，不是加载器强制的白名单。

### 10.1 UPOS（17 个，`RIGHT_ATTRS.POS`）

| 标签 | 中文 | 说明 |
| --- | --- | --- |
| `ADJ` | 形容词 | 修饰名词或作谓语（汉语形容词可直接作谓语） |
| `ADP` | 介词/附置词 | adposition；汉语中多为前置介词，方位后置词常按 `case` 处理 |
| `ADV` | 副词 | 修饰动词、形容词或句子 |
| `AUX` | 助动词/系词 | 时体、情态等语法功能词（如「了/着/会/是」的具体归类看树库） |
| `CCONJ` | 并列连词 | 和、或、但 |
| `DET` | 限定词 | 这、那、每、各等 |
| `INTJ` | 感叹词 | 啊、哎 |
| `NOUN` | 普通名词 | |
| `NUM` | 数词 | |
| `PART` | 小品词 | 不归入其他词类的语法成分（具体到「的/地/得」看树库规范） |
| `PRON` | 代词 | |
| `PROPN` | 专有名词 | 人名、地名、机构名等 |
| `PUNCT` | 标点 | |
| `SCONJ` | 从属连词 | 因为、如果、虽然等 |
| `SYM` | 符号 | 数学符号、货币符号等 |
| `VERB` | 动词 | |
| `X` | 其他 | 无法归类的成分（外文、乱码等） |

注意：具体模型不一定输出全部 17 类。例如当前 Stanza 中文模型的 UPOS 词表里没有 `INTJ`，规则里写 `POS: "INTJ"` 在该模型上永远不会命中。

### 10.2 XPOS（`RIGHT_ATTRS.TAG`）不是 UPOS

XPOS 是**语言/树库特有**的细粒度词性：

- 中文常见 CTB 体系标签如 `NN`（名词）、`VV`（动词）、`LC`（方位词）、`PN`（代词）、`PU`（标点）等；
- 本项目当前 spaCy 中文模型的 `tag_` 是一套 37 个左右的 CTB 风格标签（`AD`、`AS`、`BA`、`CC`、`CD`、`DEC`、`DEG`、`DER`、`DEV`、`DT`、`JJ`、`LC`、`M`、`NN`、`NR`、`NT`、`OD`、`ON`、`P`、`PN`、`PU`、`SB`、`SP`、`VA`、`VC`、`VE`、`VV`、`X` 等）；
- 当前 Stanza 中文模型的 `xpos` 是另一套 CTB 派生标签（`NN`、`VV`、`NNP`、`CD`、`RB`、`DEC`、`JJ`、`VC`、`CC`、`PRP`、`DT`、`AS`、`MD`、`PFA`、`SFN`、`SFV` 等），与 spaCy 的集合**不完全一致**；
- 两套 XPOS 都不能当作 UPOS 使用，也不能假定「同名的 XPOS 含义完全相同」。

实践建议：

- 表达「名词/动词/代词」等粗类，用 `POS`；
- 只有确实需要区分 `NN` 与 `NR`、`VV` 与 `VA` 时才用 `TAG`；
- 写 `TAG` 前，先用离线工具或实际提取输出确认该后端到底输出什么字符串。

### 10.3 DEPREL（37 个基础关系，`RIGHT_ATTRS.DEP`）

UD v2 的 37 个基础依存关系：

| 标签 | 中文 | 说明 |
| --- | --- | --- |
| `acl` | 名词的从句修饰 | adnominal clause，修饰名词的小句 |
| `advcl` | 状语从句修饰 | 修饰谓语/句子的从属小句 |
| `advmod` | 副词性修饰 | 状语性修饰语 |
| `amod` | 形容词性修饰 | 定语 |
| `appos` | 同位语 | |
| `aux` | 助动词 | 时体、情态等 |
| `case` | 格标记 | 汉语中方位后置词常作 `case` / `case:loc`（以模型为准） |
| `cc` | 并列连词 | |
| `ccomp` | 从句补足语 | 宾语从句、命题补足语 |
| `clf` | 量词 | |
| `compound` | 复合 | 名名/动动等复合，细看子类型 |
| `conj` | 并列项 | |
| `cop` | 系词 | 「是」一类 |
| `csubj` | 从句主语 | |
| `dep` | 未确定依存 | 兜底标签 |
| `det` | 限定词 | |
| `discourse` | 话语成分 | 句首连接语、语气词等 |
| `dislocated` | 易位/外置成分 | 话题化、追补说明 |
| `expl` | 虚位/形式成分 | 如英语 `there`；汉语少见 |
| `fixed` | 固定多词表达 | 固定表达内部的组成部分 |
| `flat` | 平行结构 | 人名、数字串等无中心并列 |
| `goeswith` | 拼写断裂 | 原文误空格导致的断裂 token |
| `iobj` | 间接宾语 | |
| `list` | 列举项 | |
| `mark` | 从属标记 | 引导从句的标记词 |
| `nmod` | 名词性修饰 | 名词/方位短语修饰名词 |
| `nsubj` | 名词性主语 | |
| `nummod` | 数词修饰 | |
| `obj` | 宾语 | |
| `obl` | 非核心名词性成分 | 处所、时间、工具等 oblique |
| `orphan` | 省略结构中的孤儿依存 | |
| `parataxis` | 并置从句/插入语 | 无显式连接 |
| `punct` | 标点 | |
| `reparandum` | 被修正覆盖的口误/重复 | |
| `root` | 句子根 | |
| `vocative` | 呼语 | |
| `xcomp` | 开放补足语 | 受控空主语的补足语 |

### 10.4 常见/半强制子类型

UD 官方把下列子类型列为**半强制**（语言存在该现象就应使用）：`acl:relcl`、`advcl:relcl`、`aux:pass`、`csubj:outer`、`csubj:pass`、`expl:impers`、`expl:pass`、`expl:pv`、`nsubj:outer`、`nsubj:pass`、`obl:agent`。其余多为语言/树库特有。

| 子类型 | 含义 | 性质 |
| --- | --- | --- |
| `acl:relcl` | 关系小句（修饰名词） | UD 半强制 |
| `advcl:relcl` | 先行语为从句的关系小句 | UD 半强制 |
| `aux:pass` | 被动助动词 | UD 半强制 |
| `nsubj:pass` | 被动句名词主语 | UD 半强制 |
| `obl:agent` | 被动句施事 | UD 半强制 |
| `csubj:pass` / `csubj:outer` / `nsubj:outer` | 从句被动主语 / 外层从句主语 | UD 半强制 |
| `expl:impers` / `expl:pass` / `expl:pv` | 附代词类 | UD 半强制（汉语少见） |
| `obl:patient` | 受事/把字句宾语 | 汉语树库常用，非 UD 通用半强制 |
| `nmod:poss` | 领属修饰 | 语言特定 |
| `flat:name` | 专名内部 | 语言特定 |
| `compound:dir` | 趋向动词复合（如「走进」的「进」） | 汉语树库 |
| `compound:lvc` | 轻动词复合（如「进行/加以 + V」） | 汉语树库/语言特定 |
| `compound:redup` | 重叠式复合 | 语言特定 |
| `case:loc` | 方位后置词（如「上/里」） | 汉语树库 |
| `compound:ext` / `compound:vv` / `compound:vo` | 动补 / 动动 / 动宾复合 | 汉语树库 |
| `advmod:df` | 时量/动量状语 | 汉语树库 |
| `discourse:sp` | 句末语气词 | 汉语树库 |
| `nmod:tmod` / `obl:tmod` | 时间修饰 | 语言特定 |
| `mark:rel` | 关系化标记 | 汉语树库 |

关键提醒：

- **子类型以模型实际输出为准**。UD 文档里有的子类型，预训练模型未必输出；反之模型也可能输出文档未列的组合。写规则前先看该后端的真实输出。
- 项目当前 Stanza 模型实际会输出 `acl:relcl`、`obl:patient`、`compound:ext`、`nsubj:pass`、`aux:pass` 等，但**不输出** `compound:dir`；spaCy 模型则使用 `ROOT`、`dobj`、`nsubjpass`、`auxpass`、`name`、`neg` 等另一套标签，且不含 UD 的 `obj` / `root`。
- 因此**不要机械替换**：看到项目里写 `dobj` 就改成 `obj`、看到 `ROOT` 就改成 `root`，很可能让 spaCy 分支整段失效。正确做法是按目标后端的实际输出校准；需要兼容两套时用 `IN` 同时列出（如 direction 规则里的 `["obj", "dobj", "iobj", "obl"]`）。

### 10.5 `DEP` 与 `REL_OP` 的区别（重点）

- `REL_OP` 描述**两个节点之间**的边/位置关系（谁是谁的 head、谁在谁左边、是否兄弟等）。
- `RIGHT_ATTRS.DEP` 描述**写它的那个节点到它自己的 head** 的依存标签。它不一定等于「当前 `REL_OP` 这条边」的标签：只有 `A > B` 时，右节点 B 的 `DEP` 才恰好是这条边；`A < B` 时右节点是 head，边标签在左节点 A 上；链式/位置算子时两者更不是同一条弧。

几个例子：

1. `anchor > figure` 且 `figure` 的 `RIGHT_ATTRS.DEP = "nsubj"`：
   `>` 说 anchor 是 figure 的直接 head；`DEP` 说 figure 对它的 head 的关系是 `nsubj`。因为这条边的 head 正好是 anchor，两者描述同一条弧，所以这里一致。

2. `locality_nominal_modifier_single` 中 `ground` 的 `DEP = "nmod"`：
   `ground` 是通过 `anchor < ground` 引入的，这条边是「anchor（上）→ ground（桌子）」，即 `上` 是 `桌子` 的 dependent；而 `ground` 的 `DEP=nmod` 描述的是**另一条弧**「ground（桌子）→ figure（书）」。它约束的是 ground 到它自己 head（书）的关系，不是「上→桌子」这条边。

3. `A < B` 且 `B` 的 `DEP = "nmod"`：
   `<` 说 A 是 B 的 dependent；而 `B` 的 `DEP` 描述 B 到它自己 head 的弧，与 A→B 这条边无关。要约束 A→B 的标签，应看 **A** 的 `DEP`（dependent 端点才携带这条边的标签）。

再看位置算子：若写 `{"LEFT_ID": "anchor", "REL_OP": ".*", "RIGHT_ID": "x", "RIGHT_ATTRS": {"DEP": "nsubj"}}`，含义只是「x 在 anchor 右边，且 x 到它自己的 head 是 nsubj」，anchor 与 x 之间可以没有任何依存弧。

结论：

- **边的标签由 dependent 端点携带**，而 `DEP` 永远只描述「写它的那个节点 → 它自己的 head」。
- 因此：`A > B`（B 是 dependent）要在右节点 B 上写 `DEP`；`A < B`（A 是 dependent）要在左节点 A 上写 `DEP`，此时右节点 B 的 `DEP` 是另一条弧的标签。对 anchor 来说，就写在 `anchor` 节点的 `RIGHT_ATTRS` 里（`ORTH` 会被词表覆盖，`DEP`/`POS`/`TAG` 保留）。
- 不要以为 `REL_OP` 能携带标签，也不要把「当前边的标签」和「右节点的 DEP」混为一谈。

---

## 11. 真实规则逐行讲解

### 11.1 `locality_nominal_modifier` / `..._single`（桌子上的书）

摘自 `config_files/localization/extract/dependency_rules.json5`（Stanza 分支）：

```json5
{
    "id": "locality_nominal_modifier_single",
    // 桌子上的书（依存方向）：上 < 桌子 < 书
    "pattern": [
        {"RIGHT_ID": "anchor", "RIGHT_ATTRS": {}},
        {
            "LEFT_ID": "anchor",
            "REL_OP": "<",
            "RIGHT_ID": "ground",
            "RIGHT_ATTRS": {
                "POS": {"IN": ["NOUN", "PROPN", "PRON"]},
                "DEP": "nmod",
            },
        },
        {
            "LEFT_ID": "ground",
            "REL_OP": "<",
            "RIGHT_ID": "figure",
            "RIGHT_ATTRS": {"POS": {"IN": ["NOUN", "PROPN", "PRON"]}},
        },
    ],
    "roles": {
        "figure": {"node": "figure", "required": true},
        "ground": {"node": "ground", "required": true},
        "event": {"node": null, "required": false},
    },
}
```

逐行：

1. `anchor`：只写 `RIGHT_ATTRS: {}`。实际匹配时 `ORTH` 被替换成方位词表（`上`、`上面`……），锚点是 `上`。
2. `LEFT_ID: anchor, REL_OP: "<"`：anchor 是 ground 的 dependent → **ground 是 anchor 的 head**。在「桌子上的书」中，`上` 依存于 `桌子`，所以 `ground = 桌子`。
3. `ground.RIGHT_ATTRS`：要求 ground 是名词/代词（桌子），且 **ground 到它自己的 head 的 DEP 是 `nmod`**。这里 ground 的 head 是 `书`，即「桌子→书」是 `nmod`。注意这条弧不是第 2 步那条「上→桌子」的边（见 §10.5）。
4. `LEFT_ID: ground, REL_OP: "<"`：ground 是 figure 的 dependent → **figure 是 ground 的 head**，即 `figure = 书`。
5. figure 只约束 POS，不约束 DEP：`书` 到它自己 head（句子的 ROOT）的关系不参与匹配。
6. roles：`figure=书`、`ground=桌子`、`event=null`。figure 必填且 required；ground 被 figure 作为 `LEFT_ID` 引用，是内部节点，因此也不能设为可选（§7.3）。

如果模型把「桌子→书」标成 `obj` 而不是 `nmod`，这个 variant 就不命中，会选择后面的规则或判为 rejected。这正是 `DEP` 必须按实际模型输出写的原因。

### 11.2 `..._double`（桌子上面的书）

同一 rule 的下一个 variant：

```json5
{
    "id": "locality_nominal_modifier_double",
    // 桌子上面的书（依存方向）：桌子 < 上面 < 书
    "pattern": [
        {"RIGHT_ID": "anchor", "RIGHT_ATTRS": {}},
        {
            "LEFT_ID": "anchor",
            "REL_OP": ">",
            "RIGHT_ID": "ground",
            "RIGHT_ATTRS": {
                "POS": {"IN": ["NOUN", "PROPN", "PRON"]},
                "DEP": "nmod",
            },
        },
        {
            "LEFT_ID": "anchor",
            "REL_OP": "<",
            "RIGHT_ID": "figure",
            "RIGHT_ATTRS": {"POS": {"IN": ["NOUN", "PROPN", "PRON"]}},
        },
    ],
    "roles": {
        "figure": {"node": "figure", "required": true},
        "ground": {"node": "ground", "required": false},
        "event": {"node": null, "required": false},
    },
}
```

逐行：

1. `anchor = 上面`。
2. `anchor > ground`：anchor 是 ground 的 head → **ground 是 anchor 的 dependent**，即 `ground = 桌子`（「桌子→上面」）。ground 的 `DEP=nmod` 描述它到自己的 head 的关系；这里它的 head 正好是 anchor（`上面`），所以这条 `DEP` 与当前 `anchor > ground` 边是同一条弧。注意这与 `_single` 不同：`_single` 里 ground 的 `DEP` 描述的是另一条弧（见 §10.5）。
3. `anchor < figure`：anchor 是 figure 的 dependent → **figure 是 anchor 的 head**，即 `figure = 书`。
4. `ground` 是叶节点（没有任何节点把它作为 `LEFT_ID`），因此可以 `required: false`。省略 ground 后，这个 variant 仍能匹配「上面的书」，这就是可选的用途。
5. 变体顺序：`_single` 在前。对「桌子上的书」，`_single` 先命中；对「桌子上面的书」，`_single` 结构不成立（`上面` 不是 `桌子` 的 dependent），才会落到 `_double`。这是「顺序即优先级」的典型用法。

### 11.3 `direction_verb_as_center`（他进教室）

摘自 `config_files/direction/extract/dependency_rules.json5`（Stanza 分支）：

```json5
{
    "id": "direction_verb_as_center",
    // 他进教室：进 -> 他（nsubj）；进 -> 教室（obj）
    "variants": [
        {
            "id": "object_goal",
            "pattern": [
                {"RIGHT_ID": "anchor", "RIGHT_ATTRS": {}},
                {
                    "LEFT_ID": "anchor",
                    "REL_OP": ">",
                    "RIGHT_ID": "figure",
                    "RIGHT_ATTRS": {"DEP": "nsubj"},
                },
                {
                    "LEFT_ID": "anchor",
                    "REL_OP": ">",
                    "RIGHT_ID": "ground",
                    "RIGHT_ATTRS": {"DEP": {"IN": ["obj", "iobj", "obl"]}},
                },
            ],
            "roles": {
                "figure": {"node": "figure", "required": true},
                "ground": {"node": "ground", "required": true},
                "event": {"node": null, "required": false},
            },
        },
    ],
}
```

逐行：

1. `anchor = 进`：词表命中 `进`，`anchors.upos = ["VERB"]` 保证它是动词用法。
2. `anchor > figure` + `DEP=nsubj`：`进` 是 `他` 的直接 head，且 `他→进` 是 `nsubj` → `figure = 他`。
3. `anchor > ground` + `DEP ∈ {obj, iobj, obl}`：`进` 是 `教室` 的直接 head，`教室→进` 是 `obj` → `ground = 教室`。
4. `event` 为 `null`：本变体没有独立的事件动词，`event` 角色缺失不算失败；direction 默认只检查 `figure`（§9.3），因此 `ground=教室` 默认不参与词网检查。
5. spaCy 分支几乎相同，只是 `ground.DEP` 写成 `{"IN": ["obj", "dobj", "iobj", "obl"]}`：spaCy 中文模型把宾语标成 `dobj`，**不能**照抄 Stanza 的 `obj` 而不加 `dobj`。

同一文件的 `direction_verb_as_complement` 展示了另一种结构（`跑 + 进 + 教室`，前提是外部切词把「跑进」拆成两个 token）：

```json5
{"LEFT_ID": "anchor", "REL_OP": "<", "RIGHT_ID": "event", "RIGHT_ATTRS": {"POS": {"IN": ["VERB"]}}},
{"LEFT_ID": "event", "REL_OP": ">", "RIGHT_ID": "figure", "RIGHT_ATTRS": {"DEP": "nsubj"}},
{"LEFT_ID": "anchor", "REL_OP": ">", "RIGHT_ID": "ground", "RIGHT_ATTRS": {"DEP": {"IN": ["obj", "iobj", "obl"]}}},
```

含义：`进` 依存于 `跑`（`event` 是 `进` 的 head），`跑` 的 `nsubj` 是 `figure`，`进` 的宾语是 `ground`。它排在 `direction_verb_as_center` 前面，因此「跑进教室」会优先按连动结构解释；`他进教室` 在该变体无结构匹配，才回退到中心动词规则。

---

## 12. 最小可编译模板

下面这份模板包含 `anchors`、两个 `backends`、`rules`、`variants`、`pattern`、`roles` 全套字段。它只用于说明格式，不是推荐规则；验证时请把内容和一份 `vocab.json5` 保存到**临时目录**下的 `localization/extract/`（或直接使用配置编辑器新建临时配置），**不要直接覆盖**正式的 `config_files/localization/extract/dependency_rules.json5`。

```json5
{
    "anchors": {
        // 空数组 = 不限词性；锚点只由同目录词表决定
        "upos": [],
        "xpos": [],
    },
    "backends": {
        "stanza": {
            "rules": [
                {
                    "id": "demo_nominal_modifier",
                    "variants": [
                        {
                            "id": "demo_single",
                            "pattern": [
                                {"RIGHT_ID": "anchor", "RIGHT_ATTRS": {}},
                                {
                                    "LEFT_ID": "anchor",
                                    "REL_OP": "<",
                                    "RIGHT_ID": "ground",
                                    "RIGHT_ATTRS": {
                                        "POS": {"IN": ["NOUN", "PROPN", "PRON"]},
                                        "DEP": "nmod",
                                    },
                                },
                                {
                                    "LEFT_ID": "ground",
                                    "REL_OP": "<",
                                    "RIGHT_ID": "figure",
                                    "RIGHT_ATTRS": {"POS": "NOUN"},
                                },
                            ],
                            "roles": {
                                "figure": {"node": "figure", "required": true},
                                "ground": {"node": "ground", "required": true},
                                "event": {"node": null, "required": false},
                            },
                        },
                    ],
                },
            ],
        },
        "spacy": {
            "rules": [
                {
                    "id": "demo_nominal_modifier",
                    "variants": [
                        {
                            "id": "demo_single",
                            "pattern": [
                                {"RIGHT_ID": "anchor", "RIGHT_ATTRS": {}},
                                {
                                    "LEFT_ID": "anchor",
                                    "REL_OP": "<",
                                    "RIGHT_ID": "ground",
                                    "RIGHT_ATTRS": {
                                        "POS": {"IN": ["NOUN", "PROPN", "PRON"]},
                                        "DEP": "nmod",
                                    },
                                },
                                {
                                    "LEFT_ID": "ground",
                                    "REL_OP": "<",
                                    "RIGHT_ID": "figure",
                                    "RIGHT_ATTRS": {"POS": "NOUN"},
                                },
                            ],
                            "roles": {
                                "figure": {"node": "figure", "required": true},
                                "ground": {"node": "ground", "required": true},
                                "event": {"node": null, "required": false},
                            },
                        },
                    ],
                },
            ],
        },
    },
}
```

验证自己的规则（在项目根目录，PowerShell）：

```powershell
# 1) 只做加载/结构校验，并打印语料类型、后端、词表
.\.venv\Scripts\python.exe -c "from extract.role_extract.rule_config import load_rule_set; r=load_rule_set('config_files/localization/extract/dependency_rules.json5'); print(r.kind, sorted(r.backends), r.anchors.vocab_file, len(r.anchors.words))"

# 2) 再把每个后端的 pattern 真正编译进 DependencyMatcher（不需要下载模型）
.\.venv\Scripts\python.exe -c "import spacy; from extract.role_extract.rule_config import load_rule_set; from extract.role_extract.dependency_rules import DependencyRuleEngine; r=load_rule_set('config_files/localization/extract/dependency_rules.json5'); v=spacy.blank('zh').vocab; [DependencyRuleEngine(r, b, v) for b in r.backends]; print('compiled OK')"
```

编译只验证 pattern 结构/schema，不验证标签是否会被真实模型输出，也不验证语义。

---

## 13. 与离线工具 `analyze_tools` 的编号差异

写规则时常对照 `analyze_tools/stanza_analysis`、`analyze_tools/spacy_analysis` 输出的依存表。注意两套编号**不同**：

| 位置 | 编号基准 | ROOT 表示 |
| --- | --- | --- |
| `analyze_tools` 的 `ID` / `HEAD` | **句内 1 基** | `HEAD = 0` |
| 提取内部 canonical（`ParsedSentence.tokens`） | **0 基** | ROOT 的 `head` **指向自身**（`head == i`） |

换算与使用：

- 离线表里某词 `HEAD = h`（`h > 0`）表示它的 head 是句内第 `h` 个词；对应 canonical 下标是 `h - 1`。
- 离线表里 `HEAD = 0` 表示 ROOT；canonical 里该 token 的 `head` 等于它自己的下标。
- 旧接口需要 1 基 / `0=ROOT` 视图时，项目用 `syntax_backend.alignment.legacy_dep_view` 从 canonical 转换。规则匹配本身使用 canonical 的 spaCy `Doc`（0 基）。
- `Candidate.evidence` 里两者的含义不同：`tokens` 是与当前展开模式对应的 **0 基 token 下标**；`pattern_nodes` 是**字符串节点名**（如 `anchor`、`figure`），不是下标。二者按位置一一对应，可用 `zip(pattern_nodes, tokens)` 还原「节点名 → token 下标」绑定；都只包含该展开模式实际保留的节点（省略的可选节点不在其中）。
- 离线工具对非法/跨句 head 会按 ROOT 处理并在 stderr 提示；不要据此推断模型真的输出了 ROOT。
- 即使没有分词修正，离线工具与提取后端的**句界**也可能不同：`spacy_analysis` 直接使用完整 pipeline 的 `doc.sents`；提取后端先单独运行分词/分句，再对分句结果做词性与依存分析。对照时应以同一句界为准，不要跨句比较 head。

**更重要的差异：分词修正会重跑词性与依存。**

提取链路在初次 `tag` 之后，会按 `split_rules.json5` 修正分词；被改动的句子会重新 `tag`，然后统一 `parse`（`syntax_backend/cache.py`）。因此：

- 离线工具分析的是**原始分词**；提取最终输出可能来自**修正后的分词**，同一个字的 POS/DEP 可能不同；
- 对「跑进」这类被拆开的词，离线原始分析里根本不存在「跑 + 进」两个 token 的结构，规则却可能命中拆分后的结果；
- 排查「离线看着能对上、提取却不命中」时，先确认该句是否被分词修正，再看提取记录里的最终 `tokens`（token 下标）、`pattern_nodes`（节点名）与 `role_checks`，不要只信离线报告。

---

## 14. 常见错误排查

1. **`[optional_node_not_leaf]`：可选节点不是叶节点**
   现象：加载报错，提示某可选节点仍被其他节点作为 `LEFT_ID` 引用。
   原因：把 `required=false` 给了内部节点（如被 figure 引用的 ground）。
   处理：把该角色改回 `required=true`，或为可选结构单独建一个「可选节点位于末端」的 variant。

2. **anchor 被设为可选**
   现象：加载报错「anchor 不能作为可选节点」。
   原因：引用 anchor 的角色写了 `required=false`。
   处理：该角色改 `true`；需要「可选的锚点」本身在语义上不成立。

3. **缺 `figure` 或 `figure` 不可选**
   现象：加载报错「roles 必须声明 figure」或「与语义必检政策冲突」。
   原因：漏写 figure，或把 figure 写成 `null` / `required=false`。
   处理：figure 必须指向真实节点且 `required=true`。

4. **同一节点被 required 值不同的角色引用**
   现象：加载报错「节点 … 被不同 required 值的角色同时引用」。
   原因：例如 figure 与 ground 共用 `node: "x"`，一个 true 一个 false。
   处理：改用不同节点，或统一 required。

5. **词表缺失 / 新旧并存 / 格式不对**
   现象：加载报错「没有 `vocab.json5` 词表」「新旧词表并存」「有多个 `*_vocab.json5`」「词表必须是 JSON5 数组」「锚点词表为空」。
   原因：词表放错目录、同目录留了旧版备份（如 `localization_vocab.json5` 或 `backup_vocab.json5`）、写成对象、空数组。
   处理：同目录只保留唯一的 `vocab.json5`（旧配置迁移时删除旧版 `*_vocab.json5`），内容为非空字符串数组。

6. **配了 `stanza` 却用 `spacy` 跑（或反之）**
   现象：运行时报「规则 … 没有为后端 'spacy' 配置规则」。
   原因：`backends` 只有另一后端；本项目**没有自动回退**。
   处理：补上目标后端分支，或切换后端。不要指望复制/回退。

7. **把 `DEP` 当成 `REL_OP` 用**
   现象：结构明明对，规则不命中；或以为写了 `>` 就等于约束了标签。
   原因：`REL_OP` 只描述节点间关系，`RIGHT_ATTRS.DEP` 描述写它的节点到它自己 head 的标签；链式/位置算子下二者不是同一条弧，用 `<` 引入右节点时右节点的 `DEP` 也不是这条边的标签。
   处理：按 §10.5 区分；边标签写在 dependent 端点上（`A > B` 写 B，`A < B` 写 A）。

8. **把 XPOS 当 UPOS**
   现象：`TAG: "NOUN"` / `TAG: "VERB"` 永不命中。
   原因：`TAG` 是 `tag_`（CTB 风格，`NN`/`VV`/`PN`/`PU` 等），不是 UPOS。
   处理：粗类用 `POS`；确需细类时按目标后端实际 `tag_` 写。

9. **标签拼写/体系混用**
   现象：加载和编译都通过，但整条规则不命中。
   原因：`ROOT` vs `root`、`dobj` vs `obj`、`nsubjpass` vs `nsubj:pass`、`nmod` vs `nmod:poss`。
   处理：按目标后端真实输出写；需要兼容两套时用 `IN` 同时列出；不要机械做全局替换。

10. **可选节点过多导致组合爆炸**
    现象：加载报错「可选节点组合数 … 超过上限 8」。
    原因：一个 variant 里超过 3 个 `required=false` 的节点。
    处理：拆成多个 variant，或减少可选节点；每多一个可选节点，编译/匹配模式翻倍。

11. **`LEFT_ID` 未定义 / 首节点带了 `LEFT_ID`**
    现象：`load_rule_set` 通过，但 `DependencyRuleEngine` 编译报错（如 `[E101]` 或 `[E099]`）。
    原因：节点引用了后面才定义的节点；或把 `LEFT_ID`/`REL_OP` 写在了 pattern 的第一个节点上。
    处理：anchor 建议放第一位；首节点只写 `RIGHT_ID`/`RIGHT_ATTRS`；其余节点只引用前面已定义的节点。

12. **词表词永远不是单独 token**
    现象：锚点数量为 0，规则从不触发。
    原因：多字词被分词器合并/切开，`token.text` 与词表项不完全相等。
    处理：用离线工具看实际分词；必要时在 `split_rules.json5` 中拆词，或调整词表收录形式。

13. **写了 `kind` / `anchors.vocab_file` / 期待自动回退**
    现象：配置看起来「更明确」，实际无效。
    原因：这些字段不在当前 schema 中；`kind` 只由目录推导，词表只由同目录唯一文件发现，后端只按当前后端取规则。
    处理：删除这些字段，按 §1、§4 的方式组织文件。

---

## 15. 参考资料

- UD 词性（17 个 UPOS）：<https://universaldependencies.org/u/pos/>
- UD 依存关系（37 个基础 DEPREL 及子类型）：<https://universaldependencies.org/u/dep/>
- CoNLL-U 格式（`ID` / `HEAD` 的 1 基与 0=ROOT 约定）：<https://universaldependencies.org/format.html>
- spaCy DependencyMatcher（`REL_OP` 全表与 pattern 结构）：<https://spacy.io/usage/rule-based-matching#dependencymatcher>
