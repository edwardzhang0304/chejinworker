# 当前 Hook 产品版本：0.10.3

本目录为 0.10.3 正式灰度候选。运营后台、后端包与 C2 合同基线同版；协议结构号及历史恢复合同保持原有语义。Windows 实机验收状态以本次发布记录为准。

# 车金 Worker 客户端

这是 P1a Windows 单应用客户端工程，最终交付物是 `CheJinWorkerClient.exe`。

当前状态：

- 已完成：客户端工程结构、绑定信息本地存储、Worker Shell/UI、组件化 Worker WebView 展示层、接口调用层、任务领取/串行执行 Runner、OmniAuto RPA Bridge、mock add_friend 主链路、PyInstaller 打包脚本、自检脚本和基础单元测试。
- 已接入：真实 add_friend 执行固定调用 OmniAuto `add-friend-entry-click-plan-windows`，由 OmniAuto 负责窗口探测、OCR、点击/输入、发送邀请、结构化步骤/失败结果和证据文件输出。
- 未完成：真实 Windows 微信 RPA 闭环仍需在 Windows + 已登录微信桌面客户端环境持续回归。微信不同版本的控件树、按钮文案和窗口结构可能需要继续调整。
- 验收限制：在 Windows + 已登录微信桌面客户端环境完成实机联调并产出 `.exe` 前，不能按“RPA 已完成”或“客户端可提真实闭环测试”对外结论。

工程边界：

- `chejin_worker_client/web_ui.py`：V14 默认 Worker 客户端展示层，使用 PySide QtWebEngine + QWebChannel 承载 UI 基准组件构建后的 `web_assets`
- `chejin_worker_client/web_assets/`：由 `packages/worker-ui-baseline` 构建出的客户端页面资产，覆盖绑定、等待、执行中、完成、失败、设置和日志页；该目录只作为构建产物，不手工维护
- `chejin_worker_client/ui.py`：V13 PySide 手写 Worker 工作台 UI，仅作为排查 fallback 保留
- `chejin_worker_client/task_runner.py`：任务领取、串行执行、恢复和上报
- `chejin_worker_client/rpa_bridge.py`：把服务端任务转为 OmniAuto 本地 RPA 命令
- `omniauto-rpa/apps/wechat_ai_customer_service/adapters/wechat_win32_ocr_sidecar.py`：正式打包内置的 OmniAuto RPA sidecar

开发启动：

```powershell
cd worker-client
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\python -m chejin_worker_client.main
```

默认启动 V14 组件化 Worker 客户端窗口。旧 Tk demo UI 已删除；如需临时回退 V13 PySide 手写 UI 排查，可设置：

```powershell
$env:CHEJIN_WORKER_UI_MODE="pyside"
.\.venv\Scripts\python -m chejin_worker_client.main
```

打包 exe：

```powershell
cd worker-client
.\scripts\build-windows.ps1
```

打包脚本会执行：

- 安装依赖
- 运行 `python run_checks.py`
- 运行 mock 预检并生成 `dist\reports\preflight-build-report.json`
- 直接打包当前源码树中的 `omniauto-rpa`
- 使用 PyInstaller 生成 Windows 单应用目录
- 校验当前 OmniAuto 完整源码树与安装包内完整目录一致
- 生成 `dist\reports\CheJinWorkerClient.manifest.json`，记录 Worker 提交、分支、合同版本和 SHA、OmniAuto 基础提交、选择性来源、车金集成提交和 tree SHA、测试/预检结果及安装包 SHA

正式打包要求 Git 工作区干净，且不允许跳过测试或预检。调试包必须显式执行：

```powershell
.\scripts\build-windows.ps1 -DevelopmentBuild
```

调试包 manifest 会标记 `formal_release=false`，不得作为正式发布包。

正式 Windows 包的 Vision 凭据只允许由 CI Secret
`CHEJIN_VISION_CLIENT_API_KEY` 注入，不得写入源码、提交记录、构建日志、
manifest 或故障证据。正式包固定 Provider、HTTPS 接口地址、模型和请求格式，
并忽略普通环境变量对这些配置及凭据的覆盖；只有源码开发包可以使用
`CUSTOMER_IMAGE_UNDERSTANDING_*` 环境变量联调。新 Windows 电脑不需要安装
Python，也不需要手工配置 Vision 环境变量。

正式包启动预检会使用一张内存中的 32×32 合成白图请求固定 Vision 服务，
确认凭据、网络、接口与固定模型均真实可用。该探针不读取或上传客户图片；报告
只记录“能力可用/不可用”、HTTP 状态和固定模型信息，不保存 Provider 响应正文、
异常原文或 Key。

随客户端分发的凭据无法做到绝对不可提取。因此生产环境必须使用独立、低权限、
仅允许指定 Vision 模型的客户端 Key，并在 Provider 侧设置额度、限流、监控、
吊销和轮换。CI Secret 是否已采用这些外部控制属于正式发布门禁，客户端代码本身
不能替代 Provider 侧权限配置。

产物：

```text
worker-client\dist\CheJinWorkerClient\CheJinWorkerClient.exe
```

校验已有产物：

```powershell
.\scripts\validate-package.ps1
```

正式客户端默认连接 `https://service.example.invalid/api`，完整解压 ZIP 后可以直接双击 `CheJinWorkerClient.exe`，不需要先执行命令配置后端地址。

正式 UAT 包完整解压后，必须用包内启动脚本显式指定本次测试的后端 API。启动脚本会先检查后端、微信和运行依赖，把 JSON 报告保存到 `%LOCALAPPDATA%\CheJinWorker\diagnostics\`；预检失败时不会启动客户端：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\start-uat.ps1 -ApiBaseUrl "https://本次-UAT-后端/api"
```

本地开发和独立 UAT 仍可通过环境变量覆盖：

```powershell
$env:CHEJIN_API_BASE_URL="https://your-host/api"
```

RPA 模式：

- `CHEJIN_RPA_MODE=real`：调用内置 OmniAuto sidecar，要求 Windows + 已登录微信桌面客户端。
- `CHEJIN_RPA_MODE=mock`：仅用于开发联调，模拟 add_friend 步骤和结果。

本机数据位置：

```text
%LOCALAPPDATA%\CheJinWorker\
```

截图证据只会在 `%LOCALAPPDATA%\CheJinWorker\artifacts\` 内清理。成功流程默认保留 7 天，失败或发送结果未知的关键证据默认保留 30 天，默认最大占用 2GB；正在执行的 flow 会被保护。以下环境变量可覆盖默认值：

```powershell
$env:CHEJIN_ARTIFACT_SUCCESS_RETENTION_DAYS="7"
$env:CHEJIN_ARTIFACT_CRITICAL_RETENTION_DAYS="30"
$env:CHEJIN_ARTIFACT_MAX_BYTES="2147483648"
$env:CHEJIN_ARTIFACT_CLEANUP_INTERVAL_SECONDS="86400"
```

本地自检：

```powershell
cd worker-client
python run_checks.py
```

自检内容包括单元测试、无 UI 的 Runner + mock RPA 端到端冒烟，以及 Python 编译检查。

Windows 环境预检：

```powershell
cd worker-client
.\scripts\run-preflight.ps1 -RpaMode real -ApiBaseUrl "http://127.0.0.1:8000/api" -ReportPath ".\preflight-report.json"
```

开发机不探测真实微信时可跑：

```powershell
.\scripts\run-preflight.ps1 -RpaMode mock -SkipWechat
```

预检会检查 Windows/RPA 模式、依赖、OmniAuto sidecar 文件、内置 Vision
真实能力、本地数据目录、绑定状态、后端 `/readyz` 和微信桌面客户端探测结果。
报告只显示 Vision 安全状态，不输出凭据或 Provider 响应正文。存在 `error` 级失败时
命令返回非 0。

微信实机诊断：

```powershell
cd worker-client
.\scripts\collect-wechat-diagnostics.ps1
```

诊断会在 `%LOCALAPPDATA%\CheJinWorker\evidence\` 下生成微信窗口控件树 JSON；如果当前 pywinauto 能捕获窗口图像，也会生成同名 PNG。该材料用于校准真实微信版本下的搜索框、添加通讯录入口、备注输入框和发送按钮识别。

Windows 实机验收前置项：

- 后端 `/readyz`、Worker 绑定/校验/心跳/领取/步骤/完成/失败接口可用。
- 后台已创建 Worker，并拿到有效 `Worker ID` / `Worker Token`。
- Worker 领取的 `add_friend` 任务必须包含可执行搜索字段：明文 `primary_phone` / `phone_plain` 或 `wechat`。普通后台任务详情仍只展示脱敏号码。
- Worker 领取的 `add_friend` 任务必须包含正式 RPA 字段：`verify_message`、`remark_name`、`remark_code`，且 `remark_name` 必须包含 `remark_code`。缺任一字段时客户端返回 `TASK_PAYLOAD_INVALID`，不触达微信 UI。
- Windows 机器已登录微信桌面客户端，且同一时间只允许一个 Worker 控制微信窗口。
- `CHEJIN_RPA_MODE=real` 下完成 add_friend 全链路：领取任务、调用 OmniAuto `add-friend-entry-click-plan-windows`、搜索客户、发送添加通讯录邀请、上报 `invite_sent` 或 `already_friend`，失败时上报 PRD 约定 `error_code` 和取证。
- 使用 `.\scripts\build-windows.ps1` 产出 `worker-client\dist\CheJinWorkerClient\CheJinWorkerClient.exe`，并在干净 Windows 机器启动验证。

## Hook 组件维护入口（源码能力，实机验收后交付）

`Update-CheJin-Hook.cmd` 调用同目录 `update-hook-component.ps1`，由已更新的
Worker 执行独立组件维护命令；它不属于普通“检查更新”的自动替换步骤。
操作者先暂停接单，关闭 Worker 和所有工作微信进程，确认微信自动语音转文字
保持关闭，然后在文件选择窗口选择提供方 DLL。入口仅接受源码中已核准的
新旧 SHA-256，不接受任意 DLL，也不修改账号绑定、端口、激活文件或业务凭证。
文件名可以是下载时的名称，实际目标始终从原部署配置取得 `version.dll`。

原 DLL 和部署配置恢复凭证位于
`transactions/hook/components/<新组件 SHA-256>/`；界面入口的诊断结果位于
`artifacts/hook/component-updates/`。文件替换与 SQLite 配置更新分步留有恢复
凭证，中断后重走同一入口核对已知状态；无法识别的现场停止，不猜测或清数据。
`Rollback-CheJin-Hook.cmd` 沿同一入口恢复原 DLL 和部署配置。

目前核准的候选为提供方 2026-10-22 文件，SHA-256
`eaab817334789b23cc788ea1dd14a84485d3776bb98d3114662384d3665110a7`；原组件为
`9d6447c7c614d3218878f8790f901f326133c08aac02b7c58903dacc9ff2c24a`。
DLL 本体留在私有交付材料，不进入公开源码。激活码沿用原码，维护入口不读取或保存激活码。

完成替换只表示文件和配置一致，不表示接口已通过验收。必须实际点击原工作微信
快捷方式，核对配置生成的 `StartPort`、`ConnectType=http`、`RecvType=0`、
进程和组件加载、端口归属、原账号以及 Worker 环境与原凭证恢复检查。之后用受控
的新语音验证转写及 DownloadVoice 比对，并验证正常文字收发。旧的结果未知语音
不得自动重试。正常接单由销售在验收后明确恢复；此入口不自动启动微信或接单。

## PE-01 运行期性能证据（源码候选）

Hook 正常启动在部署核验之后启动一个独立采样子进程；Worker 退出时有界结束。
启动 ID、PID 和进程创建时间共同确定归属。Qt 渲染进程、OCR 子进程由创建入口登记；
微信只使用现有身份校验已确认的进程。不扫描无关进程，不记录正文、凭据或完整内存。

`performance_contract.py` 是唯一采样策略入口，`performance_evidence.py` 接收有界诊断快照，
`performance_sampler.py` 独立取资源样本，`performance_store.py` 负责分段保留。
`performance_export.py` 仅适配原 Collector，销售仍从桌面“车金故障诊断”导出一个 ZIP。

| 项目 | 默认值与含义 |
|---|---|
| 资源采样 / 异步状态交付 | 15 秒 / 1 秒，业务调用不等采样或写盘 |
| 数据目录 | 原数据目录下 `artifacts/performance`；不放入 `transactions` |
| 普通保留期 / 单段 / 总容量 | 72 小时 / 1 MiB / 64 MiB，先到的限制生效 |
| 事件保护 | 触发前后各 10 分钟；持续条件合并，退出中断会标明 |
| 主进程及已登记 UI/OCR 子进程 CPU 异常 | 持续 120 秒达到 90%，单个逻辑核心为 100% |
| 主进程及已登记 UI/OCR 子进程内存增长 | 相对本启动已见最低 RSS 增长 256 MiB 并持续 120 秒；不等于泄漏 |
| UI / 业务循环 / 活跃阶段 | 10 秒无 UI 脉冲 / 120 秒无推进 / 300 秒仍未结束；注明等待原因 |
| 线程栈 | 同事件最多 3 次，至少相隔 5 秒；只有模块、函数和行号，无局部变量 |
| 诊断预算 | 沿用原 ZIP 100 MiB、45 秒和文件数限制；原动作凭证及当前故障优先 |

收到、投影、投递与回执计数来自实际提交入口；历史查询行数、字节、耗时及缓存命中、失效
来自原操作。转写、发送、恢复使用既有调用与阶段入口；服务端生成状态来自原批次查询。
不为了取证额外查询全库。尚未恢复的队列初值明确为未知，相对增减不能冒充绝对积压；
有界批次集合仅代表最近已观察状态。活动阶段为空与尚未收到 Worker 快照分别表示。

突发峰值不足持续门限不会生成持续资源异常；正常长操作仍可能触发阶段异常，
因此事件仅用于定位，不自动停单或认定死锁。主进程和身份验证通过的 UI/OCR 子进程，
按角色、PID 及创建时间分别判定 CPU/内存增长；微信仅作资源对照。首个 CPU 样本未知，
新子进程重建自己的基线，身份不符或不可读不冒充正常；短于 15 秒的资源峰值可能漏采。

Collector 先收未知发送和原动作凭证，再按最新故障索引及近期/当前任务日志里的关联编号，
有界收取当前故障包（含原发生记录、关联现场和证据索引），随后才收性能材料。
旧故障目录不整体前移；性能内部仍按受保护异常窗口、重启对照、普通细节排序，
容量/时间/文件数不足时逐项写入清单，不宣称证据完整。

原始样本、事件和缺口跨重启保存。坏行、权限或磁盘问题、丢样、预算省略、
异常退出未确认分别记录。冻结材料耗尽预算时保留旧材料并记录新采样缺口。
已检测到时钟跳变后，本启动按单调时间老化；旧启动年龄不明的普通材料仅按容量退休，
避免修改电脑时间后误删冻结窗口。性能记录失败不能改变业务接单或原发送凭证。
导出目的地已存在时拒绝覆盖原 ZIP。

验收边界：已增加源代码独立子进程、实际生产消费、Qt 导出任务、重启和异常退出、
加速容量/保留期验证。加速测试不是实际连续 48 小时，也不是 Windows 私有内存、句柄、
封装 EXE 子进程或销售现场验收；这些结果必须在发布验收中另列。
