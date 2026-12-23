# Stage S Acceptance Standard v1.3 — SSC1 Normative Clarification Errata E1

## 0. 状态与绑定

- **Erratum E1 / M1.1，日期2026-12-23（Asia/Shanghai），待M1.1独立审查。**
- 本errata只澄清已批准的v1.3标准§2.2 SSC1输入/整数边界；**不修改原始v1.3文件**、历史审查或历史raw。
- 绑定原始标准：
  - 提交`c66b577d380250f14d6be1a583c8dbb9f204113f`中的
    `docs/phase1847c3-stage-s-acceptance-standard-v1-3-proposal.md`
  - 文件SHA-256 `06183b5bf9f731f98e5628c9e2e7a8dbb4d97c47a5829c61914fa0a87bf3b433`
  - Git blob `e97b78daf434718ab33f0276dba974c1a07f6574`
- 原标准文件头仍保留历史`PROPOSAL ONLY / NOT APPROVED`字样；外部批准状态由同批新增approval record说明。本errata不把原文改成"approved snapshot"。

## 1. E1 输入是RFC 8259值语法的SSC1严格子集

原v1.3 §2.2同时出现“输入必须RFC8259 JSON对象”与“无尾随字节/换行、不得含额外空白”表述。现明确采用更严格解释：

1. SSC1 parser接受RFC 8259的JSON **value语法**（object/array/string/true/false/null/integer）作为SSC1严格子集，但**不接受RFC 8259可选的insignificant whitespace**。
2. 字符串外任何whitespace均非法并被拒绝：
   - 输入首部/尾部空白、尾随换行；
   - `{ "a":1 }`、`{"a": 1}`、`[1, 2]`中的格式空白；
   - key/value/冒号/逗号周围tab/LF/CR/space。
3. 字符串内部空格、escaped `\n`等是数据，不是insignificant whitespace；parsing按JSON escapes正常解码。
4. canonical output绝不含字符串外任何非必要whitespace，也无尾随换行/NUL。
5. parser/API必须命名为**SSC1 strict-input validator**或等价；它不是通用RFC8259 parser，不应宣称接受任意RFC whitespace。若将来提供宽松RFC parser，它只能是另一个API，不能替代SSC1 canonical输入门。
6. Core `parse_object_bytes`对标准body要求顶层object；通用`canonical_bytes`/canonicalize仍可对已允许JSON值输出SSC1 bytes用于测试/嵌套。

## 2. E1 整数边界：`-0`与最短表示

- v1.3 §2.2限定signed 64-bit整数、输出最短十进制。现明确：
  - 输入`-0`是合法JSON整数零（并非负零浮点），SSC1 parser**允许接受**并规范化为Python int `0`；
  - canonical writer永远输出`0`，不输出`-0`、正号、前导零、小数或指数；
  - 正负signed64范围包含`-2^63..2^63-1`；超界拒绝，不截断/浮点化。
- 这是canonicalization对合法非最短输入的归一化，不是静默修复非法输入。

## 3. 深度、规模与资源边界

- SSC1协议不规定最大嵌套深度或最大输入字节数；M1不引入低于协议的默认硬限制。
- Parser若因Python decoder/实现能力无法处理（如`RecursionError`）必须以声明的`SSC1Error`失败，不泄漏原生异常、不返回部分输出。
- Writer遇到循环list/dict或非协议类型必须显式失败，不返回部分canonical bytes或digest。
- 上层调用者负责资源预算：可在调用parser前/通过允许的显式`max_bytes`参数限制输入；预算拒绝也必须是明确`SSC1Error`子类。M1保持验证库，不设正式campaign的预算数值。

## 4. Envelope防御性语义

- Source snapshot body digest仅对body canonical bytes计算；body不得嵌`source_snapshot_sha256`/`source_snapshot_id`。
- `source_snapshot_envelope`必须产生与输入body独立的plain JSON结构，外部再修改原body不得悄悄改变envelope内容。
- 消费envelope前必须重新校验：body digest与store digest一致且id=`sha256:`+digest；若body/digest/id任何不一致必须显式失败，不得仍当有效。
- M1.1新增`verify_source_snapshot_envelope`实现，envelope不再因原body的可变alias自动有效。

## 5. 与原始v1.3的关系

- 本errata不删除/改写v1.3任何原句；它解决M1独立审查指出的歧义，解释采用严格输入策略及`-0`规范化。
- 不改变固定profile/T=100ms、D_k+T、对齐、全ticks、最少两次/全AND、UX独立、资源NOT_EVALUATED等任何验收门槛。
- 不授予M1、M2或任何RT-CA/Stage S/Stage C PASS。
