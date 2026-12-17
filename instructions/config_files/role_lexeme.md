# 语义角色词网配置编写说明（`role_lexeme.json5`）

[项目说明](../../README.md) · [文档导航](../../README.md#文档导航) · [配置体系总览](README.md) · [依存规则编写说明](dependency_rules.md) · [OMW 官方文档原文](https://omwn.org/docs.html)

`role_lexeme.json5` 决定**哪些词可以充当已经抽取出的空间角色**。例如「桌子上的书」中，[方位词依存规则](../../config_files/localization/extract/dependency_rules.json5) 找到锚点「上」、目标物 `figure`「书」和参照物 `ground`「桌子」。本文件再分别检查「书」和「桌子」的义项，不需要把这两个词逐一列入配置。

**填写顺序**：选语料类型 → 在 `concepts` 里给一类事物或动作起名，填英文词网根词 → 在 `roles` 里用 `any_of` 引用这些名字 → 用应收、应拒的词各试一次。只想调整某个角色允许的类别时，先看已有概念能否复用。

## 1. 选对文件

| 配置文件 | `figure` 目标物 | `ground` 参照物 | `event` 事件动词 |
| --- | --- | --- | --- |
| [方位词 `localization`](../../config_files/localization/extract/role_lexeme.json5) | `physical` | `physical`、`place`、`institution_place` 中任一 | 关闭 |
| [趋向动词 `direction`](../../config_files/direction/extract/role_lexeme.json5) | `physical` | 关闭 | 关闭 |

表中是仓库当前的 `version: 3`。两份文件各自定义概念；例如要在 `direction` 启用地点检查，也要在那份文件中定义 `place`。

- Stanza / spaCy 提取时，`-f` 指向 `dependency_rules.json5`。[规则加载器](../../extract/role_extract/rule_config.py) 根据规则文件所在目录推导语料类型，再由 [`config.role_lexeme_path()`](../../utils/settings/config.py) 定位仓库下的 `config_files/<类型>/extract/role_lexeme.json5`。即使把依存规则复制到别处，也不会自动改读副本旁的语义文件。
- [依存规则](dependency_rules.md)用 `node` 指定角色对应的词，用 `required` 规定角色能否缺失。两类规则都要求 `figure.required` 为 `true`。这里的 `roles.figure.enabled` 只决定找到目标物后是否查词网，关闭检查不会删除目标物，也不会让它变成可选角色。
- `--language` 选择**待查词**的词网：`cmn` → `omw-cmn:2.0`，`eng` → `omw-en:2.0`，`jpn` → `omw-ja:2.0`。**配置里的根词一律用英文**，在 `omw-en:2.0` 中查找。映射见 [`LANGUAGE_PROFILES`](../../utils/corpus/language_check.py)。

## 2. 照着填一份配置

下面是方位词配置的完整可解析示例，省略了只供历史对照的 `hownet`。实际修改时保留原文件的注释和对照信息。

```json5
{
    version: 3,
    concepts: {
        physical:          { omw: { roots: [{ lemma: "physical_entity", pos: "n" }] } },
        place:             { omw: { roots: [{ lemma: "location", pos: "n" }] } },
        institution_place: { omw: { roots: [{ lemma: "organization", pos: "n" }] } },
    },
    roles: {
        figure: {
            enabled: true,
            any_of: ["physical"],
            skip_upos: ["PROPN", "PRON"],
            oov: "uncertain",
            pos: "n",
        },
        ground: {
            enabled: true,
            any_of: ["physical", "place", "institution_place"],
            skip_upos: ["PROPN", "PRON"],
            oov: "uncertain",
            pos: "n",
        },
        event: { enabled: false },
    },
}
```

读 `ground` 这一行时，沿着 `any_of` 找到 `concepts` 下的同名键。例如 `place` 是编写者起的名字，`location` 才是程序查的英文词。`ground` 可以命中三个概念中的任一个；`figure` 只引用 `physical`，不会自动获得另两个概念。

### 文件与概念字段

使用 UTF-8 JSON5，可写 `//` 注释和尾逗号。不要重复写同一个键，也不要写 `NaN`、`Infinity`。顶层只允许以下三个字段：

| 字段 | 填写要求 |
| --- | --- |
| `version` | 大于等于 1 的整数，省略时为 `1`。按项目约定，修改配置时加 1，例如 `3` → `4`。这是配置版本，不是 OMW 版本。 |
| `concepts` | 必填、非空对象。每个概念用非空名称作键，建议用有意义的英文小写名。每项只放 `omw` 和可选的 `hownet`。 |
| `roles` | 必填对象。只认 `figure`、`ground`、`event`。必须声明 `figure`，即使写成 `{ enabled: false }`。其余两个省略时不做词网检查，建议显式写出开关。 |

每个概念都要有 `omw.roots`，即使暂时没有角色引用它。填写时注意：

- `roots` 是**非空数组**。每项写 `{ lemma: "physical_entity", pos: "n" }`，或用名词简写 `"physical_entity"`。同一数组中的多个根是**或**的关系。
- `lemma` 是非空英文词元（词典基本形）。多词表达可写 `"physical entity"`。程序先按原样查根词，查不到才把 `_`、`-` 换成空格重试。这一步只用于根词。
- 根对象只允许 `lemma` 和 `pos`。`pos` 默认 `"n"`，加载时只检查是否为非空字符串，实际能否查到要用英文词网验证。不要把 `location.n.01`、ILI 编号、中文释义或 `noun.location` 这样的主题标签当作 `lemma`。
- `hownet` 可省略；保留时可写 `hownet: { roots: ["physical|物质"] }`。当前 `WordNetGate` 只用 `omw.roots` 判断，修改 HowNet 义原不会改变筛选结果。

### 每个角色允许的字段

| 字段 | 省略时 | 怎么填 |
| --- | --- | --- |
| `enabled` | `true`（已声明的角色） | 布尔值。关闭可只写 `{ enabled: false }`；空对象 `{}` 会被当作启用且缺根。 |
| `any_of` | 无 | 启用时至少引用一个已定义的概念名，大小写须一致。可写单个字符串或字符串数组，推荐数组。关闭时若仍填写，也会检查引用。 |
| `skip_upos` | `["PROPN", "PRON"]` | 句法词性，默认跳过专名、代词。可写单个字符串或数组，程序转成大写；自定义值会**替换**默认值，`[]` 表示不豁免。 |
| `oov` | `"uncertain"` | 指定词性下查不到义项时，`"uncertain"` 标为疑惑并放行，`"reject"` 拒绝。有义项但不符合要求时，两种设置都会拒绝。 |
| `pos` | `"n"` | 在目标语言词网中查角色词时限定的词性。只接受 `"n"`、`"v"`、`"a"`、`"r"`、`"s"` 或 `null`（不限词性）。 |

**有三处词性，不要混填。** `skip_upos` 用句法标签，如 `NOUN`、`VERB`、`PROPN`；两个 `pos` 用 [OMW 词性代码](https://omwn.org/doc/pos.html)：`n` 名词、`v` 动词、`a` 形容词、`r` 副词、`s` 卫星形容词。根的 `pos` 限定英文根义项，角色的 `pos` 限定待查词义项。两者独立，不会根据 UPOS 互相推断。OMW 文档还列出了 `c`、`p`、`x`、`u` 等代码，当前角色字段不接受。

## 3. 如何选英文根词

### 先看词义，再看上位关系

按 [OMW 原文](https://omwn.org/docs.html)，同一概念的同义词或多词表达组成一个**同义词集**（synset）。一个词可对应多个 synset；释义（gloss）和用例能帮助区分它们。[上位关系（hypernym）](https://globalwordnet.github.io/gwadoc/#hypernym)从具体概念指向更一般的类别，反向是[下位关系（hyponym）](https://globalwordnet.github.io/gwadoc/#hyponym)。选根时先问「X 是不是一种 Y」：猫是一种动物；车轮是汽车的一部分，不能仅靠这种部分关系命中「汽车」。

1. 写下要保留和排除的词。例如希望参照物能包括银行、大学，但不希望把所有组织或抽象的「规划」都当成地标。
2. 可从 [OMW 推荐的 Cygnet 浏览器](https://cygnet.maudslay.eu/) 搜索候选英文词，逐个读释义，查看它的上位和下位概念。根越宽，可能接受的下位概念越多，参见 [OMW 关于名词概念覆盖范围的说明](https://omwn.org/doc/inclusiveness.html)。本项目不按该页面的分数筛选。
3. 用项目固定版本复查**全部**义项。网页上选中了某个义项，不代表 JSON5 可以只用这一个。当前配置不支持用 `ili`、`synset_id` 或义项序号指定单一义项。

以下命令都在仓库根目录、已激活项目虚拟环境后运行。首次使用按[词网准备说明](../extract/README.md#词网资源与离线运行)安装资源，例如 `python -m utils.download.download_wn_models --language cmn`。在终端输入 `python`，然后粘贴下面的代码；把 `lemma` 和 `pos` 换成要考察的根词和词性即可。

```python
from utils.settings import config
import wn
from extract.lexeme_check.semantic_gate import _lookup_root_synsets

wn.config.data_directory = config.WORDNET_DATA_DIR
en = wn.Wordnet(lexicon=config.WORDNET_ANCHOR_LEXICON)
lemma, pos = "organization", "n"
synsets = _lookup_root_synsets(en, lemma, pos)
print("义项数：", len(synsets))
for synset in synsets:
    print(synset.id, synset.ili, synset.lemmas(), synset.definition())
```

在 `omw-en:2.0` 中，`physical_entity` 作名词有 1 个义项，`location` 有 4 个，`organization` 有 7 个。后者既有表示组织机构的义项，也有与 `arrangement` 同组、表示组织结构或排列方式的义项。**程序会把查到的所有义项都当作根**。如果某个义项过宽，可换用义项更少的同义词，或列出几个范围更窄的根。

### 程序如何从中文词找到英文根

以默认 `localization.ground` 中的「银行」为例：

1. 程序用角色中心词的 `lemma` 在中文词网中查名词。词元缺失时用表面词；不会把整个修饰短语送去查询。旧 LTP 链路用中文表面词，并将部分 LTP 词性近似映射为 UPOS。
2. 中文义项的 ILI 是 `i81364`。[OMW 2 的跨语言索引 CILI](https://omwn.org/omw2.html) 让不同语言的同义词集可以指向同一概念。程序优先按 ILI 找到英文对应义项，无对应时从原词网义项尝试匹配。无需在配置里填写编号或逐词翻译中文语料。
3. 先比较义项自身，再沿 `hypernyms()` 逐层上溯。这里的路径是 `depository financial institution → financial institution → institution → organization`。最后一个概念是 `ground` 允许的根，所以通过。换成 `figure`，同一个词找不到通向 `physical_entity` 的路径，便被拒绝。

匹配优先比较根的 ILI；没有 ILI 的根用其 synset ID 比较。待查词只要**任一义项**能到达**本角色任一根**就通过，不按句子上下文选择唯一词义。不同角色之间则要通过所有适用检查。在依存规则链路，某个候选不通过时继续试下一个，同一锚点首次通过即停止。

## 4. 两个常见修改

### 收窄参照物范围，保留金融和教育机构

在方位词配置的 `concepts` 中增加下列成员，把 `roles.ground.any_of` 改为 `["physical", "place", "landmark_institutions"]`。这里是**替换**原来的 `institution_place`；若只追加，新根无法排除原来已经放行的义项。

```json5
// 合并到已有 concepts 中
landmark_institutions: {
    omw: {
        roots: [
            { lemma: "financial_institution", pos: "n" },
            { lemma: "educational_institution", pos: "n" },
        ],
    },
},
```

用 `omw-cmn:2.0`、`omw-en:2.0` 把这些词都按 `NOUN` 送给 `ground`，可对比修改效果：

| 待查词 | 默认配置 | 替换后 |
| --- | --- | --- |
| 银行 | 命中 `organization` | 命中 `financial institution` |
| 大学 | 命中 `organization` | 命中 `educational institution` |
| 规划 | `layout → design → arrangement`，通过 | 拒绝 |
| 学校 | 由建筑物义项到达 `physical entity` | 仍通过 |

「规划」的路径末尾显示 `arrangement`，因为程序用同义词集的第一个词作标签，它可以和配置里的 `organization` 不同。「学校」则说明，删掉一个根不能保证某个词被拒绝，还要检查其他义项和允许的路径。

### 启用事件动词检查

如果研究对象要求检查位移动词，可在 `concepts` 中增加 `motion`，并**替换**已有的 `roles.event`。下方是两个位置的片段：

```json5
// concepts 中新增
motion: { omw: { roots: [{ lemma: "locomote", pos: "v" }] } },

// roles 中替换 event
event: { enabled: true, any_of: ["motion"], pos: "v", skip_upos: [], oov: "uncertain" },
```

英文根和待查动词都要查 `v`。在当前中文词网中，「走」可沿 `walk → travel` 命中与 `locomote` 同组的义项，「思考」不能。仅开启 `event` 不会让规则产生动词；若变体把 `event.node` 设为 `null`，仍没有事件可查。还要用真实句子复核比喻义是否误收。

## 5. 改完如何验证

**第一步：检查文件结构。** 在终端执行下列命令，不需要下载词网。检查趋向动词时将路径中的 `localization` 换成 `direction`。命令会输出配置版本及各角色展开后的根、词性和策略。`SemanticConfigError` 通常会指出重复键、未知字段、引用未定义概念或已启用角色没有根等问题。

```bash
python -c "from extract.lexeme_check.semantic_gate import load_role_lexeme; p = load_role_lexeme('config_files/localization/extract/role_lexeme.json5'); print(p.version, {k: v.as_dict() for k, v in p.roles.items()})"
```

**第二步：检查词网和根词。** 按修改的文件选择一条命令；其他语言替换 `cmn`。缺资源时先按第 3 节准备。

```bash
python -m utils.download.download_wn_models --language cmn --kind localization --check-only --offline
python -m utils.download.download_wn_models --language cmn --kind direction --check-only --offline
```

脚本默认还检查 `cili:1.0`。如果只通过 `extract` 自动下载过词网，可以用 `python -m utils.download.download_wn_models --language cmn` 补装，或给上述检查命令加 `--no-cili`，只检查提取时所需的词网。

资源就绪后，程序会解析启用角色引用的**每个**根，有一个找不到就报错，即使其他根有效。未引用的根不会在此步查词网。随后用固定样例验证 ILI 和上位关系能否读取；探针不走角色策略，所以显示「学校 → ok」并不能证明某个角色会接受「学校」。

**第三步：用实际角色试词。** 重新进入 `python`，运行下面的例子。改配置后要重新创建 `WordNetGate`。验证趋向动词配置时把 `"localization"` 换成 `"direction"`。

```python
from extract.lexeme_check.semantic_gate import RoleQuery, WordNetGate

gate = WordNetGate("localization", language="cmn", allow_download=False)
cases = [
    ("figure", "书", "NOUN"), ("figure", "银行", "NOUN"),
    ("ground", "银行", "NOUN"), ("ground", "大学", "NOUN"),
    ("ground", "规划", "NOUN"), ("ground", "学校", "NOUN"),
    ("figure", "他", "PRON"), ("figure", "未收录样例XYZ", "NOUN"),
    ("event", "走", "VERB"), ("event", "思考", "VERB"),
]
for role, word, upos in cases:
    result = gate.check_role(role, RoleQuery(word, upos=upos))
    print(role, word, result["ok"], result["reason"],
          result.get("synset_id"), result.get("ili"), result.get("path", []))
```

示例把每个词本身当作词元。有屈折变化时可显式传入，如英语 `RoleQuery("books", lemma="book", upos="NOUN")`，同时把 `language` 设为 `"eng"`。

| `reason` | `ok` | 如何判断和处理 |
| --- | --- | --- |
| `ok` | `true` | 真正命中。`synset_id` 和 `ili` 标识待查词命中的义项，`path` 的末项是根标签。 |
| `upos_exempt` | `true` | 如「他」被标为 `PRON`，在查词前已豁免。若要查它，调整 `skip_upos`。 |
| `uncertain_no_lexeme` | `true` | 待查词为空或该词性下没有义项，`uncertain: true`。先核对语言、中心词、词元和角色 `pos`，添加根无法补齐缺失的词条。 |
| `target_no_sense` / `reference_no_sense` / `event_no_sense` | `false` | 同样查不到义项，但 `oov` 设为了 `"reject"`。 |
| `target_not_physical` / `reference_not_physical` / `event_not_physical` | `false` | 查到了义项，但没有路径到达允许的根。`not_physical` 是沿用的名称，即使检查的是动词也会出现。 |
| `not_checked` | `null` | 该角色未启用或未声明。 |

**第四步：复查整句。** 准备一个 UTF-8 的 `sample.jsonl`，例如写入一行 `{"content":"桌子上的书是我昨天买的。"}`。用已存在的输出目录 `results/` 和新的输出名试跑；`--no-llm-screen` 会保留句法分析和词网检查。

```bash
python -m extract sample.jsonl -f config_files/localization/extract/dependency_rules.json5 --nlp-backend stanza --language cmn --no-llm-screen -t results -o role_check
```

在 Stanza / spaCy 的主输出 `results/role_check.jsonl` 中查看 `extraction.attempts[].role_checks`，在拒绝明细 `results/role_check.rejected.jsonl` 中查看 `attempts[].role_checks`。先确认 `word`、`lemma`、`upos` 是否对应预期中心词，再看 `reason`、`path`。

以这条样例和默认中文 Stanza 配置为例，`figure`「书」和 `ground`「桌子」都命中 `physical entity`，`event` 为 `optional_absent`。可选角色缺失不否决候选；一旦出现并启用，检查失败就会否决。若 `attempts` 为空或只有 `no_structural_match`，应先检查分词、锚点词表和依存规则，程序还没查到角色词义。

遇到 `SemanticGateUnavailable` 时核对报错中的英文根词、词性、词网版本和数据目录。缺依赖、缺词网、数据库或关系读取失败都不能靠 `oov` 放行。确认修改后把该文件的 `version` 加 1，重新运行 `extract`；旧语料不会自动重判。

对应实现：[配置解析与词网匹配](../../extract/lexeme_check/semantic_gate.py) · [候选选择](../../extract/role_extract/spatial_selection.py) · [判定明细写出](../../extract/runner.py) · [词网校验命令](../../utils/download/download_wn_models.py)。
