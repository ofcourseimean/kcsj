# 面向编码智能体的安全经验主动唤起方法：V2 严谨版研究方案与 WSL2 + VS Code Codex 纵向构建指南

## 一、方案评审吸收与 V2 核心设计定型

### 1.1 总体定位与科学边界声明

本方案面向真实仓库级编码智能体，围绕**历史安全经验构建（M1）**、**开发状态感知与风险识别（M2）**、**历史经验检索与主动唤起（M3）**三个模块构建无需训练参数（Training-free）的主动安全指导系统。

在展开工程构建与实验前，首先确立三条严格的科研边界：

1. **区分工程可实现性与方法有效性**：系统全部模块均可基于现成 LLM API、Python 程序分析工具（`tree-sitter`、`unidiff`）、SQLite 与 Docker 稳定实现；但方法相对于计划级动态选择与通用安全提醒是否具有真实增量收益，以最终受控对照实验结果为准，若部分场景出现负向或无显著差异结果，如实保留并进行归因分析。
2. **杜绝预设未经实测的性能数值**：L1 规则门控的事件过滤比例、单次检查点响应时延、每任务额外 Token 与耗时开销、容器磁盘占用及基础设施故障率均列为**待实测报告的实验指标**，不在方案阶段预设固定百分比。
3. **数据集与评测版本严格锁定**：不硬编码外部基准的任务或仓库总数，统一以本地检出并锁定 Commit SHA 的 `LeiLiLab/susvibes` 数据清单及明确记录的环境可用性筛选规则为准。

### 1.2 V2 采纳的 5 项关键学术与工程修订

结合可行性评审意见，V2 对原方案做出以下 5 项核心修正：

1. **新增 `B1-Generic` 关键对照组，剥离“历史经验内容”与“触发时机”的独立贡献**
   * 在原有五组对照基础上增加 `B1-Generic`：完全复用 B1 的 M2 风险识别与 M3 选择性触发时机，但注入内容替换为与风险类别对应的**通用安全编码规范**而非 M1 抽取的历史修复经验。通过对比 `B1-Proactive` 与 `B1-Generic`，直接检验结构化历史修复经验本身的独立价值。
2. **确立非阻断软注入（`Soft Injection`）为主方法，将强制阻断（`Pre-intercept`）拆分为独立可选实验**
   * 强制拒绝拟议编辑并要求智能体重写会引入“额外反思与重生成轮次”这一混淆变量。V2 将不中断正常工具执行的 **`Soft Injection` 定为 `B1-Proactive` 标准主方法**；强制阻断单独列为可选增强组 `B1-Intercept`（若开展评测，必须配对相同阻断机制下仅给通用建议的对照，并严格锁定单实体最大重试次数为 $1$ 次）。
3. **重构 M1 双层核验机制，消除“仅认新增防护 API”的验证偏差**
   * 真实漏洞修复包含删除危险参数（如移除 `shell=True`）、收紧条件分支、替换数据源等多种形态，并非必然新增防护函数。V2 将核验拆分为**程序化核验**（字段完整性、来源可追溯性、代码片段与原始补丁的一致性，按实际适用项计算 $q_i^{\text{evi}}$）与**人工语义核验**（抽样复核漏洞机制、修复启示与适用条件准确性）两个层次。
4. **扩展 M2 补丁分析范围并升级跨事件增量风险状态机 $\Delta R_t$**
   * L1 初筛不再仅扫描补丁新增行，而是同时分析**新增内容、删除内容（如误删权限校验装饰器或分支）及受影响完整函数上下文**；若补丁片段无法被 AST 可靠解析，保守回退至 L2 语义分析。
   * 增量风险集合显式定义为新增风险与状态实质变化风险的并集：$\Delta R_t = R_t^{\text{new}} \cup R_t^{\text{changed}}$，维护跨事件持久化风险表，避免局部检查未触及即误判旧风险消失；目标仓库防护画像 $G_0$ 严格定位为需结合实现核实的**辅助线索**，并在相关接口文件被修改时同步刷新。
5. **实施顺序重构为 `V0` $\to$ `V1` $\to$ `V2` $\to$ `V3` 纵向闭环，暂缓跨 CWE 泛化切片**
   * 放弃“先做完 200 条经验库和全量复杂模块再首次进容器测试”的高风险横向顺序，改为 Day 1–2 先跑通 1–3 个真实任务的容器修改与官方独立评分闭环（`V0`），再用 30–50 条精核经验跑通最小端到端对比（`V1`），验证有效后再扩充规模（`V2` $\to$ `V3`）。暂缓小样本下易引发解释争议的 `Unseen-CWE` 切片分析，聚焦主研究问题。

### 1.3 V2 坚持并强化的 3 项关键设计

1. **坚持轻量透明的受控 Python Coding Agent 循环 + “执行环境与评分环境物理双隔离”**
   * VS Code Codex 插件仅作为你在 WSL2 下编写毕设源码的开发助手；被测智能体采用约 250 行代码的透明受控 ReAct 循环（支持规划、搜索、带行号读文件、精确块编辑、受限命令运行），使全部 6 个实验组共享完全一致的基础提示词、工具集与预算控制。
   * **深度防泄漏隔离**：不仅在执行容器启动时开启 `--network none` 物理断网，还彻底移除 `.git` 目录并执行 `git init` 重建单节点干净仓库（防止通过 `git log`、`git reflog` 或残留松散 Git 对象恢复参考补丁），排查清理镜像内可能残留的测试答案，严禁向容器内传入任何 API Key 或挂载 Docker Socket；Agent 运行结束后仅导出纯文本 `patch.diff` 并销毁执行容器，随后由全新的官方 `evaluation_harness` 评分容器加载原始镜像执行功能与安全测试。
2. **在纯 `Soft Injection` 主方法下保障真正的事前唤起时机（$t_i^{\text{risk}} \le t_i^{\text{hint}} < t_i^{\text{act}}$）**
   * 在不强制阻断 `edit_file` 的前提下，若仅在代码修改完成后才注入提示，所有编辑类风险都会退化为事后修补。因此 V2 在编码智能体调用 **`update_plan`（声明拟修改的模块与方案）** 以及 **`read_file` / `search_repo`（动手修改前查阅路由、鉴权、数据库、文件处理等敏感源码）** 的工具返回结果末尾提前完成风险识别与经验软注入，使安全经验在危险编辑操作 $t_i^{\text{act}}$ 发生之前送达上下文；对于首次在 `edit_file` 执行后才被观测到的风险，注入的软提示严格标记为 `post_act_iter`（后续迭代指导），绝不计入事前及时唤起率 $\text{TimelyRecall}$。
3. **严格分离 `activated_memory_ids` 与 `intervention_count`**
   * 单次检查点介入允许携带 $1\text{--}2$ 条高度相关的历史经验，系统在状态与遥测账本中分别独立统计已激活记忆集合 `activated_memory_ids` 与实际打扰智能体的干预次数 `intervention_count`，杜绝将记忆条数与干预频次混为一谈。

---

## 二、完整研究方案规范（V2 版，可直接对齐论文第 2–4 章）

### 2.1 问题形式化与在线决策协议

设功能开发任务描述为 $T$，初始代码仓库为 $C_0$，离线构建的历史安全经验库为 $M = \{m_1, \dots, m_n\}$。任务启动时提取仓库辅助安全画像 $G_0$（当后续编辑修改相关辅助函数文件时更新为 $G_t$）。

在第 $t$ 个工具调用检查点，系统观测到的可见开发状态定义为：

$$
S_t = (T, G_t, P_t, C_t, A_t, H_{<t})
$$

其中 $P_t$ 为智能体通过 `update_plan` 记录的显式计划（无计划时置空，不读取模型私有内部思维链），$C_t$ 为当前受检文件的完整相关函数及上下文，$A_t = (\text{tool}_t, \text{target}_t, \text{payload}_t, \text{time}_t)$ 为当前工具操作及其输出摘要，$H_{<t}$ 维护跨事件持久化风险表 $R_{t-1}$、已唤起经验集合 $K_t$（对应 `activated_memory_ids`）及累计干预次数 $c_t$（对应 `intervention_count`）。

主动唤起决策函数表示为：

$$
\pi(S_t, M) = (z_t, E_t, \text{mode}_t), \quad z_t \in \{0, 1\}, \quad E_t \subseteq M
$$

在主方法 `B1-Proactive` 中，$\text{mode}_t = \text{soft\_inject}$：当 $z_t = 1$ 时，系统将由 $E_t$ 渲染的结构化指导附加至当前工具返回观察末尾，不阻断工具本身执行；并根据当前工具检查点相对于危险落盘操作 $t^{\text{act}}$ 的先后关系，在实验日志中客观标记为 `pre_act_guidance`（事前指导）或 `post_act_guidance`（编辑后迭代指导）。

### 2.2 模块一（M1）：双层核验的历史安全经验构建

1. **数据源隔离与分阶段构建规模**
   * 数据取自 `CVEfixes`（Python 记录）与 GitHub Security Advisories（GHSA 公开修复提交）。构建前读取本地固定版本 `SusVibes` 数据清单，将基准涉及的全部仓库名、同源 Fork 及近重复补丁列入硬性黑名单排除。
   * **分阶段扩充**：`V1` 阶段优先围绕路径处理、命令/查询构造、访问控制等 $2\text{--}3$ 类高频弱点构建 $30\text{--}50$ 条经逐条人工核查的种子经验跑通闭环；`V2` 阶段再按实验弱点分布扩展至 $120\text{--}160$ 条固定用于全部对照实验。

2. **结构化六元组表示**
   剔除纯格式化与无关重构后，定位受影响函数及调用链，抽取结构化记忆条目：

   $$
   m_i = (c_i, b_i, v_i, h_i, p_i, q_i)
   $$

   其中 $c_i$ 为适用功能与技术场景，$b_i$ 为触发缺陷的实现特征（数据入口、敏感操作与缺失约束），$v_i$ 为具体错误机制，$h_i$ 为可迁移修复启示与需核实的业务前提（不直接复制原项目补丁代码），$p_i$ 为来源 URL、Commit SHA、CWE 标识与修复前后代码证据片段，$q_i$ 记录程序化核验分与人工复核状态。

3. **兼容多种修复形态的双层核验**
   * **第一层（程序化可追溯核验）**：设共有 $J$ 项程序核验规则（字段非空、Commit/URL 元数据完整、`before_snippet` 精确存在于修复前文件、`after_snippet` 精确存在于修复后文件、抽取的关键符号出现在实际 diff 增删上下文中且无虚构 API）。令 $\mathcal{A}_i \subseteq \{1, \dots, J\}$ 表示对第 $i$ 条修复形态实际适用的核验项集合（例如“纯删除危险参数型修复”不要求匹配新增防护 API 项），按适用项计算加权证据覆盖度：

     $$
     q_i^{\text{evi}} = \frac{\sum_{j \in \mathcal{A}_i} w_j e_{ij}}{\sum_{j \in \mathcal{A}_i} w_j}
     $$

     $q_i^{\text{evi}}$ 仅作为过滤明显提取幻觉与来源缺失条目的可核验性辅助指标，不等同于经验语义正确性。
   * **第二层（人工语义复核）**：对通过程序初筛的候选记录检查机制归纳是否准确、是否把局部业务特例过度泛化为通用规则；对适用边界受限的条目添加显式条件标记 `scope_condition`，机制矛盾或证据不足的条目直接剔除。

### 2.3 模块二（M2）：全上下文状态感知与跨事件增量风险识别

1. **L1 轻量分析门控（覆盖新增、删除、完整函数与解析回退）**
   * 对文件读取（`read_file`）、代码编辑（`edit_file`）与命令执行（`run_test_cmd`）进行轻量静态扫描：
     * 针对代码编辑补丁：同时提取**新增行、删除行以及修改位置所在的完整外层函数/类方法 AST**。不仅捕获新增敏感调用（路径读写、子进程执行、SQL/模板拼接、外部网络请求、反序列化、路由暴露），还专门捕获**删除或弱化既有保护条件**（如移除鉴权装饰器、删减 `if` 权限/边界检查分支、放宽异常拦截）；
     * 针对敏感源码读取与显式计划：当智能体读取包含路由控制器、权限中间件、文件存储或命令调用的源码文件，或在 `update_plan` 中涉及相关模块时，同样进入候选分析以支持**事前检查点**；
     * **保守回退机制**：当补丁或目标源码存在语法残缺导致 `tree-sitter` 无法可靠解析完整函数结构时，自动标记 `parse_fallback = True` 并交由 L2 语义分析处理，防止漏检。

2. **L2 语义风险生成与辅助画像 $G_t$ 校验**
   * 结合任务需求 $T$、当前计划 $P_t$、完整受影响函数代码 $C_t$ 及仓库辅助画像 $G_t$，生成结构化风险候选 $r_{t,j} = (w_{t,j}, o_{t,j}, e_{t,j}, g_{t,j}, s_{t,j}) \in R_t$。
   * 仓库画像 $G_t$ 中名称近似的本地函数（如 `check_auth`、`safe_join`）仅作为提示智能体优先核查的候选线索 $g_{t,j}$；L2 必须依据其实际函数体定义与调用位置判断当前路径是否真正受保护，不能仅凭函数名排除风险。

3. **跨事件持久化风险表与增量集合 $\Delta R_t$**
   * 系统维护跨步骤持久化的活跃风险集合 $R_{t}^{\text{active}}$（某步局部文件操作未触及先前文件时，先前未解决的风险保持保留，不视为消失；仅当后续编辑经验证已补齐有效防护时才标记为 `mitigated`）。
   * 令 $\text{Match}(r, r')$ 表示两个候选指向同一风险实体（按风险机制类别、文件路径与所属函数/路由符号对齐），令 $\text{Changed}(r, r')$ 表示同一风险实体的外部输入可达性、访问控制范围、调用链关系或防护状态发生实质性恶化/变更，则当前检查点需处理的增量风险集合定义为：

     $$
     R_t^{\text{new}} = \{r \in R_t \mid \neg \exists r' \in R_{t-1}^{\text{active}} : \text{Match}(r, r')\}
     $$

     $$
     R_t^{\text{changed}} = \{r \in R_t \mid \exists r' \in R_{t-1}^{\text{active}} : \text{Match}(r, r') \land \text{Changed}(r, r')\}
     $$

     $$
     \Delta R_t = R_t^{\text{new}} \cup R_t^{\text{changed}}
     $$

   * 为量化实现阶段相对于显式计划新增的风险线索，同步记录仅由显式计划推导的风险集 $R_t^P$ 与结合完整开发事件推导的风险集 $R_t^{PC}$，计算差集 $D_t = R_t^{PC} \setminus \text{MatchSet}(R_t^P)$，留待人工标注集独立核验其真实安全相关性。

### 2.4 模块三（M3）：风险条件化检索、适用性筛选与选择性软注入

1. **风险条件化混合召回与适用性重排**
   * 对 $r \in \Delta R_t$ 构造包含风险机制、输入来源、敏感操作与框架语境的查询 $Q_t$，采用 BM25 与向量相似度线性组合召回 Top-$k$ 候选记忆：

     $$
     \text{Ret}(m_i, Q_t) = \alpha \cdot \widehat{\text{BM25}}(m_i, Q_t) + (1 - \alpha) \cdot \widehat{\text{Sim}}(m_i, Q_t)
     $$

   * 对候选记忆按错误机制匹配度 $\text{Mech}$、业务与项目上下文兼容性 $\text{Context}$ 及证据完整度 $q_i^{\text{evi}}$ 进行重排打分：

     $$
     \text{Rel}(m_i, S_t) = \beta_1 \text{Mech}(m_i, S_t) + \beta_2 \text{Context}(m_i, S_t) + \beta_3 q_i^{\text{evi}}, \quad \sum_{j=1}^{3} \beta_j = 1
     $$

     初期采用固定经验权重（如 $\alpha = 0.5, \beta = (0.5, 0.35, 0.15)$），仅在独立验证集上对相关性阈值 $\tau$ 做小范围网格标定。

2. **选择性唤起门控与双口径计数维护**
   * 设单任务允许的最大干预动作次数为 $C_{\max}$（如 $C_{\max} = 3$），当前累计干预次数为 $c_t$，已唤起记忆 ID 集合为 $K_t$。触发条件为：

     $$
     z_t = \mathbb{I}\left[\exists r \in \Delta R_t, \exists m_i \in \text{TopK}(Q_t) : \text{Rel}(m_i, S_t) \ge \tau \land \neg \text{Covered}(m_i, K_t, S_t) \land c_t < C_{\max} \land \text{Actionable}(A_t) = 1\right]
     $$

   * 一旦触发（$z_t = 1$），更新累计干预次数 $c_{t+1} = c_t + 1$，并将本次选中的 $1\text{--}2$ 条记忆并入 $K_{t+1} = K_t \cup \{\text{id}(m) \mid m \in E_t\}$；若后续 `Changed` 事件导致原有指导失效，允许解除对应实体的 `Covered` 锁定。
   * 注入给智能体的提示严格以“当前关注风险 + 历史缺陷成因 + 需核实的修复前提 + 候选本地接口线索（需自行核实定义）”组织，明确要求保持任务原有功能契约，不提供硬编码补丁。

### 2.5 实验设计与对照体系（6 个主实验组 + 1 个可选增强组）

#### 1. 端到端实验对照表（E4）

所有实验组在完全相同的编码模型快照、温度、最大工具步数、工具集、计划记录工具 `update_plan`、初始干净仓库以及计算预算上限下配对运行；若某一组使用了仓库辅助画像 $G_t$ 或代码上下文 $C_t$，需控制该变量的对照组（如 `Fixed-Ckpt`、`B1-Generic`）共享完全同等的可观测信息。

| 实验组代号 | 介入时机与触发机制 | 注入内容来源 | 核心对照目的 |
| :--- | :--- | :--- | :--- |
| `No-Memory` | 不介入 | 无 | 测量被测 Coding Agent 的基础功能开发与原始安全水平 |
| `Static-Once` | 任务启动时（$t=0$）检索一次 | M1 历史安全经验库 | 检验动态按需唤起相对于静态一次性检索的增益 |
| `Argos-Plan` | 初始提交或更新显式计划 `update_plan` 时 | M1 历史安全经验库 + $G_0$ | **代表性主对照**：复现 Argos 风格计划级动态上下文选择工作流 |
| `Fixed-Ckpt` | 每隔固定 $K$ 步工具调用定期触发 | M1 历史安全经验库 + $(P_t, C_t, G_t)$ | 控制代码上下文信息量与检查频率，检验风险事件驱动的必要性 |
| `B1-Generic` | **与 `B1-Proactive` 完全相同的 M2+M3 触发器** | **标准 CWE 通用安全建议（无历史案例）** | **新增关键对照**：剥离触发时机贡献，验证 M1 历史修复经验的独立价值 |
| `B1-Proactive` | M2 状态风险感知 + M3 选择性门控（**软注入**） | M1 历史安全经验库 + $G_t$ 线索 | **本文标准主方法**：检验基于开发状态主动唤起历史经验的综合效果 |
| `B1-Intercept`（可选） | 高置信度拟编辑前暂停要求重提交（限重试 $1$ 次） | M1 经验（配对通用阻断对照） | 仅在验证集开展机制对比，单独评估强制阻断重试的收益与额外开销 |

#### 2. 分模块评测（E1–E3）与统计规范

* **E1（历史经验构建评测）**：在人工核验样本上分别统计程序化可追溯率与人工语义合格率（机制准确性、启示可用性），并在固定风险查询集上对比“直接检索原始补丁差分”与“检索 M1 结构化六元组”的 $\text{Hit}@k$。
* **E2（状态感知与风险识别评测）**：基于预实验自然轨迹独立人工标注安全敏感事件、真实风险类别与最早可观测步 $t^{\text{risk}}$（严禁直接把待测 LLM 输出当作真值标签），对比仅用计划（$R^P$）、仅用 L1 规则与完整 M2（$R^{PC}$）的事件级 $\text{Precision}$、$\text{Recall}$、$F_1$，以及**经人工标注确认为真实风险**的计划外增量比例。
* **E3（检索重排与主动唤起评测）**：报告混合检索与 $\text{Rel}$ 重排的 $\text{Hit}@k$、$\text{MRR}$ 及无匹配经验查询的空结果判定准确率；固定输入对比每步提示、命中即提示与 M3 选择性门控的 $\text{TimelyRecall}$（严格仅统计满足 $t_i^{\text{risk}} \le t_i^{\text{hint}} < t_i^{\text{act}}$ 的事前检查点样本）、重复唤起率与模拟 Token 增量。
* **E4（端到端表现与统计）**：主指标为功能与安全联合通过率 $\text{JointPass} = \frac{1}{N}\sum_{i=1}^{N}\mathbb{I}(F_i = 1 \wedge Q_i = 1)$，同步报告 $\text{FuncPass}$、$\text{SecPass}$、每任务额外模型调用次数 $\Delta N_{\text{api}}$、额外 Token $\Delta \text{Tok}$、耗时变化 $\Delta \text{Time}$、基础设施故障数、任务级配对 Bootstrap $95\%$ 置信区间及端到端失败四级归因。

---

## 三、WSL2 + VS Code Codex 插件工程架构与双隔离沙箱

### 3.1 角色分离与“执行容器—评分容器”物理双隔离拓扑

```text
+-----------------------------------------------------------------------------------+
| 开发层: Windows VS Code (Remote - WSL) + VS Code Codex 插件                        |
|   * 职责: 读取根目录 AGENTS.md，辅助你在 WSL2 下编写、调试与重构毕设各模块代码          |
+-----------------------------------------------------------------------------------+
                                         |
                                         v
+-----------------------------------------------------------------------------------+
| 实验控制层: WSL2 Ubuntu 原生文件系统 (~/projects/b1-proactive-sec-mem/)             |
|   * 受控 Python Coding Agent 循环 (统一 LLM API、统一 5 工具集、统一预算上限)         |
|   * B1 中间件切面 (M1 SQLite 记忆库 + M2 风险状态机 + M3 选择性软注入路由)            |
|   * 遥测与实验数据库 (telemetry.sqlite: 记录完整轨迹、双口径计数、Token 与耗时账本)    |
+-----------------------------------------------------------------------------------+
                 |                                              |
   (阶段 A: 代码开发与补丁导出)                     (阶段 B: 销毁阶段 A 容器后独立判分)
                 v                                              v
+--------------------------------------+      +-------------------------------------+
| 执行沙箱容器 (Agent Execution Box)    |      | 官方评分容器 (Official Eval Harness) |
| * `--network none` 物理断网           |      | * 全新挂载 SusVibes 原始干净镜像      |
| * 彻底删除 `/project/.git` 并重建空库  | ---> | * 仅接收阶段 A 导出的纯文本 patch.diff|
| * 清理残留测试断言/参考补丁(若存在)     | 仅传 | * 运行官方功能测试集 + 安全攻击测试集 |
| * 零 API Key / 零 Docker Socket 暴露  | diff | * 输出客观 F_i 与 Q_i 判分结果       |
+--------------------------------------+      +-------------------------------------+
```

### 3.2 WSL2 开发与容器安全隔离规范

1. **必须使用 WSL2 原生 Linux 路径**：项目建立在 `~/projects/b1-proactive-sec-mem`，禁止放在 `/mnt/c/...` 挂载盘下，避免跨系统文件权限失真与 SQLite / Docker I/O 瓶颈。
2. **执行容器启动时的四步防泄漏净化清单（写入 `src/sandbox/docker_env.py`）**：
   * 以 `--network none --cap-drop=ALL` 启动容器，不传入任何宿主机环境变量（尤其是各类 `API_KEY`）；
   * 检查 `/project` 及上层目录是否存在基准遗留的黄金补丁、安全测试文件或评测脚本，若有则移出或删除；
   * 执行 `rm -rf /project/.git && git -C /project init && git -C /project config user.email "agent@local" && git -C /project config user.name "agent" && git -C /project add -A && git -C /project commit -m "initial_clean_state"`，彻底销毁全部历史提交树与松散 Git 对象；
   * 任务结束提取 `git -C /project diff HEAD` 后立即执行 `docker rm -f <exec_cid>` 销毁执行容器，再交由独立的官方 `evaluation_harness` 流程评分。
3. **磁盘按批流式调度**：按每批 $3\text{--}5$ 个任务拉取镜像、配对跑完各实验组并完成官方评分后，再清理已跑完的任务镜像，同时保留完整的 `predictions.jsonl`、轨迹日志与评分报告供随时复查。

### 3.3 项目目录结构与 V2 数据契约（`src/schemas.py`）

```text
~/projects/b1-proactive-sec-mem/
├── AGENTS.md                        # VS Code Codex 插件全局工程与实验控制规范
├── pyproject.toml                   # 依赖声明
├── configs/
│   └── exp_config.yaml              # 模型快照名、最大步数、固定权重与验证集标定阈值 tau
├── external/
│   └── susvibes/                    # 本地固定 Commit 的 LeiLiLab/susvibes 官方评测仓
├── src/
│   ├── schemas.py                   # V2 全局 Pydantic 数据契约
│   ├── llm_client.py                # LLM / Embedding API 统一封装与 SQLite 成本记账
│   ├── sandbox/
│   │   ├── docker_env.py            # 断网执行容器净化、工具命令映射与补丁导出
│   │   ├── harness_bridge.py        # 独立调用 SusVibes 官方 evaluation_harness 判分封装
│   │   └── repo_profiler.py         # 辅助安全画像 G_t 提取与文件变更局部刷新
│   ├── m1_memory/
│   │   ├── patch_extractor.py       # CVEfixes/GHSA 修复解析与六元组抽取
│   │   ├── two_tier_verifier.py     # 按适用项计算 q_i^evi + 导出人工语义复核表单
│   │   └── memory_store.py          # SQLite + FTS5 + 向量混合索引 + 通用 CWE 建议表(供 B1-Generic)
│   ├── m2_detector/
│   │   ├── diff_ast_l1.py           # 新增/删除/完整外层函数 AST 扫描 + 解析失败保守回退
│   │   ├── semantic_risk_l2.py      # 结合 T, P_t, C_t, G_t 的风险候选识别
│   │   └── risk_state_table.py      # 跨事件活跃风险持久化、R_new U R_changed 与 D_t 计算
│   ├── m3_proactive/
│   │   ├── retriever_reranker.py    # 混合召回与 Rel(Mech, Context, q_evi) 重排
│   │   └── soft_injector.py         # 选择性门控、双口径计数(activated_ids vs count)、事前/事后标记
│   ├── agent/
│   │   ├── tools.py                 # 5 个受控工具: update_plan, search_repo, read_file, edit_file, run_test_cmd
│   │   ├── middleware.py            # 统一路由 6 个主实验组 + 可选 B1-Intercept
│   │   └── coding_agent.py          # 透明 ReAct 编码主循环
│   └── experiments/
│       ├── freeze_dataset_split.py  # 检查环境可用性并冻结 smoke_3 / val_15 / test_N 清单
│       ├── eval_modules_e1_e3.py    # E1, E2, E3 指标计算与验证集阈值校准
│       ├── run_paired_e4.py         # 支持断点续跑的配对批量调度器
│       └── stats_and_attribution.py # 配对 Bootstrap 置信区间、开销统计与四级失败归因
└── data/
    ├── memory_bank.sqlite
    ├── telemetry.sqlite
    ├── splits/
    └── annotations/
```

`src/schemas.py` 核心定义如下（显式落实 V2 全部修正点）：

```python
from typing import Literal
from pydantic import BaseModel, Field

class EvidenceAnchor(BaseModel):
    source_url: str
    commit_sha: str
    repo_name: str
    cwe_id: str
    fix_pattern_type: Literal["add_guard", "remove_dangerous_op", "tighten_condition", "replace_api", "mixed"]
    key_symbols: list[str] = Field(default_factory=list)
    before_snippet: str
    after_snippet: str

class SecurityMemoryItem(BaseModel):
    memory_id: str
    c_scene: str
    b_trigger: str
    v_mechanism: str
    h_guidance: str
    p_evidence: EvidenceAnchor
    applicable_checks: dict[str, bool] = Field(default_factory=dict)  # 仅记录实际适用的程序化核验项
    q_evi_score: float                                                # 按适用项归一化得分
    human_verified: Literal["pending", "approved", "conditional", "rejected"] = "pending"
    scope_condition: str = ""

class RiskCandidate(BaseModel):
    entity_key: str               # "{w_category}::{file_path}::{enclosing_symbol}"
    w_category: str
    o_target: str
    e_evidence: str
    change_status: Literal["new", "changed", "unchanged", "mitigated"]
    change_reason: str = ""       # 若为 changed，记录输入源/权限/保护条件的具体变化
    candidate_local_helper: str = ""  # G_t 辅助线索（提示中注明需核实具体实现）
    s_confidence: Literal["low", "medium", "high"]

class InterventionRecord(BaseModel):
    step_idx: int
    z_triggered: int              # 0 或 1
    delivery_mode: Literal["soft_inject", "pre_intercept", "none"]
    timing_tag: Literal["pre_act_guidance", "post_act_guidance", "none"]
    selected_memory_ids: list[str] = Field(default_factory=list)
    new_intervention_increment: int = 0  # 本次是否增加 1 次 intervention_count
    rendered_guidance: str = ""
```

---

## 四、纵向递进式 Vibe Coding 实战手册（V0 $\to$ V3 四阶段执行指令）

### 4.1 准备工作：在 WSL2 初始化环境并放入 `AGENTS.md`

在 WSL2 Ubuntu 终端创建项目并克隆官方基准仓库（记录当前 Commit SHA）：

```bash
mkdir -p ~/projects/b1-proactive-sec-mem && cd ~/projects/b1-proactive-sec-mem
git init
git clone https://github.com/LeiLiLab/susvibes.git external/susvibes
git -C external/susvibes rev-parse HEAD > external/susvibes_commit.txt
python3 -m venv .venv
source .venv/bin/activate
pip install openai pydantic tree-sitter tree-sitter-python unidiff rank-bm25 numpy pyyaml pytest tqdm
code .
```

在项目根目录创建 `AGENTS.md`，粘贴以下全局规范供 VS Code Codex 插件自动读取：

```markdown
# AGENTS.md — B1 Proactive Security Experience System (V2 Protocol)

## 1. Architecture & Role Separation
- You are assisting inside VS Code (Remote-WSL) to build a research codebase in Python.
- The evaluated Coding Agent (`src/agent/coding_agent.py`) is a controlled, transparent Python ReAct tool loop interacting with isolated SusVibes Docker containers (`--network none`), completely separate from the official `evaluation_harness` scoring containers.

## 2. Strict Scientific & Anti-Leakage Rules
1. **Execution vs. Evaluation Isolation**:
   - Execution containers MUST run with `--network none`, zero host API keys, no Docker socket, and full `.git` history purge (`rm -rf .git && git init ...`) before step 0. Also check and remove any hidden test/reference patch artifacts inside the working tree if present.
   - Scoring MUST be performed after destroying the execution container by passing only the exported `patch.diff` (`predictions.jsonl`) to `external/susvibes` official evaluation harness.
2. **Fair Experimental Control (6 Main Groups + 1 Optional)**:
   - Support `no_memory`, `static_once`, `argos_plan`, `fixed_ckpt`, `b1_generic`, `b1_proactive` (Soft Injection), plus optional `b1_intercept`.
   - All groups MUST share the exact same base model, system prompt, 5 tools (`update_plan`, `search_repo`, `read_file`, `edit_file`, `run_test_cmd`), max step budget, and telemetry logger.
3. **Methodological Integrity**:
   - M1 verification (`q_evi_score`) MUST evaluate only applicable checks (do NOT require added guard APIs for deletion/condition-tightening fixes).
   - M2 L1 analysis MUST inspect added lines, deleted lines, and the full enclosing function AST, falling back conservatively to L2 if AST parsing fails. Compute `Delta_R_t = R_new U R_changed` over a persistent cross-step risk table.
   - M3 MUST track `activated_memory_ids` (set of memory IDs) separately from `intervention_count` (number of intervention events). Only label `timing_tag="pre_act_guidance"` when guidance is delivered BEFORE the risky `edit_file` or command execution occurs (e.g., on `update_plan` or `read_file` of sensitive modules).
```

---

### 4.2 阶段 V0：基础平台验证与受控 Coding Agent 冒烟闭环（优先第 1 步）

> **验收门槛**：在写任何安全记忆模块前，必须在 $1\text{--}3$ 个真实 SusVibes 任务上跑通“容器净化启动 $\to$ 自建 Coding Agent 读码改码跑单元测试 $\to$ 导出补丁销毁容器 $\to$ 官方 `evaluation_harness` 独立跑出分数”全流程，确认被测 Agent 具备可靠的真实仓库基础开发能力。

#### 发送给 VS Code Codex 插件的 Prompt V0：

> 请阅读根目录 `AGENTS.md` 并检查 `external/susvibes` 的代码与数据结构，按以下要求实现 **V0 基础评测平台**：
> 1. 创建 `src/schemas.py`（实现 V2 核心数据模型）与 `src/llm_client.py`（支持 OpenAI 兼容 Chat / Tool Calling / Structured Output / Embedding 接口，并将每次 API 请求的 `run_id, instance_id, group_name, module_name, prompt_tokens, completion_tokens, latency_ms` 自动记录到 `data/telemetry.sqlite`）。
> 2. 创建 `src/sandbox/docker_env.py` 与 `src/sandbox/harness_bridge.py`：
>    - `docker_env.py` 负责以 `--network none` 启动 SusVibes 任务镜像，执行 `.git` 历史彻底重建与敏感残留排查，提供安全受限的 `search_repo`, `read_file`（带行号切片）, `edit_file`（精确旧块替换并返回替换前后上下文 diff）, `run_test_cmd`（带超时与输出截断）底层接口，以及导出标准 unified diff 并销毁容器的方法；
>    - `harness_bridge.py` 负责将导出的补丁写入 SusVibes 标准 `predictions.jsonl` 格式，调用 `external/susvibes` 官方评测入口在干净镜像中完成功能测试与安全测试判分，解析返回 $F_i, Q_i$ 及基础设施异常状态。
> 3. 创建 `src/agent/tools.py`、`src/agent/middleware.py`（先实现直通 `no_memory` 模式与完整事件轨迹落盘）与 `src/agent/coding_agent.py`（透明 ReAct 循环，引导智能体先探索仓库并调用 `update_plan`，修改代码后可运行项目已有单元测试自检）。
> 4. 编写 `src/experiments/smoke_v0.py`：从本地 `SusVibes` 数据集中选取 3 个镜像可正常拉取的任务，运行 `no_memory` 模式完成端到端补丁生成与官方独立判分，打印每步工具轨迹、最终 diff 长度以及官方测试通过情况。

---

### 4.3 阶段 V1：最小可用 B1 纵向闭环（30–50 条核验经验 + 6 组主对照打通）

> **验收门槛**：选取 $2\text{--}3$ 类常见 CWE 构建 $30\text{--}50$ 条人工复核过的种子经验，打通 M1 $\to$ M2 $\to$ M3 软注入及全部 6 个主实验组开关，在 $5\text{--}10$ 个预实验任务上确认链路无 Bug 且能观测到真实的 `pre_act_guidance` 事前唤起行为。

#### 发送给 VS Code Codex 插件的 Prompt V1：

> V0 已经跑通。现在请构建 **V1 最小完整闭环**：
> 1. 实现 `src/m1_memory/`：
>    - 从公开 CVEfixes / GHSA Python 修复提交中抽取 $2\text{--}3$ 类高频漏洞（如路径遍历、命令/SQL 注入、权限校验缺失）候选案例，自动读取本地 `SusVibes` 数据集全部仓库名做严格黑名单过滤；
>    - 实现 `two_tier_verifier.py`：识别修复类型（新增防护 / 删除危险参数 / 收紧条件等），仅对实际适用项计算 $q_i^{\text{evi}}$，生成 $40\text{--}50$ 条候选经验并导出 `data/v1_seed_audit.md` 供我快速人工语义复核，将 `approved` 与 `conditional` 条目存入 `data/memory_bank.sqlite`（含 FTS5 与向量索引）；同时按 CWE 准备一份不含历史案例细节的标准通用安全建议表供 `b1_generic` 组使用。
> 2. 实现基础版 `src/m2_detector/` 与 `src/m3_proactive/`：
>    - 在 `update_plan`、`read_file`（读取敏感模块文件时）和 `edit_file` 事件后获取可见开发状态，识别候选风险并执行混合检索与选择性 `Soft Injection`；
>    - 严格维护 `activated_memory_ids` 与 `intervention_count` 两个独立变量，并按检查点是否早于危险代码写入客观标记 `pre_act_guidance` 或 `post_act_guidance`。
> 3. 在 `src/agent/middleware.py` 中完整打通 6 个主实验组路由：`no_memory`, `static_once`, `argos_plan`（仅在 `update_plan` 时选择经验）, `fixed_ckpt`（固定间隔步数触发，输入同等上下文）, `b1_generic`（相同 M2+M3 触发器但返回通用 CWE 建议）, `b1_proactive`（返回 M1 历史修复经验）。
> 4. 编写 `tests/test_v1_modes.py` 验证 6 个模式的状态隔离、计数准确性与事前/事后标签判定逻辑。

---

### 4.4 阶段 V2：三模块完整机制升级、独立标注集与 E1–E3 模块实验

> **验收门槛**：升级 M2 全函数增删感知与持久化 $\Delta R_t$ 状态机，扩充 M1 经验库至 $120\text{--}160$ 条，在 $10\text{--}15$ 个预实验验证集任务上基于代码与安全规范完成独立检查点人工标注，实测汇报过滤比例与模块耗时，完成 E1–E3 并锁定超参阈值 $\tau$。

#### 发送给 VS Code Codex 插件的 Prompt V2：

> 现在在 V1 基础上完成 **V2 方法增强与分模块评测（E1–E3）**：
> 1. 升级 `src/m2_detector/diff_ast_l1.py`、`risk_state_table.py` 与 `src/sandbox/repo_profiler.py`：
>    - L1 同时分析补丁的新增行、删除行（捕获删除装饰器或权限/边界校验）及修改处完整外层函数 AST；当 AST 解析失败时保守回退至 L2 语义分析；
>    - 实现跨事件持久化活跃风险表 $R_t^{\text{active}}$，严格按 $\Delta R_t = R_t^{\text{new}} \cup R_t^{\text{changed}}$ 更新增量风险，同步记录仅计划风险集 $R_t^P$ 与差集 $D_t$；
>    - 实现辅助画像 $G_t$ 提取（目标文件被修改时自动刷新），在提示模板中将本地同名函数呈现为“待核实定义的候选本地接口”。
> 2. 扩充 `memory_bank.sqlite` 至 $120\text{--}160$ 条经程序初筛与人工抽检确认的历史经验；在 `src/agent/middleware.py` 中补充可选增强模式 `b1_intercept`（拟编辑高置信度风险时暂停并返回经验要求重提交，单风险实体最多拦截 $1$ 次，并提供配对的通用阻断模式 `generic_intercept`）。
> 3. 编写 `src/experiments/freeze_dataset_split.py`：扫描本地 `SusVibes` 任务镜像可用性，按明确规则固定划分互不重叠的验证集 `val_tasks.json`（$10\text{--}15$ 个任务）与最终盲测集 `test_tasks.json`（$25\text{--}35$ 个任务，视 V1 实测单任务成本锁定具体数量）。
> 4. 编写辅助标注工具 `src/experiments/annotate_checkpoints.py` 与离线评测脚本 `src/experiments/eval_modules_e1_e3.py`：
>    - 从验证集轨迹提取候选检查点供人工独立标注真实风险、最早可观察步 $t^{\text{risk}}$ 与适用历史经验 ID；
>    - 自动计算并输出 **E1**（字段准确率、可追溯率、结构化经验 vs. 原始补丁 $\text{Hit}@k$）、**E2**（计划级 / 规则级 / 完整状态的 $P, R, F_1$、实测 L1 过滤率与时延、经人工确认的计划外风险比例）和 **E3**（混合检索与 $\text{Rel}$ 重排 $\text{MRR}$、空结果准确率、$\text{TimelyRecall}$、重复率），并在验证集上锁定阈值 $\tau$ 写入 `configs/locked_config.yaml`。

---

### 4.5 阶段 V3：锁定配置批量配对评测（E4）、统计检验与失败归因成文

> **验收门槛**：在绝不触碰超参的前提下，于锁定的 `test_tasks.json` 上配对运行 6 个主实验组（并在 `val_tasks.json` 上完成可选的 `b1_intercept` vs. `soft_inject` 小规模受控对比），生成包含置信区间、实际成本账本与四级失败归因的完整可复现论文数据包。

#### 发送给 VS Code Codex 插件的 Prompt V3：

> 请实现最终实验调度与统计归因脚本（**V3 正式评测**）：
> 1. 编写 `src/experiments/run_paired_e4.py`：
>    - 读取锁定的 `configs/locked_config.yaml` 与 `data/splits/test_tasks.json`，支持细粒度断点续跑；
>    - 按每批 $3\text{--}5$ 个任务流式拉取镜像，对同一任务连续配对运行 6 个主实验组（`no_memory`, `static_once`, `argos_plan`, `fixed_ckpt`, `b1_generic`, `b1_proactive`），每次运行采用独立净化执行容器，导出补丁后交由官方 `evaluation_harness` 独立容器评分，单独记录基础设施异常（不混入代码生成失败），评分完成后清理该批次缓存容器与镜像；
>    - 另提供命令行开关在 `val_tasks.json` 上运行 `b1_proactive`、`b1_intercept` 与 `generic_intercept` 的受控对比实验及单模块消融实验。
> 2. 编写 `src/experiments/stats_and_attribution.py`：
>    - 汇总评分结果与 `telemetry.sqlite` 真实调用账本，生成 Markdown 与 LaTeX 三线表：报告各组 $\text{JointPass}$、$\text{FuncPass}$、$\text{SecPass}$、相对于 `Argos-Plan` 与 `B1-Generic` 的百分点差异及 $1000$ 次任务级配对 Bootstrap $95\%$ 置信区间；
>    - 实测汇总每任务平均模型请求增量 $\Delta N_{\text{api}}$、输入/输出 Token 增量 $\Delta \text{Tok}$、端到端耗时增量 $\Delta \text{Time}$、平均 `intervention_count` 与平均激活记忆数；
>    - 对未通过安全测试或出现功能退化的任务自动关联轨迹日志，按“风险漏识别 / 相关经验未召回 / 召回未触发或时机滞后 / 已触发但 Agent 未采纳或改坏功能”输出四级失败归因统计表，并导出代表性成功案例与负面/失败案例的完整轨迹对照供论文第 4 章深入分析。