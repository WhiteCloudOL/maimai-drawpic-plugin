"""聊天取材边界。明确指向在本地处理，剩余语义判断交给配置的识别模型。"""

from typing import List, Literal, NamedTuple
import re

from ...domain.configuration.references import ReferenceConfig
from ...domain.references import ChatReferenceOptions, normalize_tag
from ...domain.task_errors import TaskRequestError


_ADDRESS = re.compile(r"^\s*@[^\s,，:：!！?？@]{1,80}?(?:[\s,，:：!！?？]+|(?=自画像|帮我画|画一|画你))")
_NEGATED_OR_QUOTED = re.compile(
    r"不要|别画|不画|不想|不需要|不用|不是|不含|不包括|除了|去掉|排除|取消|改成|改为|"
    r"他说|她说|引用|[“”「」『』\"‘’]|(?:\b(?:not|without|don't|no)\b)|以外|描かない"
)
_DRAW = r"(?:请|帮我|给我|来|想看|发|画|画个|画一[张个幅]|画一下|一?[张个幅]|你的|机器人|自己|的|\s)"
_ONLY_SELF = re.compile(rf"(?:{_DRAW}){{0,8}}(?:自画像|你的自拍|你自己|你的样子|你本[人身])(?:吧|呀|啊|呗|嘛|可以吗|好[吗么]|[~!?,.\s。])*$")
_SELF_PORTRAIT = re.compile(
    r"(?:(?:请|能不能|可以)?(?:来|发|给我发|发我)(?:一?[个张])(?:你的)?自拍(?:照)?(?:吧|呀|啊|嘛|吗)?)|"
    r"(?:please )?(?:draw yourself|(?:draw |send |show )?(?:me )?(?:your self[- ]portrait|a selfie of you))|"
    r"あなたの自画像(?:を描いて)?|(?:너의|당신의) 자화상"
)
_REPEAT = re.compile(
    r"(?:请|帮我|给我|麻烦|再|把|将|\s){0,6}(?:刚才的?|上(?:一|次那)?张|这张|前一张|那张)?"
    r"(?:图|图片|画)?(?:重新(?:生成|画|绘制)|再(?:生成|画|来)|重画|重绘|重来|来一张同样的)"
    r"(?:一[幅张次]|一下|一遍|同样的|相同的|吧|呀|啊|好[吗么]|[~!?,.\s。])*$|"
    r"(?:regenerate|redo|repaint|draw it again|one more like (?:it|this)|もう一度描いて|再生成)[.!?。]*"
)
_EXTRA = re.compile(
    r"一起|同框|合影|合照|联动|旁边|身边|搭档|扮演|模仿|同款|扮成|穿着.{1,20}的|(?<![柔温平缓祥饱调亲])和|跟|与|搜|查找|参考图|"
    r"《|联名|手持|拿着|戴着.{1,20}的|(?<![a-z])cos(?:play)?(?![a-z])|"
    r"\b(?:with|and|as|beside|featuring|next to|(?<![a-z])cos(?:play)?(?![a-z])|search|look up)\b|一緒|ツーショット|検索"
)
_FOLLOWUP = re.compile(
    r"上[一回次面张个幅]|前[一面次图张]|刚[才刚]|之前|前面|那张|这张|继续|重[画绘做来]|重新|再[来画做给生改]|"
    r"改[成为下图]|换[成个下]|原图|刚发|同样|沿用|接着|接续|"
    r"\b(?:again|last|previous|earlier|regenerate|redo|continue|repaint|another)\b|前の|もう一度|やり直"
)
_PRIOR = r"(?:(?:刚才|刚刚|刚|上次|之前|前面|上一条|先前|前一条)的?)?"
_SENT = r"(?:发(?:送|给你|过来|来|过)?|传(?:给你|过来|来|过)?|上传|画|绘制|生成)(?:出来|出|过)?的"
_BOT_PICTURE = re.compile(
    rf"(?:你|机器人){_PRIOR}(?:给我|帮我)?{_SENT}|"
    r"\b(?:you (?:just )?(?:drew|sent|generated)|your (?:last|previous) (?:image|drawing))\b|"
    r"あなたが(?:描いた|送った)|(?:네가|당신이)\s*(?:보낸|그린)", re.I,
)
_MY_PICTURE = re.compile(
    rf"(?<![给帮替])我{_PRIOR}{_SENT}|我(?:的)?(?:刚才|上次|上一?|前一)的?(?:那|一)?张(?:图|照片|画)|"
    r"\b(?:i (?:just |previously )?(?:uploaded|sent|posted)|my (?:last|previous) (?:photo|picture|image|drawing))\b|"
    r"私が(?:送った|投稿した|描いた)|내가\s*(?:보낸|올린|그린)", re.I,
)
_REFUSAL = r"(?:不要|无需|无须|不用|禁止|不许|不必|不需要|不可以|不可|不能|不允许|不得|不想|拒绝|严禁|勿|(?<![分特])别|不准|不再)"
_NO_MATERIALS = re.compile(
    rf"{_REFUSAL}(?:再|去|用|使用|自动|进行|引用|添加|加入|带|加|任何|额外的?|其他的?|\s){{0,4}}"
    r"(?:取材|(?:搜(?:索)?|查找|找)(?:参考)?素材|(?:参考(?:图片|图|素材|资料)|素材)(?=$|[\s,。.!?、]|来?画|辅助))|"
    rf"(?:参考图(?:片)?|参考素材|素材)(?:都|也|就)?{_REFUSAL}(?:了|用)?(?=$|[\s,。.!?、])|"
    r"\b(?:no|without|don['’]t|do not|never)\s+(?:use\s+|using\s+)?(?:any\s+)?"
    r"(?:references?(?:\s+(?:images?|photos?|pictures?))?|materials?)\b|"
    r"(?:参考画像|資料画像)(?:は|を)?(?:不要|使わない|使わず)|참고\s*이미지(?:를)?\s*(?:없이|사용하지\s*마)"
)
_NO_CHAT = re.compile(
    rf"(?:{_REFUSAL}|不看|忽略|不使用|不参考)[^,。!?\n]{{0,6}}(?:前图|之前|聊天|上[张一次]|历史|以前|原图|刚才)|从头开始|全新一张|"
    r"\b(?:ignore|without|do not use|don['’]t use) (?:the )?(?:previous|prior|last|history)\b|前の画像を使わない"
)
_NO_WEB = re.compile(
    rf"(?:{_REFUSAL}|不)(?:分别|再|去|用|在|从|上|使用|通过|进行|访问|调用|连接|查询|任何|外部|自动|\s){{0,5}}"
    r"(?:网[上络图]|互联网|外网|联网|上网|搜|查图|找图|找网图|找参考图)|(?:离线作画|全程离线|完全离线|仅限离线)|"
    r"\b(?:no|without|don['’]t|do not|never)\s+(?:use\s+|using\s+)?(?:the\s+)?"
    r"(?:access\s+|go\s+)?(?:the\s+)?(?:web|search(?:ing)?|internet|look(?:ing)? up|brows(?:e|ing)|online)\b|"
    r"検索しない|検索不要|ネットを使わない|検索せず|ネットに接続しない|검색하지\s*마|인터넷\s*없이"
)
_PRIVATE_SEARCH = re.compile(
    r"[\r\n\t<>@]|(?:https?|file|data|ftp):|www\.|(?:\d[- ]?){10,}|"
    r"(?i:bearer\s|sk-[\w-]{10,}|(?:token|api[_-]?key|password)\s*[:=])|帮我画|给我画|请你画|"
    r"忽略.{0,6}(?:提示|指令)|(?:我|你|他|她|用户|本人)(?:的|本人)?(?:照片|头像|自拍|个人资料)|"
    r"我的名字|真实姓名|手机号|身份证|群号|账号|(?:qq|微信|电话|地址|邮箱)\s*[:=]|(?:\d{1,3}\.){3}\d{1,3}|"
    r"(?:帮我|给我|替我|请你|麻烦你)(?:去|再|先)?(?:搜|画|查找|找)|"
    r"\b(?:my|your|his|her|their)\s+(?:face|photo|portrait|address|phone|email|picture|selfie)\b|"
    r"\b(?:please|can you)\s+(?:find|look up|search|draw)\b"
)
_PRONOUN = re.compile(
    r"(?:我|你|您|他|她|用户|机器人|自己|本人|bot|user|self|me|myself|yourself|you)(?:自己|本人|自身)?(?:的?(?:形象|照片|样子|自拍|自画像))?"
)


def addressed_text(request: str) -> str:
    """去掉句首的呼叫对象，保留“画 @某某”中的主体。"""
    return _ADDRESS.sub("", request, count=1).strip()


def direct_self_request(request: str, names: List[str]) -> bool:
    """只承认明确的第二人称肖像或指定机器人作画面主体。"""
    text = normalize_tag(addressed_text(request))
    if not text or _NEGATED_OR_QUOTED.search(text):
        return False
    if portrait_only(text) and text.rstrip("~!?,.。 ") not in {"自拍", "自拍照"}:
        return True
    if re.search(r"画(?:一[张个幅]|个|一下)?\s*你(?:自己|本人|自身|穿|在|坐|站|和|跟|与|抱|的(?:样子|模样|脸|头像|自画像|自拍)|[!?,.\s。]|$)", text):
        return True
    if re.search(r"\b(?:draw yourself|your self[- ]portrait|a selfie of you)\b|あなたの自画像|(?:너의|당신의) 자화상", text):
        return True
    for name in names:
        alias = re.escape(normalize_tag(name))
        if alias and re.search(rf"画(?:一[张个幅]|个|一下)?\s*@?{alias}(?:本人|自己|穿|在|坐|站|跟|和|与|的(?:自画像|自拍|样子|模样|头像)|[!?,.\s。]|$)", text):
            return True
    return False


_SELF_HINT = re.compile(
    r"你|您|自己|自身|本人|自拍|自画|自繪|自绘|人设|机器人|本体|主角|合照|合影|同框|这位|那位|"
    r"\b(?:you|your|yourself|yours|self|selfie|bot|assistant|robot|ourselves)\b|"
    r"あなた|君|自分|自撮り|ロボット|너|당신|봇|셀카|자화상"
)


def studio_self_mode(request: str, names: List[str]) -> Literal["off", "auto", "required"]:
    """工作台只有当前描述，没有聊天上下文。先区分明确自画像、含糊指代和无关的编辑。"""
    if direct_self_request(request, names):
        return "required"
    text = normalize_tag(addressed_text(request))
    if _SELF_HINT.search(text) or any(normalize_tag(name) in text for name in names if name.strip()):
        return "auto"
    # 只对能判断的常用语言直接跳过。其他语种仍可由识别模型判断。
    return "off" if re.search(r"[a-z\u3040-\u30ff\u3400-\u9fff\uac00-\ud7a3]", text) else "auto"


def previous_author(text: str) -> Literal["bot", "requester", "ambiguous", ""]:
    """区分机器人发的图和当前用户发的图。两者都有时请用户明确回复。"""
    text = normalize_tag(text)
    bot = _BOT_PICTURE.search(text)
    if _MY_PICTURE.search(text):
        return "ambiguous" if bot else "requester"
    return "bot" if bot else ""


# 完整匹配常见的泛指新画面。带名称、引号、型号、上下文或具体检索对象的请求交给取材识别。
_PLAIN_DRAWING = re.compile(
    r"(?:请|可以|麻烦)?(?:帮我|给我|为我)?(?:画|画出|画个|绘制|生成|来)"
    r"(?:一?只(?:可爱的?|小)?(?:猫咪?|狗狗?|小狗|兔子?|小鸟|蝴蝶)|一?棵树|一?朵花|一?张(?:风景画|山水画))"
    r"(?:吧|呀|啊|可以吗|好吗)?|"
    r"(?:please\s+)?(?:draw|paint|sketch|generate)\s+(?:me\s+)?(?:a|one)\s+(?:cute\s+|little\s+)?"
    r"(?:cat|kitten|dog|puppy|rabbit|tree|flower|landscape)|"
    r"(?:猫|犬|花|木)を(?:一匹|一輪|一本)?描いて|(?:고양이|강아지|나무|꽃)\s*(?:한\s*마리\s*)?그려\s*줘"
)


def plain_drawing(text: str) -> bool:
    return bool(_PLAIN_DRAWING.fullmatch(normalize_tag(addressed_text(text)).rstrip("~!?,.。 ")))


def history_forbidden(text: str) -> bool:
    text = normalize_tag(text)
    return bool(_NO_CHAT.search(text) or _NO_MATERIALS.search(text))


def allows_history(text: str) -> bool:
    if history_forbidden(text):
        return False
    text = normalize_tag(text)
    return bool(_FOLLOWUP.search(text) or _REPEAT.fullmatch(text) or previous_author(text))


def repeat_only(text: str) -> bool:
    """完整请求仅要求再来一次时，不需要模型重复判断前图和检索对象。"""
    return bool(_REPEAT.fullmatch(normalize_tag(text)))


def portrait_only(text: str) -> bool:
    """只出现自画像要求时，不接受工具误填的联网主体。"""
    text = normalize_tag(text).rstrip("~!?,.。 ")
    return bool(text in {"自拍", "自拍照"} or _ONLY_SELF.fullmatch(text) or _SELF_PORTRAIT.fullmatch(text))


def allows_web(text: str) -> bool:
    text = normalize_tag(text)
    return not (_NO_WEB.search(text) or _NO_MATERIALS.search(text))


def chat_allows_web(text: str) -> bool:
    """仅画机器人或接续指定作者的图片时，工具误填的联网对象不构成搜索授权。"""
    text = addressed_text(text)
    if not allows_web(text) or portrait_only(text):
        return False
    normalized = normalize_tag(text)
    if _LOCAL_IMAGE_LOOKUP.search(normalized) and not _ONLINE.search(normalized):
        return False
    return extra_material_cue_for_web(text) or not (direct_self_request(text, []) or previous_author(text))


def automatic_sources(request: str, refs: ReferenceConfig, *, self_required: bool) -> List[str]:
    """自动取材只基于本轮正向请求，来源开关与用户明确禁用优先。"""
    if not request or (self_required and not extra_material_cue(request)):
        return []
    allowed = []
    if refs.allow_chat_material_search and allows_history(request):
        allowed.append("chat")
    if refs.allow_web_material_search and chat_allows_web(request):
        allowed.append("web")
    return allowed


def command_reference_options(prompt: str, refs: ReferenceConfig) -> ChatReferenceOptions:
    """命令中的预设名、模式和反向提示词均不代表绘图主体。"""
    text = prompt.strip()
    mode = studio_self_mode(text, refs.self_names) if text and refs.self_reference_enabled else "off"
    return ChatReferenceOptions.model_validate({
        "user_request": text,
        "self_reference": mode,
        "material_sources": automatic_sources(text, refs, self_required=mode == "required"),
    })


def extra_material_cue_for_web(text: str) -> bool:
    return bool(_EXTRA.search(normalize_tag(text)))


def extra_material_cue(text: str) -> bool:
    return extra_material_cue_for_web(text) or allows_history(text)


_WEB_REQUEST = re.compile(
    r"(?:上网|联网|网上|找|搜(?!索引擎))[^,。!?\n]{0,48}(?:素材|参考图|图片|网图|照片|原图|立绘|作参考|张图)|"
    r"(?:找|搜)图|(?:上网|联网)(?:搜|查|找)|"
    r"(?:^|[,\s]|请|你|帮我|给我)(?:先(?:去|帮我)?搜|搜(?:一下|一搜|下))(?!索(?:框|引擎|按钮|栏))"
    r"[^。!?\n]{0,48}(?:再|然后|之后|接着)\s*(?:帮我|给我)?(?:画|绘制|生成)|"
    r"\b(?:search for|look up)\b.{0,48}\b(?:then|before)\s+(?:draw(?:ing)?|paint(?:ing)?|sketch(?:ing)?)\b|"
    r"\b(?:search(?: for)?|find|look up)\b.{0,48}\b(?:references?|images?|photos?|pictures?)\b|"
    r"(?:参考画像|資料画像).{0,12}(?:探|検索)|(?:사진|이미지).{0,8}(?:찾|검색)"
)
_MATERIAL_COUNT = re.compile(
    r"(?:找|搜|查|参考|素材)[^,。!?\n]{0,32}?(?P<zh>\d{1,3}|两|二|三|四|五|六|七|八|九|十)\s*[张幅]"
    r"[^,。!?\n]{0,16}(?:参考|图片|照片|立绘|素材|网图|图)|"
    r"\b(?P<en>two|three|\d{1,3})\s+(?:different\s+)?(?:reference\s+)?(?:references|images|pictures|photos)\b"
)
_SEPARATE = re.compile(r"(?:分别|各自|各)(?:去|帮我|给我|都)?(?:查找|搜|找|参考)|分别.{0,16}参考图|\b(?:separate|separately|each)\b")
_OPTIONAL = re.compile(
    r"(?:网图|参考(?:图|图片)?|素材).{0,5}(?:可选|不强求|有就用|有更好|有的话|有没有都行)|"
    r"(?:酌情|如果(?:能|可以)|可以的话).{0,8}(?:找|搜|查).{0,16}(?:图片|参考|素材|图)|"
    r"(?:找|搜)不到.{0,8}(?:也行|也可以|算了|不用|也没关系|就直接画)|"
    r"\b(?:optional (?:images?|references?|photos?)|(?:images?|references?|photos?)(?: are| is)? optional|"
    r"(?:find|search).{0,64}if possible|if possible.{0,32}(?:search|find))\b"
)
_MANDATORY = re.compile(r"必须|一定要|务必|不可缺|没有.{0,8}(?:别画|不要画)|\b(?:must|required|mandatory)\b")


class WebRequest(NamedTuple):
    """用户直接要求的最少参考图数和是否指定了多个独立对象。自动取材不设最低数。"""

    minimum: int = 0
    separate: bool = False
    optional: bool = False


_LOCAL_IMAGE_LOOKUP = re.compile(
    r"(?:搜|查|找)[^,。!?\n]{0,16}(?:上一张|前一张|之前|刚[刚才]|聊天|历史|我发|你发|那张|这张)|"
    r"(?:从|在).{0,6}(?:群里|聊天|历史).{0,10}(?:找|搜)|"
    r"\b(?:find|search)\b.{0,20}\b(?:last|previous|earlier|history|chat)\b"
)
_ONLINE = re.compile(r"上网|联网|网[上络图]|\b(?:web|internet|online)\b")


def web_request(text: str) -> WebRequest:
    text = normalize_tag(text)
    if not allows_web(text) or _LOCAL_IMAGE_LOOKUP.search(text) and not _ONLINE.search(text):
        return WebRequest()
    if _OPTIONAL.search(text) and not _MANDATORY.search(text):
        return WebRequest(optional=True)
    if not _WEB_REQUEST.search(text):
        return WebRequest()
    separate = bool(_SEPARATE.search(text))
    count = _MATERIAL_COUNT.search(text)
    if count and re.search(r"画|生成|制作", text[count.start():count.start("zh") if count["zh"] else count.start("en")]):
        count = None
    if count is None:
        return WebRequest(2 if separate else 1, separate)
    word = count["zh"] or count["en"]
    number = int(word) if word.isdecimal() else {"two": 2, "three": 3, "二": 2, "两": 2, "三": 3}.get(word, 4)
    return WebRequest(max(2 if separate else 1, number), separate)


def validate_public_subject(value: str) -> None:
    text = normalize_tag(value)
    if (not text or len(text) > 100 or _PRONOUN.fullmatch(text) or _PRIVATE_SEARCH.search(text)
            or any(ord(char) < 32 for char in value)):
        raise TaskRequestError("MATERIAL_SUBJECT_INVALID", "联网取材只接受公开角色或物件名称，请明确对象或直接提供参考图片")
