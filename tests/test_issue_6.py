"""Regression coverage for synchronous and asynchronous request_llm APIs."""

import asyncio
import importlib
import inspect
import json
import logging
import sys
import types
from dataclasses import dataclass
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# Only AstrBot's imports, event API and remote services are replaced.
def _module(name):
    module = types.ModuleType(name)
    module.__path__ = []
    sys.modules[name] = module
    if "." in name:
        parent, attribute = name.rsplit(".", 1)
        setattr(sys.modules[parent], attribute, module)
    return module


for _name in (
    "astrbot",
    "astrbot.api",
    "astrbot.api.event",
    "astrbot.api.star",
    "astrbot.api.message_components",
    "astrbot.core",
    "astrbot.core.platform",
    "astrbot.core.platform.sources",
    "astrbot.core.platform.sources.aiocqhttp",
    "astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event",
):
    _module(_name)


def _decorator(*args, **kwargs):
    return lambda target: target


class Star:
    def __init__(self, context):
        self.context = context


class MessageChain:
    def message(self, text):
        self.text = text
        return self


class Component:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


api = sys.modules["astrbot.api"]
api.logger = logging.getLogger("forward_reader_issue_6")
api.AstrBotConfig = dict
event_api = sys.modules["astrbot.api.event"]
event_api.AstrMessageEvent = type("AstrMessageEvent", (), {})
event_api.MessageChain = MessageChain
event_api.filter = types.SimpleNamespace(
    llm_tool=_decorator,
    event_message_type=_decorator,
    on_llm_response=_decorator,
    EventMessageType=types.SimpleNamespace(ALL="all"),
)
star_api = sys.modules["astrbot.api.star"]
star_api.Context = type("Context", (), {})
star_api.Star = Star
star_api.register = _decorator
components = sys.modules["astrbot.api.message_components"]
for _name in ("Forward", "Reply", "At"):
    setattr(components, _name, type(_name, (Component,), {}))
onebot_api = sys.modules[
    "astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event"
]
onebot_api.AiocqhttpMessageEvent = type("AiocqhttpMessageEvent", (), {})
main = importlib.import_module("main")


CHAT_TEXT = "明天下午三点开项目会议，请大家提前准备进度报告。"
COMPLETION = "大家约好明天下午三点开会，并提前准备进度报告。"
INITIAL_HISTORY = [{"role": "user", "content": "之前的讨论"}]


@dataclass
class ProviderRequest:
    prompt: str
    image_urls: list
    contexts: object = None
    session_id: object = "current-session"


class OneBotTransport:
    def __init__(self, empty=False):
        self.calls = []
        self.empty = empty

    async def call_action(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if action == "get_msg":
            return {"message": [{"type": "forward", "data": {"id": "forward-6"}}]}
        if action == "get_forward_msg":
            return {"messages": [] if self.empty else [
                {"sender": {"nickname": "小明"}, "content": [
                    {"type": "text", "data": {"text": CHAT_TEXT}}
                ]}
            ]}
        raise AssertionError(f"Unexpected OneBot action: {action}")


class SyncEvent(onebot_api.AiocqhttpMessageEvent):
    def __init__(self, direct=False, empty=False):
        self.unified_msg_origin = "aiocqhttp:GroupMessage:issue-6"
        self.message_str = "分析合并转发"
        segment = components.Forward(id="forward-6") if direct else components.Reply(id="600")
        self.message_obj = types.SimpleNamespace(message=[segment])
        self.bot = types.SimpleNamespace(api=OneBotTransport(empty))
        self.is_at_or_wake_command = True
        self.request_calls = []
        self.requests = []
        self.submitted = []
        self.stopped = False

    def get_sender_id(self):
        return "user-6"

    def get_group_id(self):
        return "group-6"

    def get_platform_name(self):
        return "aiocqhttp"

    def get_extra(self, key):
        return None

    def stop_event(self):
        self.stopped = True

    def request_llm(self, **kwargs):
        self.request_calls.append(kwargs)
        request = ProviderRequest(**kwargs)
        self.requests.append(request)
        return request


class CoroutineEvent(SyncEvent):
    async def request_llm(self, **kwargs):
        return super().request_llm(**kwargs)


class LegacySubmittingEvent(SyncEvent):
    async def request_llm(self, **kwargs):
        self.submitted.append(super().request_llm(**kwargs))
        return None


class ConversationManager:
    def __init__(self):
        self.updates = []

    async def get_curr_conversation_id(self, origin):
        return "conversation-6"

    async def get_conversation(self, origin, cid, create_if_not_exists=False):
        assert (cid, create_if_not_exists) == ("conversation-6", True)
        return types.SimpleNamespace(history=json.dumps(INITIAL_HISTORY))

    async def update_conversation(self, origin, cid, *, history):
        self.updates.append((origin, cid, history))


class ModelService:
    def __init__(self):
        self.calls = []

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(role="assistant", completion_text=COMPLETION)


class Context:
    def __init__(self):
        self.sent = []
        self.conversation_manager = ConversationManager()
        self.model = ModelService()
        self.provider_manager = types.SimpleNamespace(
            inst_map={"vision-6": self.model},
            curr_provider_inst=types.SimpleNamespace(persona="测试人格"),
        )

    async def send_message(self, origin, chain):
        self.sent.append((origin, chain.text))


async def _run_handler(event, *, manual_provider=False):
    context = Context()
    config = {
        "enable_direct_analysis": True,
        "show_thinking": False,
        "logging_config": {"enable_performance_log": False},
    }
    if manual_provider:
        config["multimodal_config"] = {"vision_provider_id": "vision-6"}
    plugin = main.ForwardReader(context, config)
    # Let the plugin's own cleanup starter finish before its normal teardown.
    await asyncio.sleep(0)
    received = []
    try:
        handler = plugin.on_message(event)
        if inspect.isasyncgen(handler):
            async for request in handler:
                # This is the framework boundary: the handler must not stop it.
                assert event.stopped is False
                received.append(request)
                await plugin._on_llm_response_record_context(
                    event,
                    types.SimpleNamespace(completion_text=COMPLETION),
                )
        else:
            await handler
        state = await plugin.state_manager.get_state(event.unified_msg_origin)
        return context, received, state
    finally:
        await plugin.terminate()


def _expected_prompt(direct):
    instruction = (
        "你正在查看一段聊天记录。请基于这段对话给出你的看法或分析，"
        "用朋友间聊天的口吻，自然、随意一些。"
    )
    if direct:
        instruction += (
            "\n\n注意：请只针对这段聊天记录的内容进行分析和评价，"
            "不要参考或提及任何之前的对话内容。"
        )
    return (
        f"{instruction}\n\n小明: {CHAT_TEXT}\n\n用户说：\"分析合并转发\"\n\n"
        '请直接给出自然、口语化的回应，不要加"根据聊天记录"之类的前缀。'
    )


def _assert_history(context, event):
    assert context.conversation_manager.updates == [
        (event.unified_msg_origin, "conversation-6", INITIAL_HISTORY + [
            {"role": "assistant", "content": COMPLETION}
        ])
    ]


@pytest.mark.parametrize("event_type", [SyncEvent, CoroutineEvent], ids=["sync", "coroutine"])
@pytest.mark.parametrize("direct", [False, True], ids=["reply", "direct"])
def test_request_reaches_framework_with_exact_arguments(event_type, direct, caplog):
    event = event_type(direct=direct)
    context, received, state = asyncio.run(_run_handler(event))

    errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
    assert errors == []
    expected = {"prompt": _expected_prompt(direct), "image_urls": []}
    if direct:
        expected.update(contexts=[], session_id=None)
    assert event.request_calls == [expected]
    assert received == event.requests
    assert len(received) == 1
    assert received[0] is event.requests[0]
    assert inspect.isawaitable(received[0]) is False
    assert event.bot.api.calls == (
        [] if direct else [("get_msg", {"message_id": 600})]
    ) + [("get_forward_msg", {"id": "forward-6"})]
    assert event.stopped is False
    assert state is main.AnalysisState.COMPLETED
    assert context.sent == []  # The framework, not the plugin, sends its response.
    _assert_history(context, event)


def test_legacy_coroutine_that_submits_itself_is_not_submitted_twice(caplog):
    event = LegacySubmittingEvent()
    context, received, state = asyncio.run(_run_handler(event))

    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR] == []
    assert event.request_calls == [{"prompt": _expected_prompt(False), "image_urls": []}]
    assert event.submitted == event.requests
    assert len(event.submitted) == 1
    assert received == []
    assert event.stopped is True
    assert state is main.AnalysisState.COMPLETED
    assert context.sent == []


def test_selected_provider_still_sends_and_records_its_response():
    event = SyncEvent()
    context, received, state = asyncio.run(_run_handler(event, manual_provider=True))

    assert context.model.calls == [{
        "prompt": _expected_prompt(False),
        "session_id": None,
        "contexts": [],
        "image_urls": [],
        "func_tool": None,
        "system_prompt": "测试人格",
    }]
    assert event.request_calls == []
    assert received == []
    assert context.sent == [(event.unified_msg_origin, COMPLETION)]
    assert event.stopped is True
    assert state is main.AnalysisState.COMPLETED
    _assert_history(context, event)


def test_empty_forward_does_not_request_a_model():
    event = SyncEvent(empty=True)
    context, received, state = asyncio.run(_run_handler(event))

    assert event.request_calls == []
    assert received == []
    assert context.model.calls == []
    assert context.conversation_manager.updates == []
    assert context.sent == []
    assert event.stopped is False
    assert state is main.AnalysisState.COMPLETED
