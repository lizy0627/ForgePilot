# ForgePilot

ForgePilot 是面向本地 C++、CMake 和 Qt 工程的 Windows 桌面研发助手。你可以在**自由聊天**中讨论代码，也可以在 **Agent 工作台**提交缺陷或功能需求。对于代码任务，ForgePilot 先分析仓库并列出准备修改的文件，等你批准后，再在独立的 Git 工作树中实现、构建和运行测试。最后由你查看 Diff、测试结果和审查意见，决定如何交付。

## 快速开始

已拿到 Windows x64 发布包，可以直接从解压目录启动。使用源码时，需要先构建一次 Qt 客户端。下列命令均在 Windows PowerShell 中执行。

### 使用 Windows 发布包

1. 将 `ForgePilot-<version>-windows-x64.zip` 完整解压到可写目录。
2. 在解压目录运行 `.\scripts\Check-Release.cmd`。它会加载 Qt/QML 界面并检查本机后端的 OpenAPI 接口，全程离线。
3. 运行 `.\Start-ForgePilot.cmd`。首次启动会打开「首次运行配置」，按下文填写模型信息。

包内已包含客户端、Qt 运行库和冻结后的 Python 后端，普通聊天无需另装 Python、uv 或 Qt SDK。若 Windows 提示缺少 VC++ 运行库，可安装包内的 `client\build\Release\vc_redist.x64.exe`。执行代码任务时，还要准备目标工程自己的编译器、依赖和测试工具。详见[发布包使用说明](docs/windows-release-readme.md)。

### 从源码构建

| 依赖 | 用途与要求 |
| --- | --- |
| Git、CPython 3.12.x、uv | 获取源码并安装后端锁定依赖。安装脚本要求 `uv.exe` 位于 `PATH`，并使用本机已有的 Python 3.12。 |
| Visual Studio 2022 | 安装「使用 C++ 的桌面开发」、MSVC v143 x64 工具链和 Windows SDK。 |
| Qt 6.8、CMake 3.21+ | 客户端使用 Qt Quick、QML、Quick Controls、Quick Dialogs、Network 和 Concurrent，测试使用 Qt Test。选择 MSVC 2022 x64 Kit，仓库 CI 使用 Qt 6.8.3。 |
| ripgrep、clangd、Ninja | `rg` 用于搜索仓库，clangd 配合编译数据库提供定义与引用查询，Ninja 用于选择该生成器的工程。 |

克隆开发分支，复制配置模板，并用记事本打开本机配置文件。

```powershell
git clone --branch develop https://github.com/lizy0627/ForgePilot.git
Set-Location .\ForgePilot
Copy-Item .\scripts\local-env.example.cmd .\scripts\local-env.cmd
notepad .\scripts\local-env.cmd
```

填好 `FORGEPILOT_VS_ROOT`（Visual Studio 安装根目录）、`FORGEPILOT_QT_KIT`（含 `bin\windeployqt.exe` 的 Kit 目录）、`FORGEPILOT_CMAKE` 和 `FORGEPILOT_UV`（可执行文件的完整路径）。若 Python 3.12 不在 `PATH`，填写 `FORGEPILOT_PYTHON`。未安装的可选工具请清空对应占位值。模型密钥在桌面窗口中填写。

```powershell
.\scripts\Setup-Agent.cmd
.\scripts\Check-Environment.cmd
.\scripts\Build-Client.cmd
.\Start-ForgePilot.cmd
```

安装脚本按 `agent/uv.lock` 创建仓库根目录下的 `agent.venv`。构建脚本使用 `msvc2022-x64` 和 `release` 两个 CMake preset，将客户端及 Qt 运行库部署到 `client/build/Release/`。

填好本机工具路径后，也可以直接双击根目录的 `Start-ForgePilot.cmd`：源码模式会在后端环境缺失或不完整时调用安装脚本，再构建并部署当前 Qt 客户端，最后通过 `agent/desktop.py` 启动桌面和后端。重复启动会打开已有实例的窗口，不重复构建。若已构建且只需快速打开，可运行 `.\Start-ForgePilot.cmd -SkipBuild`。发布包直接使用包内程序，不安装依赖或构建。

双击 `Stop-ForgePilot.cmd` 会通知当前安装的受管实例关闭，等待桌面、后端及其子进程退出；未运行时可重复执行。停止操作不安装依赖、不构建客户端。脚本支持 `-NoPause` 用于自动化，也支持 `-Config <配置文件路径>` 指定独立配置；启动与停止时应使用同一配置。启动失败时窗口会保留错误提示。

### 配置模型并连接

1. 在「首次运行配置」填写兼容 OpenAI Chat Completions 的服务地址、聊天模型、任务模型及 API Key。服务地址填写供应商的 API 根地址，例如以 `/v1` 结尾的地址。只体验聊天时，聊天模型和任务模型可填同一标识，摘要模型留空会沿用聊天模型。
2. 要使用 Agent 工作台，再填写「独立审查模型」「任务模型家族」和「审查模型家族」。任务模型负责分析、规划、实现和修复，审查使用不同模型及不同家族。任务和审查模型都需支持工具调用。使用云端模型处理仓库内容时，勾选「允许工作任务向云端模型发送项目内容」。
3. 点击「保存配置」，再点击「重启并生效」。主窗口显示「本机服务已连接」后即可使用。配置可以离线保存。要验证服务能力，可按需点击「普通文本」「流式回答」或「工具调用」，也可运行 `.\Check-Model.cmd` 检查已保存的模型连接。这些检测会发送真实请求，可能产生费用。

以后可从「设置 → 连接与运行」或 `.\Configure-ForgePilot.cmd` 修改配置。后端默认监听 `127.0.0.1:8765`。关闭桌面窗口后后端仍可运行，使用 `.\Stop-ForgePilot.cmd` 可停止当前实例。

## 使用指南

### 在自由聊天中询问代码

打开「自由聊天 → 新对话」即可提问。如果想问当前工程，点击输入框旁的「关联项目」，选择仓库，将工具模式切换到「项目」。在下面的 Qt 示例中，可以先用一个问题定位相关代码。

> 点击 Activate 后，哪个槽函数负责更新状态？请给出文件和函数名。

| 工具模式 | 适用场景 |
| --- | --- |
| 自动 | 由问题内容判断是否需要项目或联网工具，默认使用此模式。 |
| 快速 | 直接向模型提问，不调用工具。 |
| 项目 | 读取和搜索已关联的仓库，适合定位实现、解释调用关系。 |
| 联网 | 使用已配置且允许聊天调用的远程 MCP 工具，需要先在设置中启用相应工具。 |

侧栏可重新打开历史对话，也可通过「记忆」查看和管理用于后续聊天的信息。

### 用 Agent 工作台修复 Qt 按钮状态错误

仓库附带一个有意保留缺陷的 Qt Widgets 小程序。点击 **Activate** 后，控制器已变为 `Active`，界面标签却仍显示 `Ready`。现成的 `button_updates_status` 测试会模拟两次点击，同时检查标签文本、信号参数和发射次数。[示例工程](eval/demo/qt-button-status/) · [验收测试](eval/demo/qt-button-status/tests/tst_button_status.cpp)

1. **准备独立的示例仓库。** 在 ForgePilot 源码根目录执行下列命令，将 Qt 路径换成本机实际值。该示例需要 CMake 3.24+ 及 Qt Widgets、Qt Test。脚本会在指定的新目录初始化 Git 并创建含缺陷的基线提交。

   ```powershell
   $demo = Join-Path $env:USERPROFILE 'ForgePilot-ButtonDemo'
   .\scripts\Initialize-ButtonStatusDemo.ps1 -Destination $demo -QtKitRoot 'C:\Qt\6.8.3\msvc2022_64'
   ```

2. **描述预期行为。** 打开「Agent 工作台」，选择刚创建的项目目录。可以将下面这段话粘贴到「任务目标」。

   > 修复点击 Activate 后标签仍显示 Ready 的问题。首次点击应显示 Active 并发出一次状态变化信号，重复点击不应再发出信号。保留现有测试，以 `button_updates_status` 通过为验收条件。

3. **预览并创建任务。** 点击「预览任务基线」，核对 Git 提交和 CMake 源目录，再点「创建 Agent 任务」。已有仓库默认从 `HEAD` 开始。若要纳入未提交的文件，需勾选、重新预览并确认对应补丁。
4. **审批计划。** 在「任务流程」中查看根因分析、拟修改文件和验证步骤。确认范围后点「批准当前修订」。工作台随后才采集构建与测试基线，并在隔离工作树中修改代码。构建和测试会运行所选工程的程序，因此只批准你信任的工程。若需扩大文件范围，工作台会再次请求批准。
5. **核对修改和测试。** 在「实现 → 实现代码修改」中选择文件，查看「文件差异」。在「验证与修复 → 构建与测试」检查 CTest 结果，确认原先失败的 `button_updates_status` 已通过，再查看「独立代码审查」对验收条件的逐项核对。
6. **交付补丁。** 任务成功后，在「交付 → 准备交付结果」选择「生成补丁」，预览后确认，结果中会给出补丁路径。如需将修改写回仓库，可选择「压缩合并到目标分支」并核对目标分支和提交。

### 在自己的工程中创建任务

选择项目目录后，在「高级选项」中可将任务类型设为「修复缺陷」或「实现功能」。如果仓库包含多个 CMake 工程，选择本次要构建的源目录。依赖预设的项目还可填写 configure、build 和 test preset 名称，在基线预览中核对实际构建配置。

从空目录开始时，工作台会列出将要执行的 Git 初始化操作。核对目标路径，勾选「我确认在上述目录执行初始化」，再点「初始化并创建任务」。首个提交会保存在该目录，即使之后取消编码任务也会保留。

### 模型调用次数与用量

普通多 Agent 任务按**工作流节点**限制模型调用次数。起草任务规格和生成计划各有一个编排节点，两项分析也各有独立额度。[内置角色注册表](agent/forgepilot/agents/registry.py)

| 节点 | 模型调用次数上限 |
| --- | ---: |
| 编排（起草规格、生成计划） | 每个节点 3 |
| 根因分析、影响与测试分析 | 每个节点 6 |
| 实现 | 8 |
| 审查 | 每个审查节点 6 |
| 修复 | 每轮修复节点 6 |

每次向模型发起请求前扣 1 次。工具返回后再次请求模型、网络重试、切换备用模型、要求模型纠正结构化输出，都消耗当前节点的剩余次数。重试同一节点沿用剩余额度，重启后无法核实余额时会拒绝重试。工具调用次数和节点时限单独约束。[模型网关](agent/forgepilot/models/gateway.py) · [节点预算](agent/forgepilot/models/accounting.py)

日常 CLI、桌面聊天（含流式）、摘要和 Agent 任务使用服务端默认输出长度。ForgePilot 记录输入和输出 token 用量，日常请求省略 `max_tokens` 和 `max_completion_tokens`。新模型配置和新任务节点快照均省略输入、输出 token 上限。付费预检按活动总预算和单次输出上限核准请求，真实模型评测按评测批次和单次运行的剩余预算限制输出。[付费预检](scripts/preflight_scenarios.py) · [评测运行器](eval/forgepilot_eval/runner.py)

### 扩展检索与复用任务经验

- **代码索引（RAG）**　在运行配置的高级选项中启用 Embedding，填写模型和服务地址。重启后在设置中为选定仓库「构建索引」，创建任务时可选择使用。检索结合文本匹配、可用的 clangd 信息及本地 Qdrant 向量索引。索引不可用时仍可使用文件检索。
- **MCP 工具**　在「设置 → MCP 工具」配置服务，查看其提供的工具并启用需要的只读工具。工作台的「高级选项」可指定本次任务使用的工具。
- **本机技能库**　在任务结果处选择「提炼为技能」，把处理步骤和验收经验整理为草稿，审核收录后可在新任务中选用。当前发行清单为空，首次打开本机技能库时可能没有条目。[内置技能清单](resources/skills/catalog.json)

## 项目结构

桌面端通过 HTTP 向本机 FastAPI 服务提交对话、任务和审批操作，通过 SSE（服务器发送事件）接收流式回答与任务进度。Python 后端负责调用模型、管理 Git 工作树、运行 CMake/CTest，并将任务状态和历史记录存入 SQLite。

| 路径 | 从这里了解 |
| --- | --- |
| [client/](client/) | C++20、Qt 6 和 QML 桌面端，包含自由聊天、工作台、配置窗口及客户端测试。 |
| [agent/forgepilot/](agent/forgepilot/) | Python 后端。对话、模型路由、任务编排、代码检索和交付都在这里实现。 |
| [protocol/](protocol/) | 客户端与后端共享的 OpenAPI 描述、事件 JSON Schema 和请求示例。 |
| [resources/](resources/) | 执行计划、变更集、验证报告等任务产物的 Schema，以及技能发行清单。 |
| [eval/](eval/) | 可复现的示例工程、评测任务、运行器和判分程序。 |
| [scripts/](scripts/) | 安装、构建、测试、演示工程初始化及 Windows 打包入口。 |

## 开发、测试与打包

以下命令均从源码根目录运行。客户端测试复用已完成的 Release 构建。

| 操作 | PowerShell 命令 |
| --- | --- |
| 运行 Python 后端测试 | `.\scripts\Test-Agent.cmd -q` |
| 运行 Qt 客户端测试 | `.\scripts\Test-Client.cmd` |
| 运行客户端与本机后端的集成测试 | `.\scripts\Test-ClientIntegration.cmd` |
| 运行离线代码检索评测 | `.\agent.venv\Scripts\python.exe .\eval\run_retrieval.py --mode all --repository .` |
| 生成 Windows x64 ZIP 并校验解压后的程序 | `.\scripts\Package-Windows.cmd -Version local -Verify` |

打包输出在 `artifacts/`，包含 ZIP 和对应的 SHA-256 校验文件。CI 在 Windows 上运行后端和客户端测试，核对导出的协议文件，并验证解压后的程序能否独立启动。[CI 工作流](.github/workflows/ci.yml)

使用 VS Code 开发时，打开仓库根目录，安装 Python 和 Python Debugger 扩展，在「运行和调试」中选择「ForgePilot: 启动桌面」并按 F5。[VS Code 启动配置](.vscode/launch.json)

## 常见问题

### 聊天能用，为什么代码任务无法开始？

先检查运行配置中的任务模型、审查模型及其家族，再用「工具调用」检测模型能力。若使用云端服务，确认已允许发送项目内容。若错误出现在预览或构建阶段，在高级配置中核对 Git、ripgrep、CMake 和 CTest 的路径，并确认本机安装了目标工程需要的编译器和 SDK。

### CMake 配置失败后，如何继续？

在工作台打开失败的基线节点，查看第一条 CMake 错误。缺少 Qt 或编译器时，补齐依赖后重试。若错误来自工程的构建文件，且界面提供「修复构建配置」，可先核对拟修改的文件与补丁，批准修复，再从修好的基线继续原任务。验收条件明确要求受保护测试时，还需在高级配置中指定该工程对应的独立 Oracle 测试目录。

### 在哪里查看本机配置和启动日志？

桌面配置位于 `%LOCALAPPDATA%\ForgePilot\launcher\<安装路径哈希>\config.json`，API Key 由当前 Windows 账户使用 DPAPI 加密保存。启动失败时，查看安装目录下 `logs/desktop/` 中本次运行的日志。若提示默认端口已被占用，可在运行配置的高级选项中更换本机后端端口后重新启动。

每次新启动后端或重启生效时，启动器都会创建一个运行目录。重新打开仍在运行的实例会沿用原目录。需要长期保留的诊断日志，请提前复制到其他位置。

- 启动和退出时，启动器按启动时间从新到旧保留最近 7 天内最多 10 个运行目录（含本次），合计以 50 MiB 为限。正在使用、无法确认归属或含链接的目录会跳过，因此可能暂时超出上限。
- `backend.log` 和 `client.log` 分别按 5 MiB 轮转，每个日志最多保留 4 个备份。退出时删除本次的 `backend.ready`。
- 启动时回收超过 24 小时的启动握手文件和已识别的临时文件。清理范围不包括聊天记录、数据库或保存的配置。
