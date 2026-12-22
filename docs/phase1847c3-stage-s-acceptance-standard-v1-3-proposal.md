# MediaStudio Stage S Acceptance Standard v1.3 Proposal

**PROPOSAL ONLY / NOT APPROVED.** 本文件是待独立审查草案，不生效、不授权实现或测量、不给任何项目发PASS，也不表示Stage S/正式播放通过。

- 初稿基线HEAD：`392362ed2e8ad9e6e65a431e6367fa0470ffe327`（v1.2提交）；本次小修基线`e566ac74f01754c9e43d64da08e8a33da5d335eb`（v1.3初稿）。
- 只新增本设计文档；v1/v1.1/v1.2、三轮审查、provenance附注、历史raw全部原样保留。
- 本轮无代码/测试/MLT/300秒/Stage C/正式播放改动或运行。
- 当前事实不变：S6.4硬数据完整性、硬供给、播放前置和**证据容量/清理**有通过证据，历史provenance关闭；**资源容量与泄漏只是RESOURCE_OBSERVED，不是PASS，仍NOT_EVALUATED**；RT-CA未批准、不追授S6.4；UX未建立；旧S6失败与旧WAV路径保留。

## 1. 保留的边界与版本标识

1. 固定profile ID仍为**`S6-normal-fixed-100ms-v1.1`**（历史profile标识，不因标准版本改名）；`T=100_000_000ns`、nominal19200B/tick、192000B/s、normal prebuffer96000B、caps384000B/readchunk32768B固定，不从run参数放宽。
2. `time.perf_counter_ns`同运行同单调clock；仅批准对齐计划（逐tick验证`S_k==D_k`）；所有预定ticks必须`call_start_ns<D_k+T`且`call_return_ns<D_k+T`，最后tick检查虚拟`D_last+T`；prebuffer等待不纳入。
3. 全ticks、不删首尾/outlier、不best-of；分布只强制报告，不参与弱准入；`overdue`布尔不作通过条件；非对齐/其它profile→NOT_EVALUATED。
4. ≥2个程序性独立新验证进程/新Worker/新Handle正式runs，各≥300s/≥3000ticks；每个最终**宣称的S1/S2 scope各自至少2个有效正式runs**；所有注册run完整有效且within才PASS，全部AND。预检不算正式run；跨scope联合PASS须各scope独立满足最低集合（两scope至少4个正式runs）。
5. RT-CA仅是弱catch-up准入，不是UX/质量/长期稳定性/容量。没有任何UX数值SLO；RS-F容量/泄漏在工具与协议未批准前NOT_EVALUATED；不因标准修订启动Stage C/正式播放。
6. 本v1.3批准前仍不生效。保留机器token兼容：
   - **`rt_quality.status`字面值仍固定为`NOT_DEFINED_IN_V1_2`**，不因标准版本更新重命名。它在这条标准线v1.2/v1.3中语义均为“RT质量/余量标准未定义”，不是对历史结果的追溯。
   - `ux_slo.status`仍固定`NOT_ESTABLISHED`。
   - `verdict_schema`升级为`mediastudio.stage_s.acceptance_verdict.v1.3-proposal`；`weak_admission_only`始终严格true（所有PASS/FAIL/NOT_EVALUATED）。

## 2. F1 — Canonical bytes、路径、工具身份与环境信息

### 2.1 非循环的body/envelope digest

避免把digest写进被hash对象导致循环：

- `source_snapshot_body`是规范对象（schema/profile/approved_code_commit/entries等，不含自身digest/id）；
  `source_snapshot_sha256 = lowercase_hex(SHA-256(SSC1(source_snapshot_body)))`；
  `source_snapshot_id = "sha256:" + source_snapshot_sha256`（完整digest一一绑定）。Envelope只附digest/id，不把envelope自己再hash。
- `campaign_manifest_body`同理不含manifest digest/最终approval commit；
  `manifest_sha256 = lowercase_hex(SHA-256(SSC1(manifest_body)))`。审批记录/启动收据/最终verdict引用该digest，不修改body。
- Digest算法固定SHA-256；hex lowercase ASCII。不得hash pretty-printed文件文本；hash确定性的canonical bytes。文件SHA用文件原始字节，不用canonical JSON化。

### 2.2 SSC1 canonical JSON规范（versioned determinism）

SSC1仅用于本框架的snapshot/manifest/verdict已批准JSON body：

- 输入必须RFC 8259 JSON对象；编码UTF-8无BOM、无尾随字节/换行；非法UTF-8/孤surrogate/truncated→拒绝。不得Unicode normalization（不做NFC/NFKC转换）；不同码点序列是不同值，不对文件路径做字体/大小写折叠改名。
- 允许类型：object、array、string、boolean、null、JSON整数；**禁止浮点/指数/NaN/Infinity**；整数按最短十进制ASCII（负号、无前导0）表示，限定实现统一的有符号64-bit范围；超过范围/非整数→INVALID。
- object key必须string；同一decoded key重复→拒绝；array/object不得含注释/trailing comma/额外空白。**未知字段/非法字段按闭合schema拒绝。**
- 输出无任何insignificant whitespace：`,`和`:`后无空格；token仅ASCII字面`null,true,false`。
- Object按UTF-8编码后的key字节做无符号字典序排序（UTF-8码点序）；array保持输入顺序（只有规范明确要排序的entries/roles才在序列化前按规定排序）。
- string使用JSON双引号；必须转义`"`、`\`、控制U+0000..001F：`\b,\f,\n,\r,\t`用短转义，其余控制用lowercase `\u00xx`；非ASCII码点直接UTF-8输出，不转成`\u`（不得转义`/`）；不得输出无效转义。测试向量见§2.5。
- 实现应只接受上述子集；同一逻辑对象必须唯一canonical bytes。标准文档的JSON示例是合法JSON；机器body禁止`|`占位枚举，enum值必须单个合法字符串。

### 2.3 Entry、路径与文件身份

- `entries`是数组；每项字段先经闭合schema允许（role/roles、kind、path、git_blob、sha256、size_bytes、Win32 identity等），**未知字段拒绝**。以一个物理文件一条entry为原则；同文件多角色用去重排序的`roles`，不建重复entry。
- `kind`仅：`repo_tracked`、`repo_untracked_approved`、`external_tool`、`external_fixture`。正式被测代码/生产输入不允许repo_untracked_approved；该kind仅可用于审查明确批准的只读fixture副本并记录origin SHA，不能绕Git source审核。
- `repo_tracked`：path是approved_code_commit git tree中的精确repo-relative POSIX名字（`/`、区分Git大小写、无前导`./`、无`..`、无绝对盘符）；从**git blob对象字节**计算SHA-256并与checkout文件核对；记录object format+git_blob。工作树改名/大小写别名/行尾过滤器导致字节不同→sha mismatch/SOURCE_INVALID；不得把canonical hash建立在会转换行尾的checkout文本上。
- 外部路径：不接受相对路径/单文件命令名。以Win32打开句柄后取得最终绝对路径（如GetFinalPathNameByHandleW等价）、卷序列号、文件ID、size/SHA；记录实际路径原大小写。比较用卷序列号+文件ID防大小写/别名重复；记录路径仅作可读定位。
- 路径必须绝对、规范化Win32最终路径、分隔符统一`\`、无`.`/`..`组件、无尾随分隔符（根除外）、无未批准ADS；Windows大小写不敏感别名以file identity去重；不能通过大小写改名绕过protected路径。
  **任何symlink/junction/mount point/reparse point**出现在source/protected/staging路径或其不信任祖先→`REPARSE_POINT_FORBIDDEN/SOURCE_INVALID`，不得默默follow到别处以避allowlist；如确需特定只读external工具路径，必须由manifest逐路径批准其最终identity且仍不得指向可写source。
- entry排序键完整定义：先`kind_rank`（repo_tracked=0, repo_untracked_approved=1, external_tool=2, external_fixture=3），再`path`的UTF-8原始字节序，最后role列表规范文本；role字符串在entry内去重按UTF-8字节排序。任一(kind,path)重复、任何物理file identity重复、roles为空/重复→拒绝。排序在canonicalize之前。
- protected路径集至少包含所有被测repo_tracked源码、验证脚本/helper/tests、配置、生产/PCM依赖、被运行import或执行的证据目录内文件；由批准manifest列出并用最终physical identity核对，不能只按字符串前缀比较。

### 2.4 工具版本与运行时身份

- `tool_runtime`至少记录：manifest逻辑名、实际解析并执行的绝对最终路径、文件SHA-256/size、Win32卷/file identity、版本输出（来自实际执行文件而非PATH命令名）、必要loaded模块/库/build标识。不能只写`ffmpeg`/`mlt`/PATH名称。
- 来源身份基于执行字节hash；版本字符串辅助人类审查。若无法确定实际执行的是哪个binary/loaded library或换了未记录版本→`TOOL_IDENTITY_UNPROVEN`，相关run NOT_EVALUATED，不能PASS。
- 任何tool cache/插件/脚本子进程若影响PCM/时序，需列入source entries或证明其内容不影响测量；证据/临时输出不算tool source。

### 2.5 可复现规范向量

SHA-256对UTF-8 canonical bytes（不是显示文本的加换行/pretty形式）：

1. 逻辑对象`{"b":2,"a":["x","é","\n"],"nested":{"z":true,"a":null}}`
   Canonical bytes（显示转义）：
   ```text
   {"a":["x","é","\n"],"b":2,"nested":{"a":null,"z":true}}
   ```
   实际其中`\n`是两个ASCII字符反斜线+n的JSON转义，`é`是literal UTF-8 C3 A9；UTF-8 bytes长56。
   **SHA-256=`8239b6770acc38636181933d79ff981b71ec59894dc9da27dc876044b84846dd`**
2. Synthetic canonicalizer fixture（占位hash不是批准文件）：
   ```json
   {"approved_code_commit":"392362ed2e8ad9e6e65a431e6367fa0470ffe327","entries":[{"git_blob":null,"path":"docs/README.txt","roles":["doc"],"sha256":"0000000000000000000000000000000000000000000000000000000000000000","size_bytes":0},{"git_blob":null,"path":"scripts/example.py","roles":["helper"],"sha256":"1111111111111111111111111111111111111111111111111111111111111111","size_bytes":1}],"profile_id":"S6-normal-fixed-100ms-v1.1","schema":"mediastudio.stage_s.source_snapshot_body.v1.3-proposal"}
   ```
   上述排序后canonical UTF-8 bytes长493；
   **SHA-256=`598c9844941fa88ab74d185bba5c73f3c089bd133a61362d90bc57088b0ec779`**。
   此第二向量只验证canonicalizer，不表示entries满足角色/真实hash/零长度文件等业务schema。
3. Must reject：`{"a":1,"a":2}`重复key；`1.0`/`1e2`；NaN；非UTF-8；BOM；trailing bytes；unknown field；重复path/file identity；未排序entries。错误测试只验证必须拒绝，不产生合法digest。

### 2.6 环境信息分类与脱敏

|类别|是否纳入digest/raw|规则|
|---|---|---|
|影响行为的稳定配置|纳入semantic snapshot|预批准allowlist名称、值、来源（profile常量/文件/注册表等）；值有hash|
|行为相关环境变量|仅allowlist纳入source|如明确影响解释器/工具行为的非敏感变量；名称+确切值/编码；未列入者不作为输入|
|volatile OS环境|不纳入source digest|PID、时间、TEMP/用户会话、非行为性OS变量只记录一般环境摘要或排除，不能使两run source hash不同|
|凭证/敏感信息|**永不写原值到公开证据/snapshot**|API key/token/password/secret/用户隐私一律排除；若profile依赖凭证则不能批准为可复现测量，不用秘密当source hash材料|

- 不转储全部env/完整PATH/用户名主目录；工具以§2.4解析身份替代PATH；环境仅记录必要名称、稳定非敏感值或脱敏presence标记；不能把低熵秘密的普通hash当匿名。`SSC1` digest计算之前也不得把secret原值收进body；是否泄漏由批准schema/白名单检查，不由hash掩盖。
- Windows绝对工具路径是身份所需；原始canonical body需按批准证据访问级别保存。若路径/参数包含凭证或用户秘密则不能纳入公开raw；对外报告只能用预先批准的脱敏显示，不可偷偷改写canonical body仍冒充同一digest。

## 3. F2 — 运行期间Source不可变

### 3.1 前后hash的能力边界

运行前/后重算source snapshot证明的只是两个采样时刻文件字节与清单一致；**不能证明**：

- 两次之间未发生改动后又恢复；
- 实际加载/执行的字节就是snapshot（TOCTOU、静态import缓存、Worker子进程另读路径）；
- 内存被改、OS被调试、其它进程读取了不同版本。

因此v1.1/v1.2“运行中任何变化→INVALID”的强保证，不能仅由before/after检查宣称已获得；若仅有该检查，状态为`RUNTIME_IMMUTABILITY_UNVERIFIED`（RT NOT_EVALUATED），仍是来源检测失败，不是PASS。

### 3.2 必须评估/验证的不可变执行机制

以下三个保证层必须**全部成立**；可以组合多种Windows机制实现同一层，但三层的保证不能互相替代：

1. **执行内容来源（正确副本）**：从经批准source snapshot materialize出的专用副本执行；副本由批准git blob/外部文件创建并核hash，置于与可写工作区分开的独立存储。只证明“我们有一个正确副本”，不等于实际运行读该副本，也不防执行期间被替换。
2. **写入隔离（不可变执行环境）**：用受控restricted token/ACL/只读共享/只读沙箱等禁止测量进程及其Worker写、删、替换、重定向source/import路径；仅“只读属性”或同用户自愿不改不够。必须真实Windows验证无symlink/reparse逃逸、无其它可写副本/缓存顶替import路径、运行身份不能自行改回ACL权限。只证明“不可写”，不证明内容正确或实际加载哪些文件。
3. **实际执行绑定（验证加载的就是批准字节）**：验证验证进程及真实Worker的启动路径/command line/继承的受控import路径指向该只读snapshot；核实际加载的生产模块/文件（Windows加载器/批准只读telemetry或等价，不能只信被测代码自报）的规范路径、file identity（卷/file ID/creation time适宜字段）及字节hash与snapshot一致。Worker必须从同一只读snapshot启动并加载同一批准生产文件，不落回可写工作区或其它副本。只做加载后hash检查而允许运行中替换，只能检测不能防止，不补足第2层。
4. 三层都必须有可审计证明且互相绑定同一snapshot digest/run id。运行中若检测到修改/替换/加载路径或file identity偏离，立即latch `SOURCE_RUNTIME_MUTATED/SOURCE_INVALID`；即便恢复、最终SHA正确也不能清。

缺少任一层、无法验证实际加载字节、只做前后hash或只有文档措施，均为`RUNTIME_IMMUTABILITY_UNVERIFIED`（前置无效、RT NOT_EVALUATED），不是PASS。

仅改文档机制不等于实现；任何生产启动方式/ACL/sandbox/加载路径改变要单独设计、威胁审查、Windows验证，不得在本轮或偷偷通过测试脚本改生产。若实现后仍有无法封堵的TOCTOU窗口，必须明确并在标准中降级/拒绝PASS，不能把“验证边界”写成全保证。

## 4. F3 — Manifest批准锚点与可信启动收据

### 4.1 统一版本名

- `standard_id = "MediaStudio.StageS.AcceptanceStandard.v1.3-proposal"`。
- `manifest_version = "mediastudio.stage_s.campaign_manifest.v1.3-proposal"`；
  `verdict_schema = "mediastudio.stage_s.acceptance_verdict.v1.3-proposal"`。
- 不再出现`S1.2-proposal`/`manifest_version:"1.2"`混写；历史文档不改。

### 4.2 Manifest body必填与批准锚点

`manifest_body`至少：campaign_id UUID、manifest_version、standard_id冻结标识/source_snapshot digest/id/profile_id、approved_code_commit、run_plan、required_run_count、coverage_scope、environment_profile指定class/环境、approval_target（待审角色/对象，不嵌最终不可计算commit）、aggregation固定AND、staging_root/allowlist。

- `required_run_count == len(run_plan) >= max(2, 2*len(coverage_scope))`；缺失/不等/非整数→manifest INVALID。run_id为规范UUID全局唯一；order必须1..N连续唯一；每个scope合法S1/S2枚举；staging路径按§2.3 canonical唯一且与source/protected不相交；**coverage_scope是预先声明要宣称的范围，必须等于run_plan.scope并集，且每个列出的scope在run_plan中至少有2个不同run_id**。计划超出宣称范围、宣称范围仅1个run或未声明scope不能外推→manifest INVALID。
- 批准锚点必须是**独立不可变对象**，不能是可变分支名或普通字符串：建议由独立审查者在批准流程生成`approval_record`并提交到Git，记录`approval_commit`（完整commit SHA）、`approval_record_path`及git blob id。`approval_record`至少：
  `schema`、campaign_id、manifest_sha256、source_snapshot_sha256/id、profile_id、approved_by（角色/独立审查者标识）、approved_at UTC、approved_scope/restrictions、`manifest_ref`（immutable blob/commit）。
- 审批记录/锚点必须与manifest/source/profile逐项一致；首run receipts/raw引用manifest_sha与approval commit/blob。批准记录只能在实际审批后产生，不能在manifest body内自循环hash；审批提交可形成证据only后代，不能改source snapshot。审批对象是canonical manifest bytes digest，不是文件名。
- SHA-256本身不等于防篡改存储：真正的不可变由独立Git批准提交/受保护审计存储保证；若证据/锚点被覆盖删除或无法取得→campaign_integrity INVALID，NOT_EVALUATED。

### 4.3 受信父orchestrator启动协议

正式run只能由批准版本、已审查的**独立父orchestrator**启动；它不计入被测Worker资源/时长，但其脚本/版本/可执行字节须列source tool identity，运行自身与receipt目录不得由被测Worker有写权。

推荐可执行协议：

1. 获取campaign专用独占launch lock；核对approval anchor→manifest源/profile/plan/预算；核对无未登记receipt/额外正式run；核对source snapshot和staging路径未存在（no-clobber）。
2. **先创建子验证进程为suspended（或等价在用户代码执行前暂停的Windows机制）**，由父OS API取得child PID+process creation FILETIME、parent PID+creation、run_id/command/image/实例关系；子代码此时不能运行/写raw。
3. 用append-only收据log/独立WORM存储写`START_RECEIPT`，包含sequence、campaign_id、manifest_sha256、approval_anchor、run_id、parent{pid,creation_FILETIME,start_utc}、child{pid,creation_FILETIME,image/version}、source_snapshot_sha256、staging_path。收据写后flush/fsync（如FILE_FLAG_WRITE_THROUGH/目录flush等Windows等价）并读回验证；收据本身hash链/防覆盖。
4. **只有收据持久化成功后才恢复子进程执行**。从此刻起该run已启动并计入结果，不因raw尚未出现而忽略。
5. 子进程创建/恢复失败、启动中断、parent崩溃都按§5 per-run状态处理；不得重用run_id再试。

### 4.4 失败闭合

- **收据写失败/磁盘满/权限失败**：不得resume子进程；终止suspended child且保留launcher错误记录；不得把该run算within。Campaign不能PASS；如需补测/重试必须新campaign单独授权，不能自动retry-to-green。若连错误记录都写不下，内存stderr不足以宣称验收，只能报告无有效证据。
- **parent在收据持久化前崩溃**：未resume child从未进行用户测量，本run不是已启动TICK；manifest未完成→campaign NOT_EVALUATED；后续需新授权/恢复协议，不自动继续。
- **parent在收据持久化后、resume前崩溃**：有收据即计入启动；该run未完成→INCOMPLETE_INTERRUPTED；campaign不得PASS。
- **resume后parent/child崩溃、超时、强杀**：收据+部分raw保存，run INCOMPLETE_INTERRUPTED；不能删除/重写候选raw，不自动重试。
- **磁盘满导致raw半写/损坏**：保留原始字节及hash/大小，标INCOMPLETE或INVALID_EVIDENCE；不得补写覆盖成完整raw。合法完整raw也必须独占创建、完成seal后不再改。
- **manifest外额外正式run**：即使raw有效，也令整个campaign_integrity INVALID，不能被动忽略；额外run receipts/bytes保存。批准范围内的未启动plan run仍NOT_STARTED。
- `orchestrator`本身hash/版本或收据存储完整性不通过→campaign INVALID；不能用“父进程失败所以不算失败”洗掉已启动收据。

## 5. F4 — Per-run封闭枚举、优先级与Campaign聚合

### 5.1 Per-run状态（唯一合法枚举）

`run_tick_bound_observation.status`仅允许：

```text
NOT_STARTED
INCOMPLETE_INTERRUPTED
INVALID_EVIDENCE
HARD_PREREQUISITE_FAIL
TICK_BOUND_WITHIN
TICK_BOUND_VIOLATED
```

单个run按以下**首匹配优先**分类（不因后续成功清除）：

1. `NOT_STARTED`：无本run持久化START_RECEIPT且未启动；manifest预列不等于启动。
2. `INCOMPLETE_INTERRUPTED`：有收据但无完整封存raw，或超时/崩溃/强杀/父中断/只半写；部分raw仅保留证据，不因其展示越界就授valid FAIL或PASS。
3. `INVALID_EVIDENCE`：完整raw存在，但**该run局部**的raw schema/类型/全ticks数量/clock/timing partition/该run source snapshot或dirty/ancestry/raw-to-receipt绑定/provenance/staging/observer/capacity/机器字段任一无有效证明或不一致。来源类问题保留各自独立`source_integrity`结果并可同时INVALID，不把它悄悄归为供给。此状态是**run-local**，不应单独把`campaign_integrity`设为INVALID；未知额外正式run等campaign-global协议违反见§5.2，不归作某个run的局部错误。
4. `HARD_PREREQUISITE_FAIL`：raw/source/证据形式有效，但hard supply、t_play前置、生命周期清理或其它既定硬前置FAIL。raw可保留越界诊断值，但本次RT弱准入不评价（不得当有效TICK_BOUND_VIOLATED）。
5. 前置全有效后，对全部预定ticks计算：任一`call_start_ns>=D_k+T`或`call_return_ns>=D_k+T`→`TICK_BOUND_VIOLATED`；否则全部ticks满足、数量≥3000且覆盖≥300s→`TICK_BOUND_WITHIN`。不能删除/重试/挑选。

`run_tick_bound_observation`至少严格字段：`run_id`,`status`（上述enum）、`started_receipt_id`（NOT_STARTED为null，其余必填）、`complete` bool、`expected_ticks`/`observed_ticks`整数（未完成可null或实际计数）、`all_ticks_within_bound`（仅两类TICK_BOUND_*分别true/false，其它null）、`violated_tick_indices`整数数组（无则空）、`reason_codes`封闭枚举数组。类型由§7严格校验。

### 5.2 Campaign完整性及RT状态

**必须把run-local证据问题和campaign-global协议/锚点问题分开；只有全局失效才令`campaign_integrity=INVALID`。**

#### 5.2.1 Campaign-global INVALID的严格范围

只有以下campaign级事实令`campaign_integrity.status=INVALID`：

- 审批锚点缺失/不可取得/不被信任，不能绑定manifest canonical bytes；approval record的manifest_sha256/source_snapshot/id/approved_code_commit/profile_id/scope等与manifest或source不一致；审批对象不是被使用的manifest。
- manifest canonical/body/schema无效，`required_run_count != len(run_plan)`、run_id重复、order重复/不连续、scope非法、宣称scope无足够注册runs、staging/source重叠等manifest全局结构错误。
- 全局receipt ledger完整性失效：链/sequence重复冲突、收据被删改、有manifest外额外正式run；或无法确定正式run集合。单个已注册run自己的收据缺失/raw绑定失败只影响该run（NOT_STARTED/INVALID_EVIDENCE），不等于ledger全局失效；若不能判断是本地缺失还是全局篡改则按全局INVALID保守fail-closed。
- orchestrator/approved tool/source snapshot全局锚点本身不匹配或不可验证，无法确定campaign是否按批准source；或全局provenance/staging/审批证据缺失至无法确定协议身份。
- 非上述全局问题的单个run raw schema/type/timing/该run source dirty或hash mismatch/观察器或局部清理错误，**只把该run置INVALID_EVIDENCE（或相应run状态）**，不得升级campaign INVALID。

`campaign_integrity=INVALID`：整个campaign没有有效最终验收结论，`rt_ca_admission.status=NOT_EVALUATED`；不得借另一个看似within的run补PASS。仍完整保留每个run的独立`run_tick_bound_observation`（若有有效越界事实，显示其`TICK_BOUND_VIOLATED`，不能删除）、hard/provenance结果；它们不能产生campaign-level RT PASS。此全局规则与“一个有效run越界锁存campaign FAIL”不同，后者只用于`campaign_integrity=VALID`、无效发生在另一个run的局部证据的情况。

#### 5.2.2 Campaign-integrity VALID的聚合与scope覆盖

`campaign_integrity=VALID`时，RT campaign按以下顺序：

1. **PASS**：manifest每个注册run均存在、完整、有效、前置全部通过且状态全为`TICK_BOUND_WITHIN`；并且`coverage_scope`中**每个宣称scope各至少2个不同run_id的正式run都within**（每run≥300s/≥3000ticks）。全局最低≥2不替代每scope≥2。
2. **FAIL**：只要存在至少一个完整有效run为`TICK_BOUND_VIOLATED`，即使其它run局部INVALID/中断/hardfail或某scope数量不足，也FAIL；不能抹去已成立的越界事实。`campaign_integrity`仍VALID。
3. **NOT_EVALUATED**：无任何有效`TICK_BOUND_VIOLATED`，但存在NOT_STARTED/INCOMPLETE_INTERRUPTED/INVALID_EVIDENCE/HARD_PREREQUISITE_FAIL，或某宣称scope少于2个有效within正式run。无有效collection不能PASS。

|已注册runs最终per-run状态（campaign integrity VALID）|campaign `rt_ca_admission.status`|说明|
|---|---|---|
|全部`TICK_BOUND_WITHIN`且每个宣称scope≥2个有效正式runs|**PASS**|全部完整有效、前置通过、全部ticks within|
|至少一个`TICK_BOUND_VIOLATED`，其余可任意/scope数量可不足|**FAIL**|一个完整有效run的真实越界已成立，不被其它局部无效抹去|
|无`TICK_BOUND_VIOLATED`，但任一run非`TICK_BOUND_WITHIN`，或某scope有效within runs<2|**NOT_EVALUATED**|无有效越界证据，但集合不完整/RT前置失败/scope覆盖不足，不能PASS|

|Run1|Run2|Campaign-global|RT campaign|独立结果|
|---|---|---|---|---|
|VIOLATED|INVALID_EVIDENCE（run-local）|VALID|FAIL|Run1有效越界保留；Run2局部无效保留；不升级campaign INVALID|
|HARD_PREREQUISITE_FAIL|WITHIN|VALID|NOT_EVALUATED|hard supply/lifecycle/precondition各自FAIL；不改写成RT FAIL或PASS|
|NOT_STARTED|WITHIN|VALID|NOT_EVALUATED|未启动run不能以另一个pass补足|
|WITHIN|INCOMPLETE_INTERRUPTED|VALID|NOT_EVALUATED|所有有效runwithin仍无完整集合PASS|
|WITHIN|WITHIN，scope覆盖足够|VALID|PASS|仅此时campaign弱准入PASS|
|WITHIN|INVALID_EVIDENCE（run-local）|VALID|NOT_EVALUATED|缺有效集合，不能PASS|
|VIOLATED|HARD_PREREQUISITE_FAIL|VALID|FAIL|有效run越界已成立；hard独立FAIL保留|
|全部局部INVALID/中断/未启动|—|VALID|NOT_EVALUATED|不发部分PASS|
|任一行内有效run VIOLATED|任一行内其它状态|INVALID（真实全局失效）|NOT_EVALUATED|无有效campaign verdict，但保留该run VIOLATED原始观察|
|S1×1 WITHIN + S2×1 WITHIN且claim两scope|—|VALID|NOT_EVALUATED|每scope仅1个；联合宣称需每scope≥2（总≥4）；不能借总2次PASS|

- `rt_ca_admission.scope`必须精确等于manifest `coverage_scope`，只包括每个scope都满足PASS条件的范围；本campaign不支持只挑选某个scope从中宣称PASS除非manifest/批准本来只宣称该scope且有2个该scope runs。跨scope联合认证不得用一个scope的结果补另一个。
- PASS仅是对manifest列明profile/scope/环境的弱准入；不是UX/质量/长期稳定性/容量。
- `rt_quality.status`无论campaign integrity、RT status为何都严格`NOT_DEFINED_IN_V1_2`；`ux_slo.status`始终`NOT_ESTABLISHED`；`weak_admission_only`始终true。它们不由RT状态推导。

## 6. F5 — 独立进程与可信身份

- **每个正式run必须使用独立新验证进程、独立新Worker进程、独立新Handle实例和独立run UUID/raw路径。**删除“最好”；同一验证进程内串行两个Handle不算两次正式run。禁止并发两正式run/同时full tests/其它MLT。
- 可信父orchestrator启动前记录parent PID+creation FILETIME、child PID+creation FILETIME（suspended阶段由OS API取得，见§4.3）、启动UTC、session/token类只读背景标识（如可得且不泄密，明确具体Win32字段）。
- Worker身份至少Worker PID+process creation FILETIME+parent关联+退出时间/rc。由批准验证代码/父OS API从真实process handle取得并核对，不能只信子进程自报字符串。PID可被Windows复用；比较/绑定用creation time+实例关系，不以PID不同判独立，不在旧PID上等待新进程。
- Handle：每次真实新对象；`handle_instance_uuid`仅为验证层创建/逻辑关联ID，**不是Windows kernel object identity**。记录创建UTC、closed/false after、绑定Worker PID+creation time；必要时可另记录OS handle/object信息但不得把UUID冒充内核身份。前run关闭/清理后才创建后run Handle/Worker。
- 启动失败无child→无有效receipt/计入失败，不伪装完成；parent crash boundary依§4.4。程序性独立两窗口不等于统计独立或长期稳定。

## 7. F6 — 闭合、严格且不可简写的机器Schema

`verdict_schema=mediastudio.stage_s.acceptance_verdict.v1.3-proposal`；验证用JSON Schema2020-12或等价，但必须实现全部规则：

- 根及每个嵌套object均`additionalProperties:false`，required全部声明；不得未知字段/扩展旁路。诊断数据只能在独立`diagnostics`命名空间且不参与任何status判定；禁止把其字段alias为verdict。
- `status`枚举是独立JSON字符串值：`rt_ca_admission.status ∈ {"PASS","FAIL","NOT_EVALUATED"}`；**不是**字符串`"PASS | FAIL | NOT_EVALUATED"`。`campaign_integrity.status∈{"VALID","INVALID"}`；per-run enum见§5。无大小写/空白容错、无任意外加值。
- 类型严格：整数是JSON number且整值不超范围，必须拒绝JSON bool作为整数；bool字段必须JSON bool（`weak_admission_only` schema `const:true`，不接受1/"true"）；字符串/数组/object/null按声明。未完成run可null的字段需明确nullable，禁止对其它状态null。
- 验证递归整个campaign verdict、manifest、每个run observation、收据/审批引用与raw绑定；任何未知字段、错type、缺字段、错误enum、重复/不一致field→INVALID_EVIDENCE。
- 禁止在verdict/摘要/渲染层出现泛化`realtime=PASS`、`realtime_status=PASS`、`realtime_pass=true`、`overall_realtime=PASS`或任何暗示整体实时质量通过的字段别名。建议schema/渲染allowlist仅读`rt_ca_admission.status`并同时输出固定qualification；未知顶层字段拒绝。
- 示例**合法JSON**（值只是结构示例，本轮未批准/未产生该结果）：

```json
{
  "verdict_schema": "mediastudio.stage_s.acceptance_verdict.v1.3-proposal",
  "campaign_integrity": {"status": "VALID", "reason_codes": []},
  "rt_ca_admission": {
    "status": "PASS",
    "weak_admission_only": true,
    "profile_id": "S6-normal-fixed-100ms-v1.1",
    "campaign_id": "00000000-0000-4000-8000-000000000000",
    "manifest_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
    "scope": ["S2_VIDEO_PLACEHOLDER"],
    "reason_codes": ["ALL_REGISTERED_RUNS_TICK_BOUND_WITHIN"]
  },
  "rt_quality": {"status": "NOT_DEFINED_IN_V1_2"},
  "ux_slo": {"status": "NOT_ESTABLISHED"}
}
```

- 示例仅显示结构，占位zero hash/UUID不是任何实际证据；真实PASS必须由完整campaign聚合产生，单run不得伪造campaign PASS。`run_tick_bound_observation`严格schema见§5.1，非四值TICK状态的数值字段按nullable表。
- 人类报告必须完整保留限定，例如标题“RT-CA ADMISSION only — weak catch-up bound; NOT UX-SLO/quality/long-term stability: PASS”。不能简写成“实时通过/达标”。测试未来应验证别名拒绝、strict bool/int分离、状态优先级和错误类型fail closed。

## 8. F1–F6逐项对照

|第三轮 Finding|修订位置|解决方式|
|---|---|---|
|F1 canonical/路径/工具/敏感env|§2|SSC1确定性字节规范、排序/拒绝规则、Windows path/file identity/reparse、tool实际hash、环境分类与脱敏、2个可复现digest向量与拒绝例|
|F2 运行期不可变|§3|明确before/after只证明两时刻；不可变执行环境、实际加载路径/file identity/hash绑定三层必须全部成立，不得互相替代；未实现完整组合则RUNTIME_IMMUTABILITY_UNVERIFIED/NOT_EVALUATED|
|F3 manifest anchor/收据/失败|§4|approval record在不可变Git commit/blob作锚；版本统一；manifest必填/唯一/去重；suspended child→持久化START_RECEIPT→resume；核对parent-child identity；crash/diskfull/spawn/extra run fail-closed|
|F4 per-run/campaign状态|§5|六值per-run封闭enum+首匹配优先级；run-local INVALID不升级campaign-global INVALID；只有审批/锚点/receipt ledger等全局失效才NOT_EVALUATED；campaign VALID下有效VIOLATED仍锁存FAIL；PASS全AND且每个宣称S1/S2 scope至少2个有效正式run|
|F5 independence/PID|§6|必须新验证进程/Worker/Handle；父OS API creation FILETIME等可信关联；PID复用边界；UUID非kernel identity；程序性独立非统计|
|F6 schema|§7|JSON Schema闭合additionalProperties false递归、独立enum非竖线字符串、严格type/null、weak bool const true、固定quality/ux、单run不能campaign PASS、合法结构示例|

## 9. 工具现状与未解决风险

1. **以上全部新机制仍是要求，尚未实现/测试**：SSC1 canonicalizer、source manifest/tool identity collector、只读snapshot执行/sandbox、approval-anchor流程、append-only receipts/orchestrator、per-run/campaign aggregator、闭合schema validator均不存在于当前S6.4工具。不得把v1.3文字当已有能力或获批实现。
2. 当前S6.4 raw是历史；不追溯填新字段/不改SHA/来源附注不变。现有单次脚本不能直接跑两次并声称符合v1.3。
3. 真实Windows ACL/token/sandbox/loaded-module验证、suspended创建/收据顺序、PowerShell/Git处置、工具hash/loaded libraries可行性需独立Windows设计/验证。不能擅改生产启动/调度priority/affinity/ACL。
4. 两次窗口只是程序性独立观测，不长期保证；Windows/外部负载可能>100ms导致FAIL，不放宽/不删样本/不自动重试。
5. RS-F的Handle type/owner/age、PrivateBytes/Commit遥测仍缺；现有ProcessResourceSampler只有总数/RSS/WorkingSet/累计CPU等。新只读Windows instrumentation设计/实现/验证前，资源容量/泄漏仍NOT_EVALUATED；Handles29,934仍未查明。
6. UX-SLO未建立，StageS整体/正式播放仍未通过，StageC不启动；旧WAV保持正式路径。
7. 本v1.3只形成提案；须下一轮独立证伪/批准后才可谈实现，任何实现为后续单独任务。

## 10. v1.3小修记录（第四轮审查前）

- **历史结论纠正**：将含糊的“S6.4硬数据/供给/容量PASS”改正为“硬数据完整性、硬供给、播放前置和证据容量/清理通过；资源容量/泄漏仅RESOURCE_OBSERVED，仍NOT_EVALUATED”。资源容量没有PASS，不追授。
- **F2补强**：§3.2从“至少一种机制”改为三层**全部成立且互补**：正确只读snapshot副本、不可写执行环境、实际加载路径/文件身份/hash与批准snapshot绑定；仅只读副本/仅ACL/仅加载后hash均不能替代完整不可变证明。
- **F4边界**：§5.1/§5.2明确run-local INVALID_EVIDENCE与campaign-global INVALID的范围；局部run无效不再升级campaign invalid，因此有效run的TICK_BOUND_VIOLATED仍锁存RT FAIL；只有审批/manifest/全局receipt ledger/source锚点等全局失效才令campaign_integrity INVALID、RT NOT_EVALUATED，并保留每run观察。
- **Scope覆盖**：§1/§4/§5明确每个最终宣称的S1/S2 scope各至少2个不同run_id的有效正式run；两scope联合宣称至少4个（每scope2个），全局总数≥2不能替代；每scope仍≥300s/≥3000ticks、全部注册run AND。
- 修订仍为PROPOSAL ONLY/NOT APPROVED；v1/v1.1/v1.2历史审查/raw不改，新增工具仍未实现，不启动第四轮以外实验/审批或Stage C。

**v1.3 PROPOSAL ONLY / NOT APPROVED.**
