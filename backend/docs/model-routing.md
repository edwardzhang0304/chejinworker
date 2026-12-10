# 后端模型配置（候选实现，未上线）

生成、格式修复和内容修订使用生成模型；审核可独立选择模型，未配置或显式留空时跟随生成。两者共用一个 HTTPS 接口和密钥，不新增后台页面、不增加审核次数、不调整审核通过规则。模型失败不会自动切回其他提供方。

## 配置入口

JSON 文件仍由 `C3_OMNIAUTO_CONFIG_PATH` 指定，在 `customer_service_brain` 中配置下表字段；对应环境变量优先。默认配置文件继续使用原 DeepSeek 配置。修改环境变量后需由运维按发布流程重建后端进程，不是页面实时切换。

| JSON 字段 | 环境变量 | 含义 |
| --- | --- | --- |
| `provider` | `C3_OMNIAUTO_PROVIDER` | `deepseek` 或 `openai_compatible`；本次 Claude/Gemini 网关采用后者 |
| `base_url` | `C3_OMNIAUTO_BASE_URL` | API 基础地址，如 `https://model-gateway.example.invalid/v1`，不包含 `/chat/completions` |
| `model` | `C3_OMNIAUTO_MODEL` | 生成、修订用网关模型 ID |
| `semantic_reviewer_model` | `C3_OMNIAUTO_REVIEWER_MODEL` | 审核模型 ID，留空跟随生成 |
| `api_key_env` | `C3_OMNIAUTO_API_KEY_ENV` | 保存密钥的环境变量名，而非密钥本身 |
| `json_mode` | `C3_OMNIAUTO_JSON_MODE` | 默认 true；false 不向 API 发送 `response_format` 参数 |
| `send_temperature` | `C3_OMNIAUTO_SEND_TEMPERATURE` | 默认 true；false 不向 API 发送 `temperature` 参数 |
| `semantic_reviewer_json_mode` | `C3_OMNIAUTO_REVIEWER_JSON_MODE` | 默认继承生成选项，可单独覆盖 |
| `semantic_reviewer_send_temperature` | `C3_OMNIAUTO_REVIEWER_SEND_TEMPERATURE` | 默认继承生成选项，可单独覆盖 |

协议指接口格式，不是模型品牌。同一 OpenAI 兼容网关可选择 Claude 或 Gemini 模型。其他原生协议本次不开放为正式 C3 配置。JSON 不允许直接保存 `api_key`；默认密钥名为 `DEEPSEEK_API_KEY` 或 `OPENAI_COMPATIBLE_API_KEY`。指定密钥名后，缺失即报配置错误，不借用其他凭证。

正式 C3 优先使用已解析的阶段配置，旧 `LLM_PROVIDER`、模型档位和跨提供方 fallback 不得偷偷改写选定路由。审核缓存包含路由及请求选项，切换审核模型不会直接复用旧模型缓存。

## 已确认的 Hydrogen 测试配置

参照 [hydrogen.env.example](../configs/hydrogen.env.example)，将这些覆盖项合并到后台运行环境，密钥通过运行环境注入。**此文件是候选测试配置，不能直接代替含数据库和其他服务配置的完整环境文件。**

`gemini-4-hydrogen` 是该网关公布的 ID；没有独立核验其背后的模型版本。测试采用不发送 `response_format` 和 `temperature` 的组合。关闭 API 的 JSON 参数不会关闭回复 JSON 解析、审核字段一致性或发送保护。

测试配置 [chejin_c3_hydrogen.json](../configs/chejin_c3_hydrogen.json) 沿用原 8192 生成、16384 审核 token 预算及总时间预算。格式修复原默认仅 700 token；Hydrogen 测试配置将该项上限设为 8192，以包含推理开销，DeepSeek 默认文件不变。合成实验将 Hydrogen 压到 1000 token 时曾返回 HTTP 200 但正文为空且以 length 结束；不得将 HTTP 200 单独视为成功。没有为兼容模型放宽空回复、截断、错误格式或审核超时保护。

## 验证边界

本地测试覆盖配置继承、单独审核模型、修订沿用生成、凭证缺失、鉴权失败不跨提供方回退、严格审核、发送许可及原回执链。真实网关只使用合成内容，分别记录接口兼容和实际输出，不能据此承诺全部业务话术稳定通过。未部署、未验证 Windows/微信实机。

2026-11-16 独立复审：源码及本地链路通过，45 项通过（含 4 条完整链路），1 项旧测试失败单列。既有真模型格式修复案例只确认返回合法 JSON，未恢复查车查询或回复，因此查车格式修复的真模型业务验证仍待补验；不能将此前 9 次调用统称为业务验证通过。其余保存的推荐、暂缓购买、错价拦截及修订后重审证据保留。本次未追加真模型调用，不代表 Windows/微信实机已验收。

## 2026-11-18：DeepSeek 自然表达候选配置（本地实现，未部署）

本轮用户选择切回原 DeepSeek API。候选文件为 `configs/chejin_c3_deepseek_natural.json`，环境覆盖参照 `configs/deepseek-natural.env.example`。必须一起替换旧 Gemini 的 provider/base_url/model/api_key_env 及可选参数覆盖；仅换 JSON 文件会被旧环境变量盖回去。密钥仍从 `DEEPSEEK_API_KEY` 注入，不入库、不写入文件。审核默认跟随生成，仍可单独配置。

不改原默认配置文件及历史 Hydrogen 示例，不自动切换现网。新环境示例只用于合并模型覆盖项，不能替代完整运行环境。配置变更按原运维生效流程执行；本轮不打包、不发布。

`customer_service_brain.stage_sampling`（环境变量 `C3_OMNIAUTO_STAGE_SAMPLING` 为 JSON 对象）统一由 `llm_config.resolve_stage_sampling` 解析。缺省/`enabled=false` 保留既有请求行为；`{"enabled":true}` 使用以下默认值：

| 阶段 | thinking | reasoning_effort | temperature |
| --- | --- | --- | --- |
| understanding：原需求理解及查询纠错 | enabled | high | 不发送 |
| reply：原写回复、已分流的短回复及内容改稿 | disabled | 不发送 | 0.7 |
| review：原必要审核 | enabled | high | 不发送 |
| format_repair：原 JSON 格式修复 | disabled | 不发送 | 0 |

可在相应阶段对象覆盖同名字段；`inherit` 不宣称控制模式，不能同时设置温度或强度。非法模式、非数值/越界温度、开思考又配置温度、关思考又配置强度、send_temperature=false 与显式温度冲突，都在启用前报配置错误。目前只接受原 DeepSeek API 的显式模式；其他兼容网关需另行验证，不猜参数。

后端预检生成不含密钥的配置快照和 SHA256，JSON 传入本轮子进程；重试沿原阶段、内容改稿沿 reply、格式修复沿 format_repair。不会热读改变在途 attempt，不增加调用层、重试次数、并发或等待上限。理解阶段直接回答时沿原结果继续，不额外润色；既有免二审路径不增审核。审核缓存包含有效配置和审核提示词。

原模型调用账本记录阶段、配置摘要、实际请求模式/温度/强度；HTTP 诊断记录实际构造字段及响应的可用用量。区分“字段已发送”和“提供方已采用”，不会用 HTTP 200 或思考 token 单独证明自然度。原正式模型 ID `deepseek-v4-flash` 保留可配置；官方当前文档将其列为兼容别名，实际返回 model 另行记录，不承诺底层版本不变。

官方参数依据：[思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)、[模型变更](https://api-docs.deepseek.com/updates/)。思考模式忽略 temperature，故不发送；自然度需同源合成样本对照，0.7 仍是试验值。

2026-11-18 合成真模型记录：授权8次，实际8次（旧/新写法、需求理解、生成稿审核、错价审核、内容改稿、感谢短回复、查询语法修复），全部取得完整HTTP200/stop结果；这不是8个端到端业务场景。思考阶段返回了reasoning用量，非思考阶段未返回reasoning内容/用量。新旧同源生成输入分别7678/7133 tokens（减少7.1%），字符17767/17014（减少4.2%）；不据单样本声称耗时或自然度必然改善。

新生成稿获真实审核pass，错误报价获repair，内容改稿恢复合成车4为6.4万元；查询格式修复与原完整查询对象相等，并通过正式查询合同校验。改稿未追加一次真模型再审核，不能算改稿链路真实全通过。感谢短回复仍偏客套，自然度改善尚不确定，0.7保持候选试验值；不能因此增加程序风格拦截或额外润色调用。真实客户、Windows/微信实机未验，现网仍未切换。
