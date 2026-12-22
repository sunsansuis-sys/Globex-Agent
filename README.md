# Globex Agent · 跨境电商智能导购

**用自然语言找商品，修改预算后自动重新核价。**

Globex 把多轮选购、规格核对、组合预算和交易确认放在同一个会话里。买家可以随时改预算、换配送地、排除不喜欢的商品。主 Agent 负责理解需求和调度工具，后端负责核对价格、库存与购买条件。

[选购示例](#选购示例) · [系统架构](#系统架构) · [快速启动](#快速启动) · [测试与排错](#测试与排错) · [源码导航](#源码导航)

> 本项目使用合成商品目录和本地订单账本，适合开发、演示和工程验证。未接入真实商家库存、支付与物流。模型及向量服务可能产生费用。

## 选购示例

假设你准备出行，想从三款商品中选一种，每款按买两件计算。可以先发送这句话：

> 比较 P1002-S1、P1033-S1 和 P1001-S2，各买两件，送到中国。每款商品小计不超过 2000 元，按人民币报价。

启用下方的条件编辑功能后，把预算口径选为 **商品小计**，依次调整上限。使用仓库生成的样例目录，可按下表核对结果。

| 每款两件的上限 | 符合条件的规格 | 数量 |
| ---: | --- | ---: |
| ¥2,000 | 登机箱 ¥1,798、竹制餐具 ¥138、旅行三件套 ¥398 | 3 |
| ¥398 | 竹制餐具 ¥138、旅行三件套 ¥398 | 2 |
| ¥0 | 无符合条件的规格 | 0 |
| ¥2,000 | 三款重新入选 | 3 |

这里的金额不含运费和税费。改成 **到手价** 时，需要提供配送地区。费用未核实时，页面会区分估算值和已确认金额。

这个例子也展示了预算更新的处理方式。服务端先验证任务版本，再按原来的商品编号和规格重新查询目录。放宽预算时，之前被过滤掉的商品也能重新入选。**检索目标明确时，预算重查无需额外调用对话模型。**

## 系统架构

```mermaid
flowchart TB
    UI["React · TypeScript"] <-->|"AG-UI / SSE"| API["FastAPI 会话接口"]
    API <--> Journal["运行日志与会话快照"]
    API --> Main["AgentScope 主 Agent"]
    Main --> Search["搜索 Agent"]
    Main --> Trade["交易 Agent"]
    Main --> Catalog["商品检索与报价"]
    Search --> Catalog
    API -->|"已知目标的预算编辑"| Catalog
    Catalog --> Index["精确 SKU · BM25 · 向量检索"]
    Catalog --> Rules["库存 · 配送 · 价格约束"]
    Trade --> Confirm["买家确认与交易校验"]
    Confirm --> Ledger["本地订单账本"]
```

| 工程问题 | 实现方式 |
| --- | --- |
| 多轮对话中条件相互覆盖 | 按购物任务保存数量、地区、规格、币种和预算口径。编辑时校验版本，支持撤销，旧页面不能静默覆盖新条件。 |
| 同一商品不同规格价格不同 | 指定 SKU 时按编号核验。普通需求可组合关键词与向量召回，再检查库存、配送范围和价格。 |
| 多件商品如何在预算内取舍 | 每个分项最多 5 个候选，最多 5 个分项。组合求解时累计同一 SKU 的库存需求，并区分必需、可选和已拥有的分项。 |
| 用户如何表达喜好 | **优先考虑**影响排序，**必须保留**固定规格，**不再考虑**排除候选。结合收藏、用途和商品相似度给出理由，点击已选操作可以撤销。 |
| 流式回答中途断开 | 保存运行事件和会话快照。客户端可按事件游标恢复进度，避免重新提交整轮选购请求。 |
| 如何控制交易风险 | 将检索、报价、确认与交易执行分开。保存清单不会下单或预留库存，交易操作仍需核验当前条件与确认状态。 |

## 快速启动

推荐使用 Python 3.11、[uv](https://docs.astral.sh/uv/)、Node.js 22 和 npm。项目支持 Python 3.11–3.13。以下命令从仓库根目录执行。

### 1. 获取代码并安装依赖

```bash
git clone https://github.com/sunsansuis-sys/Globex-Agent.git
cd Globex-Agent
uv sync --frozen
npm --prefix frontend ci
```

### 2. 生成样例商品目录

仓库不包含预生成的数据文件。首次运行时按顺序执行两条命令，第二步会读取第一步的输出。

```bash
uv run python -X utf8 -m scripts.generate_catalog_fixture
uv run python -X utf8 -m scripts.generate_catalog_multilingual
```

完成后，`data/catalog-v3.jsonl` 包含 **3,700 款合成商品、7,105 个 SKU**。仅运行目录生成和下方的后端定向测试，无需配置真实模型密钥。

### 3. 配置模型

在仓库根目录新建 `.env`。如果文件已存在，请编辑现有配置。下面以项目内置的兼容网关配置为例，按账号实际可用的模型填写。

```dotenv
LLM_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
LLM_API_KEY=替换为自己的密钥
LLM_MODEL=qwen3-max
EMBEDDING_MODEL=text-embedding-v4
NO_PROXY=127.0.0.1,localhost,::1
```

对话模型需要支持工具调用和流式输出。向量服务默认复用对话网关。使用独立服务时，另设 `EMBEDDING_BASE_URL`、`EMBEDDING_API_KEY` 和对应的 `EMBEDDING_MODEL`。首次建立商品向量索引可能需要一些时间。

**不要提交密钥。** 默认 `demo` 身份模式仅用于本地开发。以下命令把服务绑定到本机回环地址，不要直接将演示服务暴露到公网。

### 4. 开启选购功能

要体验上面的预算编辑、推荐理由、比较与组合清单，将以下配置追加到 `.env`，然后重启后端。

```dotenv
GLOBEX_REQUIREMENT_EDITOR=1
GLOBEX_RECOMMENDATION_EVIDENCE=1
GLOBEX_COMPARISON_DECISION=1
GLOBEX_BUNDLE_PLANNER=1
GLOBEX_SUPPLY_READ_MODE=simulation
GLOBEX_REVIEW_RISK=1
```

供给核验和评价风险使用模拟数据。评价功能依赖额外的演示商品，仓库未附带这份扩展目录，仅开启开关时可能看不到评价摘要。

### 5. 分别启动后端和前端

**终端一 · FastAPI**

```bash
uv run python -m uvicorn app.presentation.server:app --host 127.0.0.1 --port 8000 --workers 1
```

**终端二 · React**

```bash
npm --prefix frontend run dev -- --host 127.0.0.1 --port 5173 --strictPort
```

打开 [选购页面](http://127.0.0.1:5173)。Vite 默认将 `/commerce` 请求代理到后端的 8000 端口。本地 Qdrant 会锁定数据目录，开发时保持一个后端进程。

## 测试与排错

生成样例目录后，执行以下命令验证选购条件、预算重查、组合求解、推荐理由和清单持久化。

```bash
uv run python -m pytest -q tests/test_bundle.py tests/test_bundle_preferences.py tests/test_bundle_routes.py tests/test_requirement_edit.py tests/test_budget_refresh.py tests/test_shopping_task.py
npm --prefix frontend test
npm --prefix frontend run build
```

| 现象 | 检查方法 |
| --- | --- |
| 商品目录不存在 | 确认两条生成命令都已完成，并检查 `data/catalog-v3.jsonl`。 |
| 页面打开但无法对话 | 先访问 [存活检查](http://127.0.0.1:8000/livez) 和 [就绪检查](http://127.0.0.1:8000/readyz)。即使返回 200，`model_check: unknown` 仍表示模型连接未验证。发送一次选购请求，检查网关地址、模型权限及后端日志。 |
| 向量同步失败 | 核对向量模型和服务地址。修复后停止占用本地索引的后端，再运行 `uv run python -m scripts.sync_product_vectors --report data/vector-sync-01.json`。每次使用新的报告文件名。 |
| 没有品类知识或完整评测集 | 本仓库未随附 `knowledge/` 和 `eval/` 数据。品类知识问答、完整评测与依赖这些文件的测试需另行准备数据。 |

## 源码导航

| 入口 | 关注点 |
| --- | --- |
| [服务组装](app/composition.py) · [HTTP 接口](app/presentation/server.py) | 服务依赖、启动流程和路由注册 |
| [Agent 编排](app/application/agents/orchestrator.py) · [AG-UI 适配](app/application/agents/ag_ui_adapter.py) | 工具调度、事件投影与回答收口 |
| [商品检索](app/application/usecases/catalog_search.py) · [预算重查](app/application/budget_refresh.py) | 召回、约束核验与检索目标恢复 |
| [组合求解](app/application/usecases/bundle.py) · [偏好计算](app/application/usecases/bundle_preferences.py) | 组合选择、库存约束和推荐理由 |
| [会话日志](app/infrastructure/ag_ui_journal.py) · [前端客户端](frontend/src/lib/commerceClient.ts) | 事件持久化与断线恢复 |
| [前端组件](frontend/src/components) · [测试](tests) | 商品卡、条件编辑、组合清单和业务回归 |
