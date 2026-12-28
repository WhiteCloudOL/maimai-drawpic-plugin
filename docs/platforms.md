# 平台配置说明

适合准备账号、模型或本地工作流的管理员。本页按“准备条件 → 必填字段 → 最小配置 → 模型限制 → 高级配置 → 常见错误”列出各平台；日常创作见[使用指南](usage.md)。

目录：[通用规则](#通用规则) · [Agnes](#agnes-ai) · [OpenAI](#openai-与兼容服务) · [Google](#google-gemini) · [智谱](#智谱) · [MiniMax](#minimax) · [阿里百炼](#阿里百炼) · [火山引擎](#火山引擎方舟) · [硅基流动](#硅基流动) · [NovelAI](#novelai--novelapi) · [ComfyUI](#comfyui-本地工作流)

## 通用规则

下文列出新建实例的默认值和已知模型限制。已保存的模型 ID 不会随默认列表变动。插件一次最多接收 8 张源图，合计 40 MiB，单模型限制更低时以该模型为准。账号权限和兼容网关可能进一步限制模型、尺寸及返回格式。

各平台实例都有“启用反向提示词”，开启后可选填默认反向词。NovelAI 默认开启，其余平台默认关闭。关闭时忽略本次传入与平台默认反向词，保留风格预设自己的正反向内容。开启时，默认词追加到本次反向词后，并与风格反向词去重；开启英文改写的平台会一并改写最终反向词。无独立反向字段的平台会在改写后合并提示词。具体入口见[使用指南](usage.md#绘图与风格)。

工作台已将常用参数转换为下拉、勾选和尺寸输入控件，无需套用 TOML 的填写形式。按模型覆盖项会读取**当前编辑窗口**内的模型列表，包含尚未保存的新模型；兼容网关的特殊参数可以选择自定义值。扩展参数分别选择值类型，JSON 仅用于复杂对象或列表。

这些交互不改变平台实际支持的参数范围；常用选项不代表所有模型都支持。已有自定义值与暂未配置的模型覆盖会保留，不因切换控件被清空。需要直接编辑文件时，见[手动编辑配置](manual-configuration.md)。

在 **绘图平台 → 添加平台** 选择类型。所有类型可添加多个实例；名称去除首尾空白后按不区分大小写检查重名，必须全局唯一。多个账号、服务地址或工作流各用一个实例。

模型统一以 **平台名称/模型名称** 显示，例如 `openai/gpt-image-2`，模型列表只填写真实模型 ID，不设置别名。平台名称支持中英文但不能包含空格，可用 `_` 分隔；已有名称中的空格自动转换为 `_`，若与其他名称冲突则追加 `_2` 等后缀，保留原平台 ID、密钥和参数。旧别名、首选与备选模型、能力限制和会话偏好中的引用会备份并一起迁移。

如果旧别名与真实模型为同一模型设置了相互冲突的覆盖参数，迁移会保留原文件并明确报告冲突，需先统一参数；不会随机丢弃其中一份设置。

新增 OpenAI 实例默认名称为 `OpenAI_Compatible`，其他平台使用 `google`、`agnes` 等简短平台类型键。旧默认名称“OpenAI / 兼容服务”及上次迁移生成的 `OpenAI_/_兼容服务` 会修正为 `OpenAI_Compatible`，相关模型引用同步更新；同名实例使用 `_2` 等编号，已有自定义名称保留。

密钥首次配置时填写；保存后不回显明文，编辑留空保留。输入框旁的 **清空密钥** 只标记删除，可以撤销，保存平台后生效。示例中的模型都必须替换为**当前账号确实可用**的 ID，预填名称不代表开通权限；服务地址填写最终端点，API 不自动跟随重定向。

OpenAI / 兼容服务、Agnes、Google、阿里百炼、硅基流动和火山引擎提供 **从接口获取模型** 入口。使用当前连接草稿或已保存密钥进行只读查询，独立弹窗支持搜索、多选，确认后只追加新模型，保存平台后生效。绘图名称筛选可以关闭，筛选结果不等于已验证模型能力或账号已开通权限；兼容网关或部分服务模式没有模型列表接口时会显示错误，仍可手动填写。

百炼使用配置工作空间的 `/api/v1/models` 分页接口，只显示插件已接入的 Qwen Image、Z-Image、可灵与 Vidu 图像模型；硅基流动查询图片模型，Google 读取全部分页。智谱当前保留手动添加，NovelAI 与 ComfyUI 不使用此模型发现入口。

下面的最小示例是**工作台字段填写示意**，不是要粘贴进 `config.toml` 的配置块。点击 **保存平台** 后应看到平台卡片，并能在“开始创作”选择启用模型。除 ComfyUI 外，均需要平台授予的有效 API Key；勿将密钥放入反馈或截图。

## MiniMax

在工作台添加 **MiniMax** 平台，填写按量 API Key。默认地址为 `https://api.minimax.cn/v1`，国际站可按账户填写 `https://api.minimax.io/v1`；不填写具体生成路径。默认只添加 **`MiniMax-H3-Image`**，其他已接入模型可通过 **从官方预设添加** 选择。预设来自官方文档，并标明核对日期；当前 `/v1/models` 返回文本模型，不作为图片模型目录，也不以余额或模型权限错误冒充空列表。

| 模型 | 文生图路径 | 图生图路径与含义 |
| --- | --- | --- |
| `MiniMax-H3-Image`、`MiniMax-H3-Image-Highspeed` | `/images/generations` | `/images/edits`，多参考图编辑，按输入顺序传入 `images[].image_url` |
| `image-01`、`image-01-live` | `/image_generation` | 同一端点的 `subject_reference`，仅单人人物主体参考，不等同于 H3 通用图片编辑 |

主要参数均在平台设置中提供：

| 配置 | 作用与限制 |
| --- | --- |
| `size`、`model_size_overrides` | 默认 `auto`；H3 指定宽高时不能同时填写比例或面积。image-01 自定义宽高须同时在 512～2048 内且为 8 的倍数，不适用于 live |
| `aspect_ratio`、`area` | H3 自动尺寸支持 `auto` 或 X:Y，比例 1:3～3:1；面积档位 1K/2K/4K，留空为服务端 4K。image-01 使用官方固定比例，live 不支持 21:9 |
| `n` | H3 单次 1～10，image-01 系列 1～9。插件单任务总像素预算仍生效，大批量 4K 请减少张数或选择 1K/2K |
| `response_format` | URL 或 Base64。H3 发送 `b64_json`，旧协议自动发送 `base64`。URL 有效期 24 小时，仍受插件下载地址校验 |
| `output_format`、`output_compression` | 仅 H3，JPEG/PNG/WebP；压缩质量 0～100，默认 95，PNG 忽略压缩质量 |
| `stream` | 仅 H3 且 URL 返回；校验事件类型与图片序号，按输入序号整理结果，缺少终态或断流不重新生成 |
| `disable_prompt_enhanced` | H3 文生图默认增强；关闭增强后必须指定宽高或固定比例。编辑接口始终增强，不接受关闭 |
| `prompt_optimizer`、`seed` | 仅 image-01 系列，优化默认关闭；seed 为 -1 时不传，0 是有效种子，不向 H3 发送 seed |
| `style_type`、`style_weight` | 仅 image-01-live，漫画/元气/中世纪/水彩，权重 (0,1]；与插件风格预设分别生效 |
| `aigc_watermark` | 控制可见 AIGC 水印，不影响服务端隐式标识 |
| `request_timeout_seconds` | 实例独立等待时间，默认 600 秒，可设 600～1800 秒。使用这个实例自己的设置，不受其他实例或通用平台的超时上限影响 |
| `extra_parameters` | 未来扩展字段，不能覆盖模型、提示词、源图，也不能混传两套协议的已知字段 |

H3 原生最多 16 张参考图，工作台和公开 API 沿用插件通用的 **最多 8 张** 输入上限、单任务 40 MiB 输入预算；适配器不会静默丢掉多余图片。H3 源图宽高需在 128～8192，长短边比不超过 4:1；本插件接收 JPEG/PNG/WebP，不声称支持未安装解码器的 HEIC/HEIF。image-01 参考图仅 JPEG/PNG、小于 10 MB。H3 提示词原生上限 32000 字符，工作台/API 沿用通用 16000 字符上限；image-01 为 1500 字符。

[H3 图像编辑](https://platform.minimax.cn/docs/api-reference/image-generation-h3-edits)按整次请求检查 64 MiB 大小上限，图片编码也会占用空间。[H3 文生图](https://platform.minimax.cn/docs/api-reference/image-generation-h3-generations)和[image-01 文生图](https://platform.minimax.cn/docs/api-reference/image-generation-t2i)的参数不可混用。

MiniMax 无独立反向词字段；实例反向词默认关闭，开启后及风格反向模板的有效内容统一参与改写，再合并到正向提示词。所有实例独立保存密钥、模型和参数，兼容插件访问控制、审核、额度与任务查询。

HTTP 402 或业务码 1008 表示余额不足，1004/2049 表示鉴权问题，1026/1027 为内容审核拒绝；这些错误不会自动重画。只有明确未受理的限流或连接未建立才适用插件安全重试规则；超时、断流、结果解析和下载失败不重新提交生成。单批部分成功只返回成功图片并记录失败条目，不补画失败项。日志保留 HTTP 状态、业务码、请求编号和耗时，不记录密钥、完整 Base64 或带查询参数的图片 URL。

官方参考：[使用指南](https://platform.minimax.cn/docs/guides/image-generation)、[H3 文生图](https://platform.minimax.cn/docs/api-reference/image-generation-h3-generations)、[H3 图像编辑](https://platform.minimax.cn/docs/api-reference/image-generation-h3-edits)、[image-01 接口](https://platform.minimax.cn/docs/api-reference/image-generation-t2i)。

## Agnes AI

选择独立的 **Agnes AI** 平台，填写控制台创建的 API Key，基础 URL 默认是 `https://apihub.agnes-ai.com/v1`。预置 `agnes-image-2.5-flash`、`agnes-image-2.1-flash`、`agnes-image-2.0-flash`，按账号实际权限保留或从接口选择模型。

默认使用 `1024x1024` 和 Base64 响应。2.1 / 2.5 推荐使用 `1K`、`2K`、`3K`、`4K` 搭配宽高比，也兼容 `1024x768` 等旧像素尺寸写法，但服务端可能将其调整到支持的标准尺寸，不保证严格按填写的宽高输出。2.0 使用 `1024x1024`、`1024x768`、`768x1024` 等像素尺寸，不发送独立宽高比；各模型可通过尺寸覆盖独立指定。图生图保留全部参考图，文生图与图生图共用官方生成端点，自动将参考图和响应格式放入 `extra_body`；无需设置 OpenAI 兼容模式或编辑端点。

[Agnes 2.5](https://agnes-ai.com/en/docs/agnes-image-25-flash) 和 [2.1](https://agnes-ai.com/en/docs/agnes-image-21-flash) 使用像素尺寸时省略比例。[2.0](https://agnes-ai.com/en/docs/agnes-image-20-flash) 使用像素尺寸。多图编辑通过 `extra_body.image` 传入数组。

额外参数仅用于官方支持的扩展字段，不能覆盖模型、提示词、参考图、尺寸或响应格式。模型目录获取失败时检查地址、密钥及服务权限，页面不会把预置目录伪装为获取结果。[官方图像文档](https://www.agnes-ai.com/zh-Hans/docs/agnes-image-25-flash)。

## OpenAI 与兼容服务

### 准备条件

OpenAI 或兼容图片服务的账号、密钥和最终 API 地址。

### 必填字段

平台名称、API Key、服务地址、模型列表；通常地址以 `/v1` 结尾。

### 最小配置示例

```text
平台名称：图片主力
服务地址：https://api.openai.com/v1
模型：gpt-image-2.6-flare
兼容模式：auto
```

### 模型与图生图限制

Images API 的生成、编辑能力取决于模型。RinkoAI NAI 目前只支持文生图，不能通过兼容模式绕过图生图校验。模型必须由当前账号开通。

新实例使用 `gpt-image-2.6-flare`，默认单张 `1024x1024`。官方 [OpenAI 图片生成](https://developers.openai.com/api/reference/resources/images/methods/generate/)和[编辑](https://developers.openai.com/api/reference/resources/images/methods/edit/)接口允许 2.6 使用 `auto`，或指定 16 的整数倍宽高。长边最多 3840，宽高比介于 1:3 和 3:1，总像素 655360～8294400。2.5 和 2.6 的 Flare、Sunburst 另支持 `xhigh` 和 `max`。透明背景需用 PNG 或 WebP。

### 高级配置

`images_api` 使用图片生成/编辑端点；New API 标准聊天绘图选 `chat_completions`，源图通过 `messages[].content[].image_url` 传入。`rinkoai` 面向 RinkoAI NAI；旧 `novelai_images_api` 读取为其别名。`auto` 优先模型端点元信息，再按模型族选择。可调整尺寸、输出格式、背景、质量、模型尺寸覆盖及额外参数；以实际模型为准。

官方 GPT Image 在自动模式下直接走图片端点，多图编辑使用 `image[]`。兼容网关以[端点声明](https://docs.newapi.pro/en/docs/guide/feature-guide/admin/model)和实际协议为准。生成结果有损坏或请求受理状态未知时不会尝试其他端点重绘。

### 常见错误

404/不支持端点：先确认地址与模式；只有明确不支持端点的错误才尝试切换格式。鉴权、配额、审核、成功响应解析/下载失败不触发换格式重绘。图生图不能静默丢掉源图。

## Google Gemini

### 准备条件

可以调用图片模型的 Google API 账号；必要时配置该平台支持的兼容地址。

### 必填字段

平台名称、API Key、已开通的图片模型；服务地址按部署填写或保留默认。

### 最小配置示例

```text
平台名称：Gemini 图片
模型：gemini-3.1-flash-image
启用：是
```

### 模型与图生图限制

新实例提供 [`gemini-3.1-flash-image`](https://ai.google.dev/gemini-api/docs/models/gemini-3.1-flash-image) 和 [`gemini-3-pro-image`](https://ai.google.dev/gemini-api/docs/models/gemini-3-pro-image)。两者都可设置 1K、2K、4K，3.1 Flash 还支持 512，默认不强制比例或分辨率。Gemini 2.5 Flash 按最多 3 张参考图处理。超出插件单图上限的尺寸组合会在提交前提示。详见[Google 图片生成指南](https://ai.google.dev/gemini-api/docs/image-generation)。

### 高级配置

可配置输出尺寸、图片比例、提示词改写与额外生成参数。图生图使用真实图片与文本共同请求，不传未支持的 `number_of_images` 参数。

### 常见错误

模型不可用：核对账号和模型 ID。额外参数报错：删除当前 SDK/模型未声明的字段，不靠重绘掩盖参数错误。

## 智谱

### 准备条件

开通图片接口的智谱账号。

### 必填字段

平台名称、API Key、模型列表。

### 最小配置示例

```text
平台名称：智谱图片
模型：glm-image
启用：是
```

### 模型与图生图限制

当前接入[智谱图片生成接口](https://docs.bigmodel.cn/api-reference/模型-api/图像生成.md)，仅支持文生图。新实例默认 `glm-image`，单张 `1280x1280`。自定义宽高均为 32 的倍数，总像素不超过 4194304。CogView 宽高为 512～2048，须为 16 的倍数，总像素不超过 2097152。

### 高级配置

可设质量、尺寸、水印、用户标识与额外参数。请求核心字段为 `model`、`prompt`，不添加旧 `user` 或接口未声明的 `response_format`。没有独立反向字段时会把内容合并到提示词。

### 常见错误

图生图被拒绝是当前能力限制；不要用额外参数绕过。接口报未知参数时核对质量、尺寸和额外参数。

## 阿里百炼

### 准备条件

自己的百炼工作空间 API Key、端点及模型权限。

### 必填字段

平台名称、API Key、服务地址、模型列表；地址必须以 `/api/v1` 结尾。

### 最小配置示例

```text
平台名称：百炼图片
服务地址：https://dashscope.aliyuncs.com/api/v1
模型：qwen-image-3.0
```

### 模型与图生图限制

接入 Qwen Image、Z-Image、可灵图像和 Vidu 图像；不接入万象、创意工具、图像翻译与视频。Qwen 默认 Base64 输入；可灵/Vidu 编辑需要公网原图 URL，不能直接使用网页上传或联动 Base64。聊天适配器提供的原图 HTTP(S) URL 可以保留。Z-Image 的任务类型按模型注册表校验。

默认模型为 `qwen-image-3.0-pro` 和 `qwen-image-3.0`，均支持文生图和图生图。其他已接入的模型可按需添加。

[千问 2.1 / 3.0](https://help.aliyun.com/zh/model-studio/qwen-image-generation-and-editing-api-reference) 支持智能改写和思考设置。3.0 最多使用 3 张参考图，2.1 在插件内最多 8 张。2.1 没有独立反向提示词字段，3.0、[2.0 生成](https://help.aliyun.com/zh/model-studio/qwen-image-api)及[编辑](https://help.aliyun.com/zh/model-studio/qwen-image-edit-api)支持。[Z-Image Turbo](https://help.aliyun.com/zh/model-studio/z-image-api-reference) 仅单张文生图。

[可灵](https://help.aliyun.com/zh/model-studio/kling-image-generation-api-reference) V3 自动选择 1k，V4 自动选择 2k。V3 Omni 组图支持 2～9 张，V4 支持 2～10 张。[Vidu](https://help.aliyun.com/zh/model-studio/vidu-image-generation-api-reference) i2.5 最多输出 10 张，其他已接入型号单张。Q2 Fast 请按模型覆盖为支持的 1K 尺寸，如 `1024*1024`。

### 高级配置

可配置模型尺寸覆盖、Qwen 提示词扩写与思考、Z-Image/可灵/Vidu 参数及异步轮询间隔。可灵多图与比例、分辨率须符合模型。取得异步任务 ID 后，断线仅恢复原 ID 查询，不重新生成。

两个默认模型都使用平台的默认分辨率，新建平台为 `2048*2048`。可在「按模型覆盖分辨率」为单个模型设置尺寸，例如 `qwen-image-3.0=1328*1328`。

### 常见错误

地址错误：不要去掉工作空间要求的 `/api/v1`。缺原图 URL：改用具备该输入的聊天适配器或其他编辑模型。异步结果待确认：查询提供商原任务。

## 火山引擎方舟

### 准备条件

开通 Seedream 图片能力的账号与对应服务地址。

### 必填字段

平台名称、API Key、模型列表；地址按平台实际端点填写。

### 最小配置示例

```text
平台名称：方舟图片
服务地址：https://ark.cn-beijing.volces.com/api/v3
模型：doubao-seedream-5-0-flash-260915
```

### 模型与图生图限制

新实例提供 `doubao-seedream-5-0-flash-260915`、`doubao-seedream-5-0-pro-260628`、`doubao-seedream-4-0-260415` 和 `doubao-seedream-5-5-261028`。默认 2K、单图、URL、非流式。老实例如使用已下线的 5.0 Lite 或 4.5，请根据[官方型号表](https://docs.volcengine.com/docs/ark/image-generation-tutorial?lang=zh)和[旧型号下线公告](https://docs.volcengine.com/docs/ark/model-deprecation-notice?lang=en)更新配置。

### 高级配置

按[方舟图片生成接口](https://ark.volcengine.com/region:cn-beijing/docs/image-generation-api)设置。4.0 可生成组图，参考图和输出合计最多 15 张。5.0 Pro、Flash 和 5.5 使用单图模式，可指定 PNG 或 JPEG。5.0 透明编辑需要一张有透明通道的源图。5.5 支持透明文生图和多图透明编辑。拆分图层时只用一张 PNG 或 JPEG 并留空背景参数，插件含底图最多接收 16 张。旧版 Lite 的联网工具与插件的素材来源相互独立。

### 常见错误

模型/端点不可用：核对当前账号的上游 ID。参考图过多或输出数量超限：减少数量或换支持的模型，不静默截断。

## 硅基流动

### 准备条件

平台开放的图片模型权限及密钥。

### 必填字段

平台名称、API Key、模型列表。

### 最小配置示例

```text
平台名称：硅基图片
模型：Kwai-Kolors/Kolors
启用：是
```

### 模型与图生图限制

新实例默认提供 `Kwai-Kolors/Kolors` 和 `Qwen/Qwen-Image-Edit-2509`。Kolors 默认 `1024x1024`，20 步，支持单张参考图。Qwen Image Edit 仅图生图，基础版最多 1 张，2509 最多 3 张，编辑时不传 `image_size`。SenseNova 最多 4 张，需使用 `2048x2048` 等指定尺寸。Qwen Image 和 MOSS 只支持文生图。

### 高级配置

按照[硅基流动服务调整公告](https://docs.siliconflow.cn/docs/release-notes/overview)和[图片 API](https://docs.siliconflow.cn/docs/api/images-generations-post)，参考图通过 `images` 数组传入。旧的 `image`、`image2` 等字段不能再用扩展参数覆盖。`cfg` 和 `guidance_scale` 仅适用于原先支持的模型。

**启用AI 生成显式水印**（`watermark_enabled`）默认开启，沿用平台默认行为。关闭后，文生图和图生图请求均在 HTTP 请求头发送 `X-Enable-Watermark: 0`；开启时不发送该覆盖头。此参数不能通过请求体中的“额外参数”设置，也不改变平台的隐式水印。各硅基流动实例独立保存，保存平台后应用于新任务。

[官方图片 API 文档](https://docs.siliconflow.cn/docs/api/images-generations-post)要求仅在需要继续处理生成图时显式传 `0`，并由开发者为最终输出补充相应显式标识。此开关不提供图片后处理或标识补绘功能。

### 常见错误

模型不能编辑：请选择编辑模型。额外字段被拒绝：核对该模型的官方字段，避免使用已退役的输出参数。

## NovelAI / NovelAPI

### 准备条件

NovelAI 或 NovelAPI 兼容服务账号与可用端点。

### 必填字段

平台名称、API Key、服务地址、启用的模型。

### 最小配置示例

```text
平台名称：NAI 插画
模型：nai-diffusion-4-5-full
默认模式：anime
```

### 模型与图生图限制

模型使用与其他平台相同的可增删输入列表，预设和自定义模型统一放在一起。新建平台默认仅提供 **V5 Full / V5 Curated**，已有平台的模型配置保留。点击 **从预设添加模型** 可以搜索并勾选追加其他模型，也可点击 **添加一项** 直接输入 NovelAPI / 兼容服务的模型 ID；保存平台后生效。旧版 `custom_models` 会合并进 `models`，保留原有模型顺序、去除重复，保存时不再写出第二份列表。

截至 **2026-10-23**，预设包括 `nai-diffusion-5-full`、`nai-diffusion-5-curated`、`nai-diffusion-4-5-full`、`nai-diffusion-4-5-curated`、`nai-diffusion-4-full`、`nai-diffusion-4-curated-preview`、`nai-diffusion-3`、`nai-diffusion-furry-3`。V5 Full / Curated 是当前最新一代，实际模型权限以账号为准。[官方模型说明](https://docs.novelai.net/en/image/models/)。

这份目录是预设，不是在线查询结果；官方 [图片 API 文档](https://image.novelai.net/docs/openapi.json) 当前未公开绘图模型目录接口，其中 `/oa/v1/models` 是文本模型接口，不能当作图片模型列表。预设不需要填写密钥即可查看，也不会发起生图请求。

支持 V3、V4、V4.5、V5 与兼容网关；图生图仅一张源图。Background 要求 V4.5 或 V5，V3 的 Furry 需启用 `nai-diffusion-furry-3`。

新建实例默认 `832x1216`。[模型目录](https://docs.novelai.net/en/image/models/)只说明系列，[公开 API](https://image.novelai.net/docs/openapi.json)没有列出每个账号授权的模型 ID。请以账号实际可用的模型为准。按模型配置的尺寸同样用于[标准图生图](https://docs.novelai.net/en/image/controltools/)。

### 高级配置

可设默认模式、画师、正反向词、模型尺寸、采样器、步数、引导强度、种子、图生图强度。会话模式/画师与平台默认共同作用；全平台风格只套用模板，不切数据集。`{prompt}` 与 `{{tag}}` 含义不同，详见[风格占位符](usage.md#两个占位符是什么)。

[官方多角色说明](https://docs.novelai.net/en/image/multiplecharacters/)中，V4 和 V4.5 最多 6 个角色，V5 最多 22 个，V3 不支持独立角色提示词。正向和反向分别按角色槽位检查，空占位也占用名额。

V4、V4.5、V5 可在该实例扩展参数的 `v4_negative_prompt.caption.char_captions` 中保留多角色反向词。开启反向词时逐角色去重，并按英文改写设置处理；角色顺序、空占位和坐标均保留。关闭反向词时忽略这些角色内容。配置结构与错误处理见[手动编辑配置](manual-configuration.md#扩展参数的值类型)。

### 常见错误

尺寸无效：使用模型支持的正整数尺寸。鉴权失败不会通过更换尺寸重试。多张源图会提前拒绝。

## ComfyUI 本地工作流

### 准备条件

MaiBot 所在机器可访问的 ComfyUI；导出 **API 格式 JSON** 工作流，普通画布 JSON 不能运行。

### 必填字段

平台名称、启用 ComfyUI、ComfyUI 地址、工作流路径、实际提示词节点 ID；图生图另填源图节点。工作台按“连接与通用”“文生图工作流”“图生图工作流（可选）”“节点字段与采样”分组，节点 ID 使用单行输入；提示词模式只展示对应的节点设置，切换时保留其他模式的草稿。ComfyUI 默认停用，在工作台新增实例时会启用，也可通过卡片开关停用。

### 最小配置示例

```text
平台名称：本地插画
启用 ComfyUI：是
服务地址：http://127.0.0.1:8188
文生图工作流：data/workflows/t2i.json
提示词模式：single_prompt
提示词节点 ID：替换为实际工作流节点
```

保存后确认卡片开关已开启，并在创作页看到“本地插画/comfyui”；没有模型时先检查启用开关，再排查工作流配置。

### 模型与图生图限制

工作流决定文生图/图生图能力。当前仅向一个源图节点写入一张图片；不使用图生图时可不配置其工作流。`127.0.0.1` 指 MaiBot 所在机器。

[ComfyUI 本地接口](https://docs.comfy.org/development/comfyui-server/comms_routes)使用 `/upload/image` 上传源图，再向 `/prompt` 提交工作流。任务取得 ID 后只查询对应历史并读取结果。工作流输入不会被当作输出。

### 高级配置

工作流默认放在 **MaiBot 主程序根目录下的** `MaiBot\data\plugins\maimai-drawpic-plugin\workflows` 文件夹，目录不存在时自行创建。这里的 `MaiBot` 代表主程序根目录。

| 用途 | 默认文件位置 | 设置中填写 |
| --- | --- | --- |
| 文生图 | `MaiBot\data\plugins\maimai-drawpic-plugin\workflows\t2i.json` | `data/workflows/t2i.json` |
| 图生图 | `MaiBot\data\plugins\maimai-drawpic-plugin\workflows\i2i.json` | `data/workflows/i2i.json` |

配置中的 `data/` 前缀映射到插件标准数据目录 `MaiBot\data\plugins\maimai-drawpic-plugin`。例如，主程序安装在 `D:\Apps\MaiBot` 时，`data/workflows/t2i.json` 对应 `D:\Apps\MaiBot\data\plugins\maimai-drawpic-plugin\workflows\t2i.json`。

其他不以 `data/` 开头的相对路径仍以插件源码目录为基准；旧插件 data 绝对路径继续兼容映射，也支持显式绝对路径，如 `D:/ComfyUI/workflow.json` 或 Linux 下的 `/opt/comfy/workflow.json`。容器部署时使用 MaiBot 容器内可读的路径。

`positive_negative` 分别写正反向节点，两者不能填写同一 ID；`single_prompt` 写单一节点。标准文本输入名 `text`、LoadImage 输入名 `image`；填写实际接收文本、图片文件名或种子的节点，不覆盖 `[节点ID, 输出序号]` 形式的连线。API JSON 的每个节点必须包含 `class_type` 和 `inputs`。

种子为 `-1` 时每次随机，`0` 是有效固定种子，支持至 `18446744073709551615`，WebUI 使用精确十进制输入保存，避免浏览器数字精度损失。种子节点留空时只自动识别唯一的 `seed` 输入；RandomNoise 等节点使用 `noise_seed` 时，请修改种子字段名并填写节点 ID。

本地 API 使用 `POST /prompt` 提交、`GET /history/{prompt_id}` 查询以及 `GET /view` 下载；图生图先通过 `POST /upload/image` 上传到 `input`，保留服务端返回的文件名和子目录。轮询请求与短暂断线查询共同受通用请求超时限制；取得 `prompt_id` 后不再次排队。这里只接入自托管 ComfyUI API，不使用 Comfy Cloud 的 API Key 协议。[官方 API 路由](https://docs.comfy.org/development/comfyui-server/comms_routes) · [官方 API 工作流示例](https://github.com/Comfy-Org/ComfyUI/blob/master/script_examples/basic_api_example.py)

### 常见错误

找不到节点/字段：检查 API JSON 的节点 ID 和 inputs，不要填画布标题。HTTP 400 会显示服务端的节点 ID、节点类型及校验原因；运行失败保留异常原因与远端任务编号。连不上本地服务：检查所在机器、端口与网络。地址不能带账号、查询参数或片段。排队成功后查询断线只查询原 prompt_id，不重复排队。

相关文档：[使用指南](usage.md) · [缓存与迁移](configuration.md) · [开发者接入](integration.md) · [返回首页](../README.md)。
