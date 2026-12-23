# Stage S M1 / M1.1 — SSC1 Canonicalizer / Strict JSON Parser

## 0. 状态与边界

- 实现：`scripts/s6_acceptance_ssc1.py`，纯Python标准库、验证-only；不import MediaStudio/MLT/音频/Worker/UI。
- 测试：`tests/test_phase1847c3_m1_ssc1.py`，纯确定性测试；未运行MLT/300秒/Stage C。
- 依据：原始v1.3 `docs/phase1847c3-stage-s-acceptance-standard-v1-3-proposal.md` §2.1–§2.2、§2.5，以及：
  - 外部批准记录：`docs/evidence/phase1847c3_stage_s_v1_3_approval_record.json`，SHA-256 `64de37081b44bd9cec5d7a5bb1849c4c068cb637f053d108b1b63a482081b129`（第四轮APPROVE仅批标准文本，不批M1实现/RT-CA/Stage S等）；
  - SSC1澄清errata E1：`docs/phase1847c3-stage-s-ssc1-whitespace-errata.md`，SHA-256 `27dea9e0b1cef3e345b0f12cc5270867bd94b0698d988d4f6af742fd6ffb5e3a`（绑定原标准SHA-256 `06183b5b…`；M1.1独立审查前为待审澄清）。
- M1.1在M1基础上修审查P1/P2；仍只有纯验证parser/writer/digest/envelope检查；没有Schema完整校验、snapshot collector、orchestrator、receipt、ACL、WORM或campaign runner。
- 测试通过仅是纯函数结果，不是Stage S/RT-CA验收或实际运行能力。

## 1. 模块边界与API

`parse_json_bytes(bytes, *, max_bytes=None)`：

- **SSC1 strict-input validator，不是通用RFC8259 parser**：接受RFC8259值语法的严格子集；字符串外任何whitespace（首尾/换行/token间）均拒绝，依据errata E1。
- 严格UTF-8无BOM、无非法/截断编码、无孤立surrogate；
- 输入为紧凑JSON值；拒绝字符串外任何空白、注释、trailing comma、trailing bytes/newline；
- 拒绝decode后重复key（包括转义别名），所有层级；
- 仅允许object/array/string/boolean/null/signed64整数；禁止浮点、指数、NaN/Infinity；
- JSON escape `\uXXXX`及合法surrogate pair解码为对应Unicode scalar；writer再按SSC1输出。
- `_validate_strings`为迭代栈遍历，不再消耗Python调用递归；
- `max_bytes`是可选调用方资源预算，默认None不设低于协议的硬限制；超预算在decode前抛`SSC1ResourceLimitError`。

`parse_object_bytes(bytes)`：同严格parser且顶层必须object。

`canonical_bytes(value)`：独立writer，不调用`json.dumps`：

- 精确type检查，拒绝float、Decimal、int/bool子类、tuple/set等非协议类型，不静默强转；
- object key必须是str，按UTF-8原始字节无符号字典序；
- 无insignificant whitespace；
- bool输出true/false；整数输出唯一最短十进制；signed64范围外拒绝；
- 转义严格`\" \\ \b \f \n \r \t`、其余U+0000–001F用lowercase `\u00xx`；非ASCII直接UTF-8 literal、不转义`/`、不做Unicode normalization、拒绝孤立surrogate。

`canonicalize_bytes(bytes)` = strict parse + independent writer；`is_canonical_bytes(bytes)`要求输入已等于其canonical输出（否则False，不产生digest）。

`sha256_canonical(value)`：对canonical bytes做SHA-256 lowercase hex。

`minimal_body_digest(body)`：只hash body对象，不添加digest/id字段。

`source_snapshot_digest/source_snapshot_id/source_snapshot_envelope/verify_source_snapshot_envelope`：

- 拒绝body内出现`source_snapshot_sha256`/`source_snapshot_id`，避免自引用；
- `digest=SHA256(SSC1(body))`，`id="sha256:"+digest`完整一一绑定；
- envelope附**独立plain副本**body/digest/id，不再hash envelope；原body之后被修改不影响已生成envelope。
- `verify_source_snapshot_envelope`在消费时重算digest/id；body、digest、id、字段集或类型不一致抛`SSC1EnvelopeDigestMismatch`，不把已变异envelope当有效。

`is_strict_int`仅`type(value) is int`；`is_strict_bool`仅`type(value) is bool`，供M2引用。

## 2. 与v1.3/E1对照

|v1.3规则|M1实现|
|---|---|
|UTF-8无BOM/无尾随字节|显式BOM拒绝、严格decode、紧凑token parser；E1明确字符串外任何空白/尾随均拒绝，parser非通用RFC parser|
|重复decoded key拒绝|`object_pairs_hook`逐object检查解码后key，转义相同key拒绝|
|浮点/指数/NaN/Infinity拒绝|`parse_float`/`parse_constant`硬失败；writer不接受float|
|signed64整数|parser与writer双向范围检查，包含MIN/MAX|
|整数最短、无前导0|writer以str(int)；parser由严格JSON语法+整数正则检查；E1明确输入`-0`允许并规范为`0`，输出永不`-0`|
|bool严格区别于int|writer按精确type分支，True/False→true/false；严格谓词；int子类拒绝|
|key UTF8字节排序|writer用`key.encode('utf-8')`排序|
|转义规则|独立`_write_string`逐码点；测试覆盖全部U+0000–001F|
|非ASCII literal/不normalize|UTF-8输出literal；composed/decomposed保持不同bytes/digest|
|非循环body digest/source id|仅body hash，body嵌digest/id字段拒绝，envelope不改digest；独立副本+消费时重新核验|

## 2.1 M1.1审查问题对应

|Finding|修订|
|---|---|
|P1-1 whitespace标准歧义|新增E1 errata绑定原标准SHA；明确严格输入子集/任何串外空白拒绝/非通用RFC parser|
|P1-2批准记录|新增approval record绑定原commit/blob/SHA及第四轮APPROVE范围；原标准不改|
|P1-3深层递归异常|`_validate_strings`改迭代；decoder RecursionError→SSC1JSONError；writer循环/过深→SSC1Error不返回部分digest；可选max_bytes预算|
|P1-4 Vector2自证|预期对象改独立手写嵌套字面量；parse、canonical bytes、直接hashlib SHA分别验证|
|P2-1 `-0`|E1明确允许输入规范为0；output永不-0|
|P2-2 envelope可变引用|envelope从canonical bytes重建独立plain body；新增verify消费时核验body/digest/id|

## 3. 测试

**M1.1: 90 passed in0.36s**，命令：

```text
python -m pytest tests/test_phase1847c3_m1_ssc1.py -q
```

覆盖：

- v1.3两个标准向量字节与SHA完全一致；
- 空对象/数组、嵌套结构、key UTF8排序；
- 正负整数、signed64 MIN/MAX、越界writer/parser拒绝、`-0→0`；
- bool/int严格谓词与不互换，int/bool子类/float/Decimal/tuple/set拒绝；
- 所有U+0000–001F转义、引号、反斜线、`/`规范化、literal é/nonBMP😀；
- 合法surrogate pair解码、孤立surrogate（escape/raw UTF8/直接writer/key）拒绝；
- 重复decoded key（嵌套、转义别名、Unicode escape）拒绝；
- 浮点/指数/NaN/±Infinity拒绝；
- BOM、非法/截断UTF8、无效类型、空白outside strings、尾随bytes/newline、注释/trailing comma拒绝；
- canonicalization幂等、`is_canonical_bytes`拒绝非canonical形式；
- 不同`PYTHONHASHSEED`子进程得到相同canonical bytes与digest；
- source body digest/id/envelope非循环、嵌digest字段拒绝。
- AST断言模块只import标准库，不依赖MediaStudio/MLT/音频/Worker/UI。
- M1.1新增：decoder可接受范围deep256往返、超Python decoder能力深嵌套明确SSC1JSONError、writer过深/循环list/dict SSC1Error无部分digest、可选输入预算拒绝/非法预算拒绝、Vector2独立预期、envelope原body变异隔离及篡改body/digest/id/shape/type拒绝。

全量Python回归（M1.1）：**623 passed in113.23s**，exit0。

历史M1测试证据仍保留：`docs/evidence/phase1847c3_m1_ssc1_checks.json`与旧日志记录的是修复前82/615结果，不删除/不覆盖。M1.1专项与全量结果另记新日志和`docs/evidence/phase1847c3_m11_ssc1_checks.json`。

## 4. 已由E1澄清的解释记录

1. **输入空白**：E1明确严格输入策略，任何字符串外空白都拒绝；parser不是通用RFC8259 parser。canonical output无空白；仍规范化key排序、合法escape形式、`-0`等非最短输入。
2. **`-0`输入**：E1明确允许并规范化为`0`；canonical output永不写`-0`。
3. **顶层值**：v1.3标准body是object，因此`parse_object_bytes`强制object；底层`canonical_bytes`/`canonicalize_bytes`可处理标量/数组以测试通用向量。M2决定哪些schema允许哪些值。
4. **schema职责分离**：M1不检查source/manifest/verdict未知字段、required/error enum或状态聚合；那是M2/M7。M1只保证bytes/parser/整数与digest基础。

协议不规定最大嵌套深度或输入字节数；上层调用者负责资源预算。M1.1提供可选`max_bytes`，没有设置低于协议的默认硬上限；无法处理的深层输入必须显式`SSC1Error`，不返回部分canonical/digest。

## 5. 未覆盖/未做

- 没有Schema Validator（M2）、source snapshot collector、路径/Windows file identity、环境脱敏集成。
- 没有Windows ACL/不可变snapshot、DLL/pyc/Worker加载验证、orchestrator/receipts/WORM、campaign runner。
- 没有修改生产/历史raw/审查，也没有运行MLT/300秒/Stage C。
