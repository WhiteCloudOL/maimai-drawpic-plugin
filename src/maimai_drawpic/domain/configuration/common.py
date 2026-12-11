"""configuration/common.py 的强类型配置定义。"""

from maibot_sdk import Field, PluginConfigBase
from pydantic import field_validator
from typing import List

from .types import LLM_TASK_NAMES, AccessListMode, CommandReplyMode, ProxyScheme, QuotaPeriodMode
from .references import ReferenceConfig


class PluginSectionConfig(PluginConfigBase):
    """插件基础配置。"""

    __ui_label__ = "插件基础配置"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(
        default=True,
        description="是否启用插件",
        json_schema_extra={
            "label": "启用插件",
        },
    )
    config_version: str = Field(
        default="2.57.0",
        description="配置版本",
        json_schema_extra={
            "hint": "配置版本",
        },
    )

    image_cache_max_mb: int = Field(
        default=300,
        ge=1,
        le=102400,
        description="生成图片缓存总容量上限（MB），包含原图和 WebP 预览，超出后清理最旧任务的图片",
        json_schema_extra={
            "label": "图片缓存上限（MB）",
            "hint": "默认 300 MB。保存在插件临时目录，超限自动清理较旧图片，保留任务记录；正在保存的任务受保护。",
        },
    )
    log_max_mb: int = Field(
        default=10,
        ge=1,
        le=1024,
        description="插件日志总容量上限（MB），包含当前日志和轮转备份",
        json_schema_extra={
            "label": "日志上限（MB）",
            "hint": "默认 10 MB，包含所有轮转备份；超限自动淘汰最旧日志。",
        },
    )
    upload_cache_max_mb: int = Field(
        default=256,
        ge=40,
        le=102400,
        description="上传图片及图生图输入文件的合计容量上限（MB）",
        json_schema_extra={
            "label": "上传缓存上限（MB）",
            "hint": "默认 256 MB，至少 40 MB；同时保留 24 小时与 100 个文件限制，超限清理最旧上传。",
        },
    )


class GeneralConfig(PluginConfigBase):
    """通用配置。"""

    references: ReferenceConfig = Field(default_factory=ReferenceConfig, description="自我参考与素材来源", json_schema_extra={"label": "参考素材"})

    __ui_label__ = "通用配置"
    __ui_order__ = 1

    integration_api_enabled: bool = Field(
        default=True,
        description="是否允许其他插件调用公开联动 API",
        json_schema_extra={
            "label": "插件联动 API",
            "hint": "默认开启。关闭后拒绝其他插件调用所有公开绘图 API；工作台、聊天命令和 AI 工具仍可使用。已受理任务继续执行。",
            "order": -1,
        },
    )
    group_access_mode: AccessListMode = Field(
        default="blacklist",
        description="群聊访问规则：黑名单拒绝列表中的群聊，白名单仅允许列表中的群聊",
        json_schema_extra={
            "label": "群聊名单模式",
            "hint": "默认黑名单，空列表允许所有群聊；白名单空列表禁止所有群聊。管理员同样受此规则限制。",
            "order": 0,
        },
    )
    group_access_ids: List[str] = Field(
        default=[], max_length=2000,
        description="群聊访问名单，填写群号或 QQ 官方群 OpenID",
        json_schema_extra={
            "label": "群聊名单",
            "hint": "每项填写一个群号；QQ 官方适配器填写群 OpenID。无需填写 stream_id 或会话哈希，不填写群内成员 QQ 号。",
            "order": 1,
        },
    )
    private_access_mode: AccessListMode = Field(
        default="blacklist",
        description="私聊访问规则：黑名单拒绝列表中的用户，白名单仅允许列表中的用户",
        json_schema_extra={
            "label": "私聊名单模式",
            "hint": "默认黑名单，空列表允许所有私聊；白名单空列表禁止所有私聊。只影响私聊，不限制该用户在群聊中使用。",
            "order": 2,
        },
    )
    private_access_ids: List[str] = Field(
        default=[], max_length=2000,
        description="私聊访问名单，填写 QQ 号或 QQ 官方用户 OpenID",
        json_schema_extra={
            "label": "私聊名单",
            "hint": "每项填写一个 QQ 号；QQ 官方适配器填写用户 OpenID。无需填写 stream_id 或会话哈希，OpenID 按原样匹配。",
            "order": 3,
        },
    )

    @field_validator("group_access_ids", "private_access_ids")
    @classmethod
    def normalize_access_ids(cls, values: List[str]) -> List[str]:
        result: List[str] = []
        for value in values:
            identifier = value.strip()
            if not identifier or len(identifier) > 200 or any(char.isspace() for char in identifier):
                raise ValueError("名单项应为 1～200 个字符的群号、QQ 号或 OpenID，不能包含空白字符")
            if identifier not in result:
                result.append(identifier)
        return result

    default_model: str = Field(
        default="",
        description="留空自动选择已启用平台的可用模型，也可以指定一个平台实例的模型",
        json_schema_extra={
            "label": "默认首选模型",
            "hint": "留空自动选择已启用平台的可用模型，也可以指定一个平台实例的模型",
            "order": 0,
        },
    )
    fallback_model: str = Field(
        default="",
        description="生图备选模型名称。首选模型调用失败或未返回图片时，后台任务会自动尝试该模型；留空表示不启用",
        json_schema_extra={
            "label": "生图备选模型",
            "hint": "首选模型调用失败或未返回图片时自动尝试；需填写已在下方任一平台模型列表中配置的模型名，留空表示不启用",
            "order": 1,
            "hidden": True,
        },
    )
    fallback_models: List[str] = Field(
        default=[],
        max_length=20,
        description="生图备选模型列表，按顺序尝试；旧单个备选模型自动迁入此列表",
        json_schema_extra={
            "label": "生图备选模型",
            "hint": "按需添加并通过上移、下移调整优先级。每个模型的重试次数用尽后再切换到下一个；留空表示不启用备选模型。",
            "order": 1,
        },
    )
    request_retry_count: int = Field(
        default=1,
        ge=0,
        le=5,
        description="同一模型发生明确可安全重试的失败时额外重试的次数；审核拒绝、结果处理失败和受理状态不确定均不重绘",
        json_schema_extra={
            "label": "最多重试次数",
            "hint": "默认额外重试 1 次，可选 0～5 次。仅限连接未建立、明确限流等可安全重试的失败；审核拒绝、结果下载失败或远端状态不确定时停止，不自动重绘。",
            "order": 1.5,
        },
    )
    request_timeout_seconds: int = Field(
        default=150,
        description="单次图片请求超时时间（秒），用于后台图片任务",
        json_schema_extra={
            "label": "图片请求超时",
            "hint": "单次图片请求超时时间（秒），建议设置为 120 到 300",
            "order": 2,
        },
    )
    prompt_rewrite_model: str = Field(
        default="task:replyer", min_length=1, max_length=206,
        description="提示词英文改写使用的 MaiBot 任务组或具体模型",
        json_schema_extra={
            "label": "改写模型",
            "hint": "默认使用 replyer。可选任务组，或填写 MaiBot 中配置的具体模型名称。",
            "order": 2.1,
        },
    )
    prompt_rewrite_timeout_seconds: int = Field(
        default=60, ge=5, le=600, strict=True,
        description="单次提示词英文改写等待时间（秒）",
        json_schema_extra={
            "label": "改写超时（秒）",
            "hint": "默认 60 秒，可设 5～600 秒。每次改写独立计时。",
            "order": 2.2,
        },
    )
    prompt_rewrite_max_tokens: int = Field(
        default=1024, ge=128, le=16384, strict=True,
        description="单次提示词英文改写的输出 token 上限",
        json_schema_extra={
            "label": "改写输出上限（tokens）",
            "hint": "默认 1024，可设 128～16384。思考模型的结果被截断时可调高。",
            "order": 2.3,
        },
    )
    skip_image_url_ip_check: bool = Field(
        default=False,
        description="忽略提供商返回图片地址的 IP 范围与内网同源限制",
        json_schema_extra={
            "label": "忽略图片地址 IP 校验",
            "hint": "默认关闭。开启后允许下载内网或特殊 DNS 图床，仅用于可信服务；仍检查 HTTP(S) 格式和每次跳转。实际走代理的域名始终由代理解析。",
            "order": 2.5,
        },
    )
    command_reply_mode: CommandReplyMode = Field(
        default="图片",
        description="聊天命令返回形式，可选择图片或文本",
        json_schema_extra={
            "label": "命令返回形式",
            "hint": "图片=使用粉色图片模板回复命令；文本=直接发送纯文本回复",
            "options": ["图片", "文本"],
            "order": 3,
        },
    )
    sync_generated_images_to_history: bool = Field(
        default=False,
        description="成功投递生成图片后，通过 Host 同步到当前会话的 MaiSaka 历史",
        json_schema_extra={
            "label": "生成图片同步到会话历史",
            "hint": "默认关闭。开启后视觉 Planner 可查看已发送的生成图，文本 Planner 使用图片描述，可能增加视觉上下文和后台识图开销。仅生成不投递的任务与命令回复卡片不受影响。",
            "order": 3.25,
        },
    )
    failure_reason_enabled: bool = Field(
        default=True,
        description="是否主动向会话发送非命令绘图的失败状态和简要原因。关闭后报错记入日志，不发送失败通知；聊天命令始终即时通知",
        json_schema_extra={
            "label": "失败通知附带原因",
            "hint": "关闭时不向聊天发送工具绘图的报错，错误保留在日志；开启时发送简短原因。聊天命令的错误始终即时通知。",
            "order": 3.5,
        },
    )
    permission_enabled: bool = Field(
        default=True,
        description="是否启用权限管理。启用后，仅插件管理员可设置首选模型、切换兼容模式、NAI mode 或画师标签，以及修改用户次数",
        json_schema_extra={
            "label": "启用权限管理",
            "hint": "启用后，首选模型设置、兼容模式、NAI mode、NAI 画师标签和次数管理命令仅允许插件管理员使用",
            "order": 4,
        },
    )
    admin_user_ids: list[str] = Field(
        default=[],
        description="插件管理员用户 ID 列表，支持 OneBot QQ 号和 QQ 官方用户 OpenID",
        json_schema_extra={
            "label": "插件管理员列表",
            "hint": "填写允许管理模型、兼容模式和用户次数的用户 ID；OneBot 填 QQ 号，QQ 官方适配器填用户 OpenID",
            "order": 5,
        },
    )
    group_quota_enabled: bool = Field(
        default=True,
        description="是否启用群聊绘图次数管理。管理员不受次数限制",
        json_schema_extra={
            "label": "启用群聊次数管理",
            "hint": "启用后，群聊每次绘图会消耗该群剩余次数；管理员不受限制",
            "order": 6,
        },
    )
    group_quota_period: QuotaPeriodMode = Field(
        default="daily",
        description="群聊次数重置周期：daily / weekly / monthly / once",
        json_schema_extra={
            "label": "群聊次数周期",
            "hint": "daily=每日，weekly=每周，monthly=每月，once=一次性不自动重置",
            "order": 7,
        },
    )
    group_default_quota: int = Field(
        default=5,
        description="群聊在当前周期内默认可用绘图次数。",
        json_schema_extra={
            "label": "群聊默认可用次数",
            "hint": "群聊在所选周期内默认可用的绘图次数",
            "order": 8,
        },
    )
    private_quota_enabled: bool = Field(
        default=True,
        description="是否启用私聊绘图次数管理。管理员不受次数限制",
        json_schema_extra={
            "label": "启用私聊次数管理",
            "hint": "启用后，私聊每次绘图会消耗该用户剩余次数；管理员不受限制",
            "order": 9,
        },
    )
    private_quota_period: QuotaPeriodMode = Field(
        default="daily",
        description="私聊次数重置周期：daily / weekly / monthly / once",
        json_schema_extra={
            "label": "私聊次数周期",
            "hint": "daily=每日，weekly=每周，monthly=每月，once=一次性不自动重置",
            "order": 10,
        },
    )
    private_default_quota: int = Field(
        default=5,
        description="私聊用户在当前周期内默认可用绘图次数。",
        json_schema_extra={
            "label": "私聊默认可用次数",
            "hint": "私聊用户在所选周期内默认可用的绘图次数",
            "order": 11,
        },
    )
    image_edit_unsupported_models: list[str] = Field(
        default=[],
        description="人工标记为仅支持文生图的模型名列表。命中后图生图任务会提前拒绝",
        json_schema_extra={
            "label": "仅支持文生图模型（可选）",
            "hint": "每行一个模型名。人工结果优先于自动识别，命中后不会创建后台图生图任务",
            "order": 12,
        },
    )
    text_to_image_unsupported_models: list[str] = Field(
        default=[],
        description="人工标记为仅支持图生图的模型名列表。命中后文生图任务会提前拒绝",
        json_schema_extra={
            "label": "仅支持图生图模型（可选）",
            "hint": "每行一个模型名。人工结果优先于自动识别，命中后不会创建后台文生图任务",
            "order": 12.5,
        },
    )
    prompt_review_enabled: bool = Field(
        default=False,
        description="是否启用提示词审核。启用后使用所选宿主模型任务审核",
        json_schema_extra={
            "label": "启用提示词审核",
            "hint": "启用后，文生图和图生图的提示词会先交给所选模型审核，通过后才提交生图",
            "order": 13,
        },
    )
    prompt_review_model: str = Field(
        default="vlm", min_length=1, max_length=206,
        description="提示词审核使用的 MaiBot 任务组或具体模型",
        json_schema_extra={
            "label": "提示词审核模型",
            "hint": "默认使用 vlm。可选任务组，或填写 MaiBot 中配置的具体模型名称。",
            "order": 13.1,
        },
    )
    prompt_review_timeout_seconds: int = Field(
        default=60, ge=5, le=600,
        description="提示词审核最长等待时间（秒）",
        json_schema_extra={
            "label": "提示词审核等待时间（秒）",
            "hint": "单次默认 60 秒，可设 5～600 秒，重试另计；审核提前完成即继续，失败不会绕过审核。",
            "order": 13.2,
        },
    )
    prompt_review_retry_count: int = Field(
        default=2, ge=0, le=5,
        description="提示词审核失败后额外重试的次数",
        json_schema_extra={
            "label": "提示词审核重试次数",
            "hint": "默认额外重试 2 次，最多调用 3 次；可设 0～5 次，0 表示关闭。明确拒绝和取消不重试。",
            "order": 13.3,
        },
    )
    prompt_review_max_tokens: int = Field(
        default=512, ge=128, le=16384, strict=True,
        description="单次提示词审核的输出 token 上限",
        json_schema_extra={
            "label": "提示词审核输出上限（tokens）",
            "hint": "默认 512，可设 128～16384。思考模型的结果被截断时可调高。",
            "order": 13.4,
        },
    )
    prompt_review_prompt: str = Field(
        default=(
            "你是绘图提示词审核器。请判断下面的绘图提示词是否适合继续交给绘图模型生成。\n"
            "审核要求：\n"
            "1. 如果提示词涉及明显违法、暴力犯罪、血腥猎奇、未成年人色情、仇恨歧视、现实人物色情深度伪造等高风险内容，必须拒绝。\n"
            "2. 如果提示词内容普通、安全、可接受，则允许通过。\n"
            "3. 你的回复必须严格使用以下格式，不要输出多余内容：\n"
            "结论：PASS 或 REJECT\n"
            "原因：一句简短中文说明\n"
            "\n"
            "待审核提示词：\n"
            "{user_prompt}\n"
        ),
        description="提示词审核模板，支持 {user_prompt} 占位符",
        json_schema_extra={
            "label": "提示词审核模板",
            "hint": "支持 {user_prompt} 占位符；建议要求模型只返回 PASS 或 REJECT 及简短原因",
            "x-widget": "textarea",
            "rows": 8,
            "order": 14,
        },
    )
    image_review_enabled: bool = Field(
        default=False,
        description="是否启用生成图片审核。启用后使用所选宿主模型任务审核",
        json_schema_extra={
            "label": "启用生成图片审核",
            "hint": "启用后，生成完成的图片会先交给所选模型审核，通过后才发送",
            "order": 15,
        },
    )
    image_review_model: str = Field(
        default="vlm", min_length=1, max_length=206,
        description="生成图片审核使用的 MaiBot 任务组或具体模型",
        json_schema_extra={
            "label": "图片审核模型",
            "hint": "默认使用 vlm。可选任务组或指定模型，实际使用的模型必须支持图片输入。",
            "order": 15.1,
        },
    )
    image_review_timeout_seconds: int = Field(
        default=60, ge=5, le=600,
        description="每张生成图片审核的最长等待时间（秒）",
        json_schema_extra={
            "label": "图片审核等待时间（秒）",
            "hint": "每张图片单次默认 60 秒，可设 5～600 秒，重试另计；与生图及提示词审核分别设置。失败不发送、不重绘。",
            "order": 15.2,
        },
    )
    image_review_retry_count: int = Field(
        default=2, ge=0, le=5,
        description="每张图片审核失败后额外重试的次数",
        json_schema_extra={
            "label": "图片审核重试次数",
            "hint": "默认额外重试 2 次，最多调用 3 次；可设 0～5 次，0 表示关闭。只重试同一图片的审核，明确拒绝和取消不重试。",
            "order": 15.3,
        },
    )
    image_review_max_tokens: int = Field(
        default=512, ge=128, le=16384, strict=True,
        description="每张图片单次审核的输出 token 上限",
        json_schema_extra={
            "label": "图片审核输出上限（tokens）",
            "hint": "默认 512，可设 128～16384。思考模型的结果被截断时可调高。",
            "order": 15.4,
        },
    )
    image_review_prompt: str = Field(
        default=(
            "你是绘图结果审核器。请审核这张图片是否适合直接发送给普通聊天场景。\n"
            "审核要求：\n"
            "1. 如果图片包含明显违法、暴力犯罪、血腥猎奇、未成年人色情、仇恨歧视、现实人物色情深度伪造等高风险内容，必须拒绝。\n"
            "2. 如果图片内容普通、安全、可接受，则允许通过。\n"
            "3. 结合本次生成提示词一起判断。\n"
            "4. 你的回复必须严格使用以下格式，不要输出多余内容：\n"
            "结论：PASS 或 REJECT\n"
            "原因：一句简短中文说明\n"
            "\n"
            "本次生成提示词：\n"
            "{user_prompt}\n"
        ),
        description="生成图片审核模板，支持 {user_prompt} 占位符",
        json_schema_extra={
            "label": "生成图片审核模板",
            "hint": "支持 {user_prompt} 占位符；建议要求模型只返回 PASS 或 REJECT 及简短原因",
            "x-widget": "textarea",
            "rows": 8,
            "order": 16,
        },
    )


    @field_validator("prompt_rewrite_model", "prompt_review_model", "image_review_model")
    @classmethod
    def normalize_llm_model(cls, value: str) -> str:
        value = value.strip()
        if not value or value == "model:":
            raise ValueError("模型名称不能为空")
        if value in ("replyer", "planner"):
            return f"task:{value}"
        if value.startswith("task:") and value.removeprefix("task:") not in LLM_TASK_NAMES:
            raise ValueError("模型任务组必须为 planner、replyer 或 vlm")
        return value


class ProxyConfig(PluginConfigBase):
    """图片提供商的全局代理配置。"""

    __ui_label__ = "网络代理"
    __ui_order__ = 3

    enabled: bool = Field(
        default=False,
        description="是否为图片提供商启用全局 HTTP 代理。",
        json_schema_extra={
            "label": "启用全局代理",
            "hint": "开启后，除已配置绕过的国内提供商外，所有图片请求都会使用代理",
            "order": 0,
        },
    )
    use_system_proxy: bool = Field(
        default=True,
        description="是否读取系统环境变量中的 HTTP/HTTPS 代理。",
        json_schema_extra={
            "label": "使用系统代理",
            "hint": "开启后读取 HTTP_PROXY、HTTPS_PROXY 和 NO_PROXY；关闭后使用下方手动代理地址",
            "order": 1,
        },
    )
    scheme: ProxyScheme = Field(
        default="http",
        description="手动代理使用的协议。",
        json_schema_extra={
            "label": "手动代理协议",
            "hint": "仅支持 HTTP 或 HTTPS 代理；使用系统代理时忽略",
            "options": ["http", "https"],
            "order": 2,
        },
    )
    host: str = Field(
        default="127.0.0.1",
        description="手动代理 Host。",
        json_schema_extra={
            "label": "手动代理 Host",
            "hint": "例如 127.0.0.1、localhost 或代理服务器域名；使用系统代理时忽略",
            "order": 3,
        },
    )
    port: int = Field(
        default=7890,
        ge=1,
        le=65535,
        description="手动代理端口。",
        json_schema_extra={
            "label": "手动代理端口",
            "hint": "例如 7890；使用系统代理时忽略",
            "order": 4,
        },
    )
    username: str = Field(
        default="",
        description="手动代理认证用户名。",
        json_schema_extra={
            "label": "代理用户名",
            "hint": "代理无需认证时留空；使用系统代理时忽略",
            "order": 5,
        },
    )
    password: str = Field(
        default="",
        description="手动代理认证密码。",
        json_schema_extra={
            "label": "代理密码",
            "hint": "代理无需认证时留空；使用系统代理时忽略",
            "input_type": "password",
            "order": 6,
        },
    )
    bypass_china_providers: bool = Field(
        default=True,
        description="是否让阿里云、火山引擎和硅基流动绕过全局代理。",
        json_schema_extra={
            "label": "国内提供商绕过代理",
            "hint": "开启后，阿里云、火山引擎、硅基流动直连；其他提供商仍按全局代理设置请求",
            "order": 7,
        },
    )
