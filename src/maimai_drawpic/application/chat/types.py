class ImageDeliveryError(RuntimeError):
    """表示调用平台图片发送链路时发生异常。"""

    def __init__(self, message: str, sent_count: int = 0) -> None:
        super().__init__(message)
        self.sent_count = sent_count


class ChatStreamUnavailableError(ImageDeliveryError):
    """投递前原会话已不可用，尚未向适配器发出发送请求。"""


class ImageDeliveryUnconfirmedError(ImageDeliveryError):
    """表示平台未确认图片发送成功，实际投递结果未知。"""
