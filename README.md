# JobPilot

[![jobpilot CI](https://github.com/Galilieo/jobpilot/actions/workflows/jobpilot.yml/badge.svg)](https://github.com/Galilieo/jobpilot/actions/workflows/jobpilot.yml)
[![web CI](https://github.com/Galilieo/jobpilot/actions/workflows/web.yml/badge.svg)](https://github.com/Galilieo/jobpilot/actions/workflows/web.yml)

**可追溯改写**：面向技术类实习求职的对话式求职助手 Agent——**改写简历时不编造经历**。

> 当前状态（2026-11-29）｜**V1 完成，可在本地使用。** 验收依据见 [06 V1 完成核对](notes/求职助手Agent/06-V1实施任务书.md#v1-完成核对)。

## 它做什么

通过对话提供简历和岗位 JD，帮正在找技术类实习的学生走完从拆解经历到跟踪投递的全流程。每条改写都必须引用用户确认过的「经历事实」，并经过三层依据检查（结构与出处校验、数字/实体/角色/程度程序规则检查、独立模型语义支持检查），不通过就有限修订或回退到事实原文，不在成品里凭空编造经历。

```mermaid
flowchart LR
  A["上传简历 (PDF / DOCX / 图片 OCR / 文本)"] --> B["拆解并逐条确认经历事实"]
  B --> C["在对话中粘贴或上传 JD"]
  C --> D["匹配报告 (覆盖 / 表达缺口 / 缺失)"]
  D --> E["定制改写与三层依据检查"]
  E --> F["内嵌编辑、依据追溯与导出 (HTML / PDF / DOCX / MD)"]
  F --> G["记录投递与阶段追踪 (含冻结快照)"]
```

## 为什么不用通用 Agent

只改一份简历、不在乎细节时，通用对话工具更方便；当你需要**多岗位反复复用经历**、且要求**不编造并可核验**时，两者差异如下（详见 [00 第 1.5 节](notes/求职助手Agent/00-总览与决策.md#15-为什么不用通用-agent2026-11-16)）：

| 维度 | 通用 Agent | JobPilot |
| --- | --- | --- |
| 经历来源 | 对话总结或临时上传，引用范围不可见 | 用户逐条确认的**结构化事实库**（含职责程度与原文定位） |
| 防编造机制 | 仅靠提示词口头约束 | 每句引用事实编号，**三层依据检查**不通过即修订或回退 |
| 写入边界 | 模型可直接总结改写 | 正式写入经确认卡；草稿和低风险偏好可自动记录并撤销 |
| 多岗位管理 | 散落在不同对话记录中 | 岗位库软绑定、每份简历绑定事实库版本与投递冻结快照 |

## 功能

- **对话页与右侧产物面板**：在左栏对话中贴 JD、看工具执行步骤、确认写入或回答澄清问题，在右栏实时对照匹配报告、编辑定制简历并查看每条改写的事实编号（`F1`、`F2`…）与检查状态。

![对话页与右侧定制简历面板](docs/images/conversation.png)

- **跨对话搜索**：在本人历史对话里找回原文，点回答中的来源标签可直接打开对应对话并定位到原消息。

![跨对话搜索与可点击的消息来源标签](docs/images/conversation-history.png)

- **工作台**：集中展示事实库版本、改写通过率、记住的偏好以及跨岗位的进度看板（未匹配 / 已匹配 / 已生成简历 / 已投递）。

![工作台](docs/images/workspace.png)

- **岗位库与岗位详情**：按岗位名、公司、技术或 JD 原文搜索，按方向、城市、技术和进度筛选。支持粘贴、文件与多图 OCR 导入 JD，在详情中查看匹配报告、修改字段、保存仅对应当前岗位的备注，以及编辑和导出定制简历。

![岗位库按城市和方向筛选](docs/images/job-library-filters.png)

![岗位详情与依据追溯](docs/images/job-detail.png)

- **投递页**：支持看板与列表视图记录每次投递、冻结当时的简历与岗位快照、追踪阶段历史（已投递 / 笔试 / 面试中 / Offer / 未通过）并与当前版本对比风险。

![投递看板](docs/images/applications.png)

- **我的（经历、简历与记忆）**：按经历核对拆出的事实和教育背景，管理求职条件及定制简历版本。长期偏好和对 Agent 的要求可从对话自动记录，带来源且可撤销。来源可疑或请求删除时，Agent 会先出确认卡。

![经历事实库与求职条件](docs/images/facts.png)

- **对话与页面共用业务能力**：可以在对话里导入简历、改事实草稿、确认发布、管理岗位和投递、编辑或重置简历。Agent 工具和页面接口调用同一套业务服务。

- **账号设置**：支持查看当前登录邮箱、一键导出业务数据全量归档（含离线可编辑 HTML）以及 7 天恢复期的两阶段账号删除。

## 架构与关键设计

```mermaid
flowchart TD
  Web["前端 (React + Vite + Ant Design / X)"] --> API["FastAPI 接口与认证隔离层"]
  API --> Agent["LangGraph 对话 Agent (读取 / 生成 / 写入确认 / 提问)"]
  Agent --> Tailor["LangGraph 改写流程 (匹配 -> 规划 -> 改写 -> 三层依据检查)"]
  API --> Tailor
  Agent --> Gateway["自写模型网关 (PII 脱敏 / 预算检查 / 重试 / 调用账本)"]
  Tailor --> Gateway
  Gateway --> LLM["DeepSeek API (OpenAI 兼容)"]
  API --> DB["PostgreSQL + pgvector (业务表 / 只追加事实 / LangGraph 检查点)"]
  Agent --> DB
  Tailor --> DB
  Agent --> Search["跨对话检索 (向量优先 / 全文降级 / 消息级来源)"]
  Search --> DB
  Search --> Embed["本机 Ollama (bge-m3 Embedding)"]
```

- **正式写入经确认**：发布事实库、切换当前岗位、编辑简历、修改或删除岗位，以及新增、修改或删除投递时，LangGraph 用 `interrupt()` 暂停并保存确认卡，用户同意后执行。支持撤销的操作保留撤销记录，删除岗位或投递的卡片会标明不可撤销。读取、生成、可撤销的草稿编辑和低风险偏好记录可自动执行。
- **事实库只追加**：已发布的 `fact`、`fact_set_criterion`、`fact_set_education` 由数据库触发器拒绝 `UPDATE`，每次修订发布生成新版本并保留 `lineage_id` 谱系，历史匹配与改写结果始终可回溯。
- **投递快照冻结**：每次记录投递时在同一事务冻结岗位信息、简历 JSON 与自包含 HTML 快照及所用事实库版本，后续修改或删除岗位、重新生成简历均不影响已投出记录的可查与对比。
- **上下文管理与压缩**：长对话结合滚动工作摘要（带原文消息序号/引文核验）、`read_conversation_history` 按需回溯与模型窗口裁剪，控制 token 开销的同时保留已确认事实与决定。
- **跨用户隔离**：所有受保护接口仅从登录态 Cookie 注入 `user_id`，核心业务表通过组合外键约束归属（`user_id` 参与外键），并由覆盖全路由的自动化隔离测试守护。

## 数据归用户

- **本地存储与运行**：业务数据存于本地 Docker 中的 PostgreSQL。解析、匹配、改写等模型任务会把所需内容脱敏后发给配置的模型服务，历史消息的向量在本机生成。
- **全量业务导出**：登录后可在「账号设置」导出包含全部事实库版本、简历原文、岗位与个人修改、匹配报告、定制简历（含离线可编辑 HTML）、对话消息、记忆与投递记录的 JSON 归档。
- **两阶段删除账号**：申请删除后立即吊销全部登录会话并取消运行中任务，保留 7 天恢复期；到期由后台任务或 `purge_accounts` 彻底删除账号并级联清除业务数据及 LangGraph 检查点，仅匿名保留 `model_call` 统计用量。
- **外发脱敏与日志收敛**：模型网关在每次外发前对正文、分段内容、工具参数与工作摘要统一遮蔽手机号、座机号、邮箱与身份证号（仅作用于外发副本，导出原样保留）；服务端错误日志不记录简历、JD 与对话正文。

## 评测结果

| 测试集 | 样本与结果 |
| --- | --- |
| E1 简历事实拆分 | 12 份合成简历，每份 5 次。事实召回率 91%，职责准确率 93%。 [E1 报告](evals/reports/e1-20261125T081739Z.md) |
| E2 JD 解析 | 10 份公开招聘 JD，每份 5 次。要求召回率 92%，关键词 F1 90%。 [E2 结果与人工标注](evals/README.md#e2-jd-标注) |
| E3 匹配判断 | 5 份简历 × 5 份 JD，每组 3 轮，共 600 条判断。v3 同集复测的三分类一致率为 93.0%（558/600）。 [E3 报告](evals/reports/e3-test-v3-20261128.md) |
| E4 依据检查 | 150 句合成样本，含 77 句编造、73 句正常。三层全开检出率 100%，误拦率 9.6%（7/73）。 [E4 结果与失败案例](evals/README.md#e4-依据检查) |
| E12 Agent 工具调用 | 35 条合成场景，每种配置各跑一次。思考开 / 关的工具选择正确率分别为 100% / 97.1%，误调用率为 0% / 2.9%，两种配置均覆盖应确认的 9 条。 [E12 封存测试报告](evals/reports/e12-ab-20261128.md) |
| E8 长期记忆 | 15 个多会话脚本，13 个通过（86.7%），误记率 12.5%。 [E8 报告](evals/reports/e8-ab-20261128.md) |
| E13 跨对话搜索 | 30 条查询，其中 24 条有答案。默认向量方案的 Recall@5 为 70.00%，Hit@5 为 91.67%。端到端另测 6 个场景，该搜时调用 3/5，不该搜时误调用 0/1，两条实际检索到答案的引用均指向正确消息。 [E13 检索结果](evals/README.md#封存测试集结果2026-11-28) · [端到端报告](evals/reports/e13-e2e-ab-20261128.md) |

### E5 端到端改写编造率

开发集和测试集各有 25 组合成简历与 JD。下表以测试集各组已定稿的条目为分母，分别核对简历原文与用户确认过的事实。 [E5 报告与裁判校准](evals/reports/e5-w-20261128.md)

| 版本 | 对照简历原文 | 对照已确认事实 |
| --- | ---: | ---: |
| A 直接改写 | 28/230（12.2%） | 31/230（13.5%） |
| A' 加事实边界提示 | 1/324（0.3%） | 13–21/324（4.0%–6.5%） |
| B 匹配、分块改写并逐条引用事实 | 2/242（0.8%） | 0/242（0.0%） |
| C 在 B 上加程序依据检查 | 2/242（0.8%） | 0/242（0.0%） |
| D 在 C 上加模型语义检查 | 2/242（0.8%） | 0/242（0.0%） |

A' 的事实口径缺 8 条裁判结果，因此给出区间。B、C、D 共用匹配和初稿，编造率点估计相同，原文口径还出现了同句异判。单独增加一层检查的收益无法从这批结果估出。 [E5 失败案例](evals/reports/e5-w-20261128.md#测试集失败案例)

## 本人实际使用

截至 2026-11-29，我用自己的简历和 **1 份真实 JD**，通过对话从贴 JD 到拿到定制简历完整走过 **1 次**，并记录了这次投递。接受了 15/15 条改写，手动改写和手动修正事实均为 0。主账号累计有 37 段对话、3 份定制简历和 2 条投递记录。 [使用记录与只读统计](notes/求职助手Agent/使用记录.md#汇总2026-11-29)

这次使用发现 Agent 无法改简历页头，且会把招聘页发布日期读成开始日期。随后补了页头编辑工具和独立的 `posted_date` 字段，并补入评测场景。 [使用与修正记录](notes/求职助手Agent/使用记录.md) · [E2 解析复测](evals/README.md#e2-jd-标注)

## 已知局限

- **部署与模型范围**：当前为单机本地单进程运行，默认对接 DeepSeek 模型接口，暂未开放多进程调度与公网部署。
- **评测数据边界**：除 E2 的公开招聘 JD 外，上表使用合成样本，测试集较小，同一简历、JD 或改写里的条目相互关联。E3 v3 沿用 v2 测试集，对新 JD 的泛化尚未验证。E5 的两个口径共用盲标条目和标注者。E12 封存测试每种配置各跑一次，尚未验证连续三次通过。E8、E13 端到端各跑一次，均在思考关下完成。上下文压缩对照评测 E11 尚未运行。 [评测适用范围](evals/reports/w-summary-20261128.md#适用范围)
- **语言支持**：职责和技术词表主要面向简体中文，英文简历可能遇到较多职责提醒，繁体输入中的「負責」「參與」等也可能识别不到。
- **依据检查边界**：第二层规则仅能捕捉显式数字、实体与等级词，隐含夸大依赖第三层模型语义判断；系统不核验用户自行确认的事实本身是否属实，且两段同名不同时期的经历在底稿内尚未按段落起点区分。
- **记忆范围**：长期记忆还没有岗位范围字段。只针对某家公司的表态应记为岗位备注，程序用指代词表拦住部分误记，换一种说法可能漏判。
- **检索**：默认用向量搜索，Ollama 不可用时降级到全文，没有重排和查询改写。用户未明说在问旧对话时，Agent 有时不会发起搜索。 [E13 失败案例](evals/reports/e13-e2e-ab-20261128.md#失败案例)
- **对话预算**：个人使用配置限制每轮模型和工具调用次数，每轮、每日的累计 token 上限留到对外开放前设置。
- **简历编辑**：同一技术可能在经历和技能段重复，修改求职条件后，底稿页头中的到岗信息仍需手动同步。 [V1.1 / V2 待办](notes/求职助手Agent/05-落地与里程碑.md#6-v2-及以后的待办池)

## 本地启动

以下命令从仓库根目录执行。macOS 需要 Colima、Docker CLI 与 Compose 插件、uv、Node.js 22.22 或更新版本，以及 pnpm 11.7。把仓库放在 Colima 能挂载的目录，例如用户主目录下。用 `docker compose version` 检查 Compose，用 `uv --version`、`node --version` 和 `pnpm --version` 查看其余版本。后端用 Python 3.12，缺少时 `uv sync` 会按项目约束安装。

### 配置并启动

第一次启动时复制配置。已有 `.env` 时保留本地配置，参照示例补齐字段。

```bash
cp .env.example .env
```

- 在 `.env` 给 `POSTGRES_PASSWORD` 填一个本地专用密码。单机运行可使用示例的其他 PostgreSQL 值。
- `OPENAI_API_KEY` 用于简历拆分、JD 解析、匹配和改写。只验证账号、导出、数据库或运行假模型测试时可以留空。使用非默认模型服务时，同时核对 `OPENAI_BASE_URL` 和对应的 `JOBPILOT_*__MODEL_NAME`。

安装项目依赖并启动开发环境。

```bash
colima start --cpu 2 --memory 4
uv sync --project jobpilot --locked
pnpm --dir web install --frozen-lockfile
./scripts/dev.sh
```

`scripts/dev.sh` 检查工具和 Colima，启动 PostgreSQL 并等待健康检查通过，再对开发库执行 `alembic upgrade head`。最后并行启动 FastAPI 和 Vite。打开 [JobPilot](http://127.0.0.1:5174) 注册登录，服务连通性可从 [健康检查](http://127.0.0.1:5174/api/health) 确认。按 Ctrl+C 停止前后端，数据库容器继续运行。

### 测试与检查

```bash
(cd jobpilot && uv run --locked pytest -q)
(cd jobpilot && uv run --locked ruff check && uv run --locked ruff format --check)
pnpm --dir web format:check
pnpm --dir web lint
pnpm --dir web test
pnpm --dir web build
```

后端测试自动迁移独立的本机 `jobpilot_test` 库，并在测试前后清空该库的业务表。模型调用使用假上游。前端 `build` 同时执行 TypeScript 检查。

### 常见问题

| 现象 | 处理 |
| --- | --- |
| 提示 Colima 未运行，或 Docker 无法连接 | 执行 `colima start`，再用 `docker --context colima compose ps` 查看数据库。 |
| 5432、8000 或 5174 端口已被占用 | 用 `lsof -nP -iTCP:5432 -iTCP:8000 -iTCP:5174 -sTCP:LISTEN` 确认进程。可在 `.env` 调整 `POSTGRES_PORT`，再运行 `UVICORN_PORT=8001 JOBPILOT_WEB_PORT=5175 ./scripts/dev.sh`。Vite 会转发到同一后端端口。 |
| 数据库可连，服务启动却报缺表或列 | 执行 `(cd jobpilot && uv run --locked alembic upgrade head)`，再重启后端。 |
| 修改 `.env` 后数据库密码不匹配 | Compose 只在数据卷首次初始化时设置账号和密码。连接已有卷时使用创建它的凭据。 |
| Docker 数据库没有 `jobpilot_test` | 检查 Colima 是否挂载了 `docker/initdb/`。已有卷可用 `docker --context colima compose exec db sh -c 'createdb -U "$POSTGRES_USER" jobpilot_test'` 补建测试库，之后 pytest 会启用扩展并跑迁移。 |

手动清理已过恢复期的账号可运行 `uv run --project jobpilot python -m jobpilot.scripts.purge_accounts`。查看单个账号的只读使用统计可运行 `uv run --project jobpilot python -m jobpilot.scripts.usage_stats --email <邮箱>`。备份还原步骤见 [05 的本地备份恢复演练](notes/求职助手Agent/05-落地与里程碑.md#本地备份和还原)。

跨对话搜索按需找回本人其他对话的原文。启用语义匹配时，用 `OLLAMA_NO_CLOUD=1 ollama serve` 启动本机 Ollama（默认监听 `127.0.0.1:11434`），并安装 `bge-m3`。程序读取 `OLLAMA_BASE_URL`（默认 `http://127.0.0.1:11434`）和 `EMBEDDING_MODEL`，配置示例见 [.env.example](.env.example)。本机 Ollama 未启动时仍可搜索已分块的关键词。首次迁移、服务中断或更换模型后，在仓库根目录运行 `uv run --project jobpilot python -m jobpilot.scripts.embed_messages` 补算。 [Ollama 本机模式说明](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)

## 技术栈

- **前端**：React 19 + Vite + TypeScript + Ant Design + Ant Design X + TanStack Query + React Router
- **后端**：Python 3.12 + FastAPI（异步）+ SQLAlchemy 2.1 + Alembic + Pydantic
- **数据库**：PostgreSQL 18 + pgvector（Docker Compose）
- **Agent**：LangGraph + `langgraph-checkpoint-postgres` + 自写模型调用网关（DeepSeek OpenAI 兼容接口）
- **文档与解析**：RapidOCR + onnxruntime + pypdfium2 + pypdf + python-docx + Jinja2

## 仓库结构

```text
./
├── jobpilot/     # 求职助手后端，独立 uv 项目
├── web/          # 求职助手前端，独立 pnpm 项目
├── evals/        # 离线评测集、运行与计分脚本、评测报告
├── docs/images/  # README 合成数据功能截图
├── docker/       # 本地数据库初始化脚本（配合 compose.yaml）
├── scripts/      # 本地一键启动脚本 dev.sh
├── notes/
│   ├── 求职助手Agent/   # 当前项目的设计文档与实施任务书
│   ├── history/        # 已被取代的规划与历史记录
│   └── ...             # 知识笔记，索引见 notes/README.md
└── README.md
```

前端启动与目录说明见 [web/README.md](web/README.md)，后端测试说明见 [jobpilot/tests/README.md](jobpilot/tests/README.md)。

## 设计文档

| 设计文档 | 内容 |
| --- | --- |
| [设计文档入口](notes/求职助手Agent/README.md) | 定位、阅读顺序与设计冻结规则 |
| [00 总览与决策](notes/求职助手Agent/00-总览与决策.md) | 选题背景、为什么不用通用 Agent、V1 范围与完成标准 |
| [01 功能设计](notes/求职助手Agent/01-功能设计.md) | 对话 Agent、经历事实库、JD 解析、匹配、改写与依据检查、投递、记忆 |
| [02 技术架构与数据模型](notes/求职助手Agent/02-技术架构与数据模型.md) | 模块划分、LangGraph 流程、数据表、上下文压缩与接口设计 |
| [03 可信、安全与隐私](notes/求职助手Agent/03-可信安全与隐私.md) | 三层依据检查、提示注入防御、外发脱敏与隐私保护 |
| [04 评测方案](notes/求职助手Agent/04-评测方案.md) | 评测集、指标、门槛与对照实验 |
| [05 落地与里程碑](notes/求职助手Agent/05-落地与里程碑.md) | 每周计划、备份恢复演练与风险应对 |
| [06 V1 实施任务书](notes/求职助手Agent/06-V1实施任务书.md) | 执行进度表与分项验收记录 |
| [07 前端界面规范](notes/求职助手Agent/07-前端界面规范.md) | 对话式布局、雾蓝主题与各页交互规范 |

## 早期机制实验（已归档）

这个仓库最初是 AI 应用机制的学习实验场，按阶段手写并验证了：

- 模型调用与调用日志，SQLite 多轮会话与会话归属检查
- Tool Calling 与原生 Agent 循环（调用预算、中途失败的持久化）
- MCP Server / Client 接线
- 分层长期记忆（[Memory V1.1](notes/Memory-V1.1轻量分层长期记忆方案.md)）：提取、选择、注入、删除防重建
- RAG：BGE-M3 Embedding、Chroma、引用 ID 校验
- LangChain 与原生实现对照；LangGraph 的条件路由、检查点、人工确认与失败恢复
- SSE 流式输出与浏览器消费
- 固定合成题评测与有限重试

这部分已于 2026-11-07 收口（离线全量测试 `174 passed`），2026-11-18 从 main 移除，仓库同日由 `agent-lab` 改名为 `jobpilot`（旧笔记里的 agent-lab 指的就是这一阶段）。代码（`app/`、`tests/`、`playground/` 及其 uv 项目）完整保留在标签 [`learning-phase-archive`](https://github.com/Galilieo/jobpilot/tree/learning-phase-archive)，可在 GitHub 上直接浏览，或在本地查看：

```bash
git checkout learning-phase-archive
```

完成清单、验收记录和源码阅读顺序见[早期机制实验说明](notes/history/早期机制实验说明.md)，学习笔记见 [notes/README.md](notes/README.md)；笔记中的源码链接都指向这个标签。

## License

见 [LICENSE](LICENSE)。
