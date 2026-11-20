"""模型协议适配：保持现有 Chat Completions 入口，显式输出限制使用提供方支持的参数。"""

from urllib.parse import urlsplit

from langchain_openai import ChatOpenAI


class ContextChatOpenAI(ChatOpenAI):
    """LangChain 会把 max_tokens 改名；DeepSeek 官方接口继续使用其文档中的 max_tokens。"""

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        """只适配参数名，不更换模型、推理模式、角色或服务地址；真实序列化边界另有预算守卫。"""
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if urlsplit(str(self.openai_api_base)).hostname == "api.deepseek.com" and "max_completion_tokens" in payload:
            payload["max_tokens"] = payload.pop("max_completion_tokens")
        return payload
