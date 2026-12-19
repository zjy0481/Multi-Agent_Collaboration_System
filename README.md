# 多智能体协作平台

## 项目简介

在本机工作台向一个由模型驱动的团队布置任务。成员可以协商分工、向用户提问、在各自的 Docker 工作区执行任务，并提交带版本的交付物。用户通过网页查看对话、回复问题和下载有权读取的成果。Python 后端默认调用 HKGAI 课程模型，也可切换到 DeepSeek 官方 API 或 OpenCode Go。SQLite 保存团队、会话和任务状态。

## 环境配置

以下命令在 Windows PowerShell 的仓库根目录执行。准备 Python 3.13、运行 Linux 容器的 Docker Desktop，以及所选 LLM 供应商的 API Key（默认是课程发放的 HKGAI Key）。首次安装或需要配置可选的联网搜索时，参见[本地环境配置指南](docs/environment-setup.md)。

```powershell
if (-not (Test-Path -LiteralPath '.venv/Scripts/python.exe')) {
    python -m venv .venv
}
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
docker build -t collaboration-sandbox:local -f docker/Dockerfile docker
if (-not (Test-Path -LiteralPath '.env')) {
    Copy-Item -LiteralPath '.env.example' -Destination '.env'
}
```

默认使用 HKGAI，在项目根目录的 `.env` 中填好 `COURSE_API_KEY` 即可。模板已配置课程端点和模型 ID。把 API Key 保留在本机。

### 切换 LLM 供应商

如根目录没有 `llm.toml`，运行 `Copy-Item llm.example.toml llm.toml`。修改 `llm.toml` 第一行的 `provider`，在现有 `.env` 中新增或填写对应的 Key，再重启服务。不要覆盖已有的 `.env`。`llm.toml` 和 `.env` 都不会提交到 Git。

| `provider` | `.env` 中的 Key | 模型 |
| --- | --- | --- |
| `hkgai`（默认） | `COURSE_API_KEY` | 保留 `.env` 中的 `COURSE_API_BASE_URL` 和 `COURSE_API_MODEL` |
| `deepseek` | `DEEPSEEK_API_KEY` | 默认 `deepseek-flash`，可修改 `[deepseek].model` |
| `opencode` | `OPENCODE_API_KEY` | 默认 OpenCode Go 的 `deepseek-v4.1-flash`，可修改 `[opencode].model` |

- OpenCode 使用 [Go 订阅的 Console API](https://opencode.ai/docs/console/go/)，不调用 OpenCode CLI。请使用 Go 工作区的 Key，以及支持 Chat Completions 和工具调用的模型；默认 DeepSeek 模型可能需要管理员在 Console 隐私设置中允许 `Global` 区域。
- 在 DeepSeek 官方 API 和 OpenCode Go 的 DeepSeek 模型上，正式规划、实现、测试、审核和故障重排都用 `max`。短协调关闭思考，普通聊天沿用相应模型的默认配置。切换到其他模型前请确认它支持相关参数。运行记录区分 `course`、`deepseek` 和 `opencode`。`COLLABORATION_MODEL_MODE=course` 是兼容旧配置的联网模式，会读取 `llm.toml`，设为 `mock` 则始终离线。缺少所选 Key 时启动报错，不会换用其他供应商。
- 切换后，新供应商可能收到既有会话历史。建议先结束进行中的回合；若不希望转发旧会话，可用新的 `COLLABORATION_STATE_DIR` 启动。课程 HKGAI 专项测试仍需选择 `hkgai`。

### 设置自动检查点

OpenCode Go 的 `deepseek-v4.1-flash` 默认以流式响应执行正式工作。首个有效输出和相邻有效输出之间分别最多等待 180 秒。只要持续输出，单次工作决策默认可以超过 240 秒。已设置的目标截止时间及显式模型决策上限仍会生效。工作台显示当前阶段、上次输出时间和最近已核实的进展。配置和故障判读见[等待和预算](docs/harness.md#等待和预算)。

模型根据路由估算上下文容量。大批量编写文件时会保留最近的完整调用，必要时用检查点中的回执继续。默认 DeepSeek Flash 配置无需修改。自定义窗口和故障处理见[模型上下文和压缩](docs/harness.md#模型上下文和压缩)。

在 `llm.toml` 中设置 `[runtime]` 下的正整数 `max_steps`，重启单进程服务后生效。正式工作默认每 20 步保存检查点并让出执行名额。任务仍可执行时，调度器从原处继续，不要求提供新证据。成员结束回合但尚未交付时，系统会自动提醒，必要时交给 Lead 协调。等待答复、授权或上游成果期间不重复催跑。可选的模型决策次数、累计用时或 token 额度用尽后，工作台会请你决定是否继续。详见[任务恢复与验收指南](docs/harness.md)。

```toml
[runtime]
max_steps = 20
```

## 启动

```powershell
.\.venv\Scripts\python.exe -m uvicorn collaboration_runtime.api:app --host 127.0.0.1 --port 8000 --workers 1
```

保持该终端运行。首次启动会在状态目录创建 `operator-token`，用于网页登录和本机管理 API。默认状态目录为 `.tmp/runtime`。如果启动时设置了 `COLLABORATION_STATE_DIR`，请从所选目录读取令牌。

需要通过工作台发布 GitHub 任务分支时，在启动终端用 `COLLABORATION_GITHUB_TARGET` 配置目标仓库，再用同一个命令启动。Agent 自动使用任务分支，每次推送由用户在工作台批准。 [配置与审批说明](docs/environment-setup.md#github-推送)

## 使用教程

### 1. 在网页建队

打开[本机工作台](http://127.0.0.1:8000/)，输入 `operator-token` 文件中的令牌。点击「新建团队」或团队选择框旁的「＋」。

- **手动建队**　填写团队名称、角色名称和角色提示词。角色 ID 自动生成，可以修改。用「添加角色」继续配置，提交前可以删除或重写角色。
- **导入清单**　选择「导入角色文件」，或把 UTF-8 编码的 `01_role_initialization.md` 拖入新建团队窗口。先预览和修改，再点击「创建团队」。预览不调用模型，也不会创建工作区。
- **确认成员**　系统自动选择或补充 Lead，初始化独立工作区后进入群聊。点击「成员管理」可查看 Lead 选择依据，展开成员查看原始提示词。点击「添加 Agent」可在运行中增员。已有角色的提示词只读。

网页新建团队时默认勾选允许本机操作者旁观，创建前可以取消。建队失败时检查本机 Docker、沙箱镜像和模型配置，在同一表单内直接重试可以复用请求 ID。

<details>
<summary>可选的 PowerShell 导入方式</summary>

保留原有本机 API。服务启动后可在仓库根目录执行以下命令，将 `$rosterPath` 改为其他样例路径即可导入不同团队。

```powershell
$operatorToken = (Get-Content -LiteralPath '.tmp/runtime/operator-token' -Raw).Trim()
$headers = @{ Authorization = "Bearer $operatorToken" }
$rosterPath = 'test samples/scenario_1_software_engineering 2/01_role_initialization.md'
$roster = Get-Content -LiteralPath $rosterPath -Raw -Encoding UTF8
$body = @{
    request_id = [guid]::NewGuid().ToString('N')
    roster = $roster
} | ConvertTo-Json
$team = Invoke-RestMethod 'http://127.0.0.1:8000/v1/teams' -Method Post `
    -Headers $headers -ContentType 'application/json' -Body ([Text.Encoding]::UTF8.GetBytes($body))
$team.members | Select-Object role_id, name
```

返回成员列表后即可在网页选中团队。若建组失败，先排查错误，再在同一终端用已有的 `$body` 重跑 `Invoke-RestMethod` 请求，保留原请求 ID。

</details>

### 2. 布置任务与私聊

1. 在「团队群聊」点击「下达任务」，输入要求，或点击回形针导入 `.md` 或 `.txt` 任务正文。核对后点击「下达任务」。文件仅填入编辑框，每条消息最多 12000 字。按 Enter 发送，Shift + Enter 换行。
2. 正式任务会交给 Lead 登记。输入 `@` 选择成员可让他们同步接收。聊天中提出的需求可以在原群聊消息上点「转为任务」，已回答的问题会随原消息保留。未答问题需要先答复，私聊内容不会因此发到群里。要更改已下达的要求，在原任务卡片选择「补充要求」，可勾选在当前工具操作结束后立即应用。
3. 点击左侧成员打开一对一会话。「进展」默认只记录消息，需要对方处理时用 `@` 点名。私聊只能点名当前对方。已开始的任务可从原卡片点「询问进度」，检查写入 Lead 私聊的草稿后自行发送。已有草稿会保留。遇到提问，点击消息中的「答复」，或从「任务与成果」中的「待答问题」返回对应会话。另发普通消息无法解除该问题的阻塞。
4. 同一团队内切换会话会保留当前页面的未发草稿。切换团队、重新加载网页或退出登录会清空草稿。第一题结束后可继续布置第二题，沿用既有协作记录。三组角色及题目见[官方样例](<test samples/README.md>)。

### 3. 观察 Agent 协作

点击「Agent 协作」查看正式成员之间实际发送的对话和委托、派工、送审、退回等事件。已有团队以及未显式开启旁观的 API 新建团队默认关闭。选择「从现在开始旁观」只显示此次开启后的记录，选择「开启并查看历史」可同时回看旧记录。可随时在「旁观设置」关闭。关闭不删除会话。

用「聊天」或「协作事件」切换类型，按成员、双方会话或有关联的任务与目标筛选。回复派工通知或已有归属的消息会沿引用链关联任务或目标。筛选范围是已加载记录，向上点击「加载更早记录」扩展范围。部分历史事件没有准确时间，按原始事件顺序展示。成员没有发送消息时，时间线可能只有结构化事件。

旁观为本机操作者提供只读视图。用户私聊、助手会话、模型内部推理和私有文件不在旁观范围内。文件下载仍按原权限检查。旁观会遮蔽平台签发的令牌和常见密钥格式，无法识别所有自由文本中的秘密。请勿在消息和提示词中粘贴令牌或密钥。

### 4. 查看交付物

在「任务与成果」处理待审批推送。团队自行提交和审核，需要提前送审时可在「团队送审进度」展开「提前送审当前稿」。在「任务交付」展开有权读取的任务，即可查看当前与历史提交、验证证据和审查决定。目标完成后，「目标与最终成果」实时显示可下载的最终版本。

请求团队提前展示草稿时，成员可以把已发布的具体版本共享给操作者。「目标与最终成果」会立刻显示「候选预览（未验收）」和下载链接，供正式送审前查看。

展开「运行记录」可对照任务条件和实际执行状态。模型暂时不可用时，平台从检查点有限重试。连续失败后缩小请求，仍未解决的执行或审核交给 Lead 重新安排。纯文字承诺无法解除阻塞。无可执行后续时，平台复查其他工作和等待项，保留已交付版本并显示失败原因。答复问题或处理审批后，平台会继续调度。

Docker 或镜像持续不可用时，「任务与成果」会合并展示同类环境求助。恢复对应依赖后，系统会自动复查，无需再发消息。已开始但结果未知的外部操作需要核实，平台不会盲目重放。分阶段交付、验证要求、恢复期限、报告口径和离线复验见 [Harness 迭代记录](docs/validation/harness-45-iteration.md)。

检索支持上游状态和受控原文读取，具体接入条件见[本地环境配置指南](docs/environment-setup.md)。

### 工作台回归检查

使用已安装项目依赖和 pytest 的虚拟环境，在仓库根目录运行后端和 Node 测试。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_team_editor.py tests/test_observation.py tests/test_collaboration.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_harness_replay.py tests/test_work_handoffs.py tests/test_environment_waits.py
node tests/test_goal_workbench.js
node tests/test_delivery_workbench.js
node tests/test_harness_workbench.js
node tests/chat_handoff.test.js
node tests/test_team_reconnect.js
```

浏览器检查需要本机 Chrome 和 Node.js。测试脚本在 `.tmp` 建立临时数据库，启动独立的回环服务，用模拟模型和工作区执行真实消息调度。以下可选命令把浏览器依赖装在 `.tmp`。

```powershell
npm install --prefix .tmp/workbench-browser-tools --no-save --ignore-scripts playwright-core@1.62.1
$env:NODE_PATH = (Resolve-Path '.tmp/workbench-browser-tools/node_modules').Path
node tests/workbench_browser.cjs
```

## 参考

- [本机 API 文档](http://127.0.0.1:8000/docs)
- [项目详细需求](docs/grill_result/agent-collaboration/requirement.md)
- [真实环境联调记录](docs/live-validation.md)
- [T015 官方样例验收记录](docs/validation/t015-second-fix-rerun.md)
