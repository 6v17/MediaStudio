# Stage S M1 — SSC1 Canonicalizer / Strict JSON Parser

## 0. 状态与边界

- 实现：`scripts/s6_acceptance_ssc1.py`，纯Python标准库、验证-only；不import MediaStudio/MLT/音频/Worker/UI。
- 测试：`tests/test_phase1847c3_m1_ssc1.py`，纯确定性测试；未运行MLT/300秒/Stage C。
- 依据：`docs/phase1847c3-stage-s-acceptance-standard-v1-3-proposal.md` §2.1–§2.2、§2.5。
- 本轮只实现M1；没有Schema完整校验、snapshot collector、orchestrator、receipt、ACL、WORM或campaign runner。
- 测试通过仅是纯函数结果，不是Stage S/RT-CA验收或实际运行能力。

## 1. 模块边界与API

`parse_json_bytes(bytes)`：

- 严格UTF-8无BOM、无非法/截断编码、无孤立surrogate；
- 输入为紧凑JSON值；拒绝字符串外任何RFC JSON空白、注释、trailing comma、trailing bytes/newline；
- 拒绝decode后重复key（包括转义别名），所有层级；
- 仅允许object/array/string/boolean/null/signed64整数；禁止浮点、指数、NaN/Infinity；
- JSON escape `\uXXXX`及合法surrogate pair解码为对应Unicode scalar；writer再按SSC1输出。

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

`source_snapshot_digest/source_snapshot_id/source_snapshot_envelope`：

- 拒绝body内出现`source_snapshot_sha256`/`source_snapshot_id`，避免自引用；
- `digest=SHA256(SSC1(body))`，`id="sha256:"+digest`完整一一绑定；
- envelope附body/digest/id，不再hash envelope。

`is_strict_int`仅`type(value) is int`；`is_strict_bool`仅`type(value) is bool`，供M2引用。

## 2. 与v1.3对照

|v1.3规则|M1实现|
|---|---|
|UTF-8无BOM/无尾随字节|显式BOM拒绝、严格decode、紧凑token parser；空白/尾随拒绝|
|重复decoded key拒绝|`object_pairs_hook`逐object检查解码后key，转义相同key拒绝|
|浮点/指数/NaN/Infinity拒绝|`parse_float`/`parse_constant`硬失败；writer不接受float|
|signed64整数|parser与writer双向范围检查，包含MIN/MAX|
|整数最短、无前导0|writer以str(int)；parser由严格JSON语法+整数正则检查，`-0`规范为`0`|
|bool严格区别于int|writer按精确type分支，True/False→true/false；严格谓词；int子类拒绝|
|key UTF8字节排序|writer用`key.encode('utf-8')`排序|
|转义规则|独立`_write_string`逐码点；测试覆盖全部U+0000–001F|
|非ASCII literal/不normalize|UTF-8输出literal；composed/decomposed保持不同bytes/digest|
|非循环body digest/source id|仅body hash，body嵌digest/id字段拒绝，envelope不改digest|

## 3. 测试

**82 passed in0.35s**，命令：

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

全量Python回归（M1新增测试并入）：**615 passed in132.29s**，exit0；本轮未跑MLT/300秒/campaign。

## 4. 标准歧义/解释记录

1. **输入空白**：v1.3称输入须RFC8259，又说无尾随字节/换行、array/object不得含额外空白。M1按更严格读法：输入为紧凑JSON，字符串外任何空白都拒绝；canonicalization仍会规范化key排序、合法escape形式、`-0`等非最短输入。若标准原意是允许任意RFC whitespace再归一化，需M1/M2前澄清；当前没有放宽canonical bytes。
2. **`-0`输入**：它属于合法JSON整数零但不是最短表示。M1接受并规范化为`0`；canonical output永不写`-0`。标准只明确输出最短，未明确是否拒绝非最短输入。
3. **顶层值**：v1.3标准body是object，因此`parse_object_bytes`强制object；底层`canonical_bytes`/`canonicalize_bytes`可处理标量/数组以测试通用向量。M2决定哪些schema允许哪些值。
4. **schema职责分离**：M1不检查source/manifest/verdict未知字段、required/error enum或状态聚合；那是M2/M7。M1只保证bytes/parser/整数与digest基础。

## 5. 未覆盖/未做

- 没有Schema Validator（M2）、source snapshot collector、路径/Windows file identity、环境脱敏集成。
- 没有Windows ACL/不可变snapshot、DLL/pyc/Worker加载验证、orchestrator/receipts/WORM、campaign runner。
- 没有修改生产/历史raw/审查，也没有运行MLT/300秒/Stage C。
