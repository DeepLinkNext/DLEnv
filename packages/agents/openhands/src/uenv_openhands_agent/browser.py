"""Official browser tools, connected to the Worker-owned companion container.

No Chromium installation, container engine access, or module-global sessions.
The package pins both official Python executors and the browser image.
"""

# 阅读说明：本文件负责把 OpenHands 的浏览器工具接入 UEnv。
# Python 工具执行器与 Agent 位于任务进程中；实际浏览器运行在配套容器中。
# 本文件声明浏览器依赖并连接浏览器，Worker/Backend 负责创建、限制资源和清理容器。
#
# 调用关系：
# tools.py 导出工具 → 用户通过 RunSpec.tools 选择 → Worker 准备配套容器并注入地址
# → agent.py 调用 BrowserFactory 创建执行器 → 模型调用工具 → Worker 统一准入
# → 本文件的 RemoteExecutor 执行 → 结果交回统一轨迹与模型调用流程。
# 截图与系统内容格式的转换在同包 content.py 中，不在这里重复实现。

import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

from pydantic import Field
from openhands.sdk.tool import Action, ToolDefinition as NativeTool
from openhands.tools.browser_use.definition import BrowserObservation
from uenv.sdk.errors import RpcError
from uenv.sdk.tools import ToolDefinition

# 工具包作者维护这一份配套服务声明，发布时写入 ToolSpec.companion。
# image 固定浏览器镜像版本；argv 告诉 Backend 如何启动；port 用于生成连接地址。
# 这是浏览器工具的依赖，不是数据集的任务镜像，也不需要用户在 run.yaml 再配置一份。
BROWSER_PORT = 9222
COMPANION = {
    "image": "mcr.microsoft.com/playwright/python@sha256:640d578aae63cfb632461d1b0aecb01414e4e020864ac3dd45a868dc0eff3078",
    "argv": [
        "/ms-playwright/chromium-1187/chrome-linux/chrome",
        "--headless=new",
        # 关闭 Chromium 自身的额外隔离层；任务隔离仍由 UEnv 的 Backend 容器负责。
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--no-first-run",
        "--no-default-browser-check",
        "--remote-debugging-address=127.0.0.1",
        f"--remote-debugging-port={BROWSER_PORT}",
        "--user-data-dir=/tmp/uenv-browser",
        "about:blank",
    ],
    "port": BROWSER_PORT,
}


# 模型调用上传工具时填写的参数；类型标注会生成工具的输入 schema。
# index 是 browser_get_state 返回的页面元素编号，path 是任务工作区内的文件路径。
class BrowserUploadAction(Action):
    index: int = Field(ge=0, description="File input index from browser_get_state")
    path: str = Field(description="Existing file in the current /workspace")


class BrowserUploadTool(NativeTool):
    """UEnv extension; official browser-use upload event on the same session."""

    name = "browser_upload_file"

    # 这里只组装工具说明、参数类型和执行器，实际上传由 RemoteExecutor 完成。
    @classmethod
    def create(cls, executor):
        return [
            cls(
                description="Upload a task workspace file into a page file input.",
                action_type=BrowserUploadAction,
                observation_type=BrowserObservation,
                executor=executor,
            )
        ]


# agent.py 在准备本次选中的工具时调用这个工厂。
# 多个浏览器工具需要共用一个浏览器会话，才能保留刚打开的页面、标签页和登录状态。
class BrowserFactory:
    def __init__(self, tool_type):
        self.tool_type = tool_type

    def create_for_context(self, state, context, shared, name, config):
        # state：OpenHands 会话状态；context：Worker 提供的任务接口和服务地址。
        # shared：仅属于本次 OpenHands 会话的执行器字典，不跨任务复用，也不是 Agent 池。
        # name：RunSpec.tools 中选定的工具名称；config：用户提供的工具配置。
        # 当前不接受额外浏览器配置，防止它与包内固定声明出现两处生效来源。
        if config:
            raise RpcError("BROWSER_CONFIG_NOT_SUPPORTED")
        # 地址由 Worker 创建配套容器后注入，不读取模型参数或用户指定的任意网址。
        # Backend 让任务容器与配套容器共享本任务网络，所以两者能通过 127.0.0.1 通信。
        endpoint = context.tool_services.get(name)
        if endpoint != f"http://127.0.0.1:{COMPANION['port']}":
            raise RpcError("BROWSER_COMPANION_REQUIRED")
        if "browser" not in shared:
            from openhands.tools.browser_use.impl import BrowserToolExecutor

            # 沿用官方执行器，只适配远程浏览器连接，并补充上传操作。
            # CDP 是 Chromium 提供的远程控制协议；浏览器无需安装在任务镜像里。
            class RemoteExecutor(BrowserToolExecutor):
                @staticmethod
                def _ensure_chromium_available():
                    # 配套容器里已经有浏览器，因此跳过官方执行器的本地查找或安装检查。
                    return None

                async def _execute_action(self, action):
                    # 导航、点击、输入等操作直接交给官方实现，不在 UEnv 重新写一套。
                    if not isinstance(action, BrowserUploadAction):
                        return await super()._execute_action(action)
                    from browser_use.browser.events import UploadFileEvent

                    # 上传是 UEnv 增加的工具：先确认文件真实存在，并将链接解析到实际路径，
                    # 再检查其是否位于本任务工作区，避免通过路径或符号链接读取其他目录。
                    path = Path(action.path).resolve(strict=True)
                    if (
                        not path.is_relative_to(Path("/workspace"))
                        or not path.is_file()
                    ):
                        raise RpcError("BROWSER_UPLOAD_OUTSIDE_WORKSPACE")
                    await self._ensure_initialized()
                    browser = self._server.browser_session
                    # 通过页面元素编号找到上传控件；普通按钮或文本框不能作为上传目标。
                    nodes = await browser.get_selector_map()
                    node = nodes.get(action.index)
                    if node is None or not browser.is_file_input(node):
                        return BrowserObservation.from_text(
                            "Index is not a file input.", is_error=True
                        )
                    # Backend 已把同一 /workspace 挂载到两容器的相同位置，浏览器可读取此文件。
                    # 上传仍使用当前官方 browser-use 会话，不另建浏览器或另一条执行路径。
                    event = browser.event_bus.dispatch(
                        UploadFileEvent(node=node, file_path=str(path))
                    )
                    await event
                    await event.event_result(raise_if_any=True, raise_if_none=False)
                    return BrowserObservation.from_text(
                        f"Uploaded {path.name} to index {action.index}."
                    )

            # 容器启动命令返回后，浏览器可能还未准备好接收请求；最多等待 20 秒就绪。
            # /json/version 是浏览器的控制接口。本任务内部连接不经过机器上配置的代理。
            # 这里的等待不替代 Worker 对整个准备阶段的总超时和取消控制。
            opener = build_opener(ProxyHandler({}))
            until = time.monotonic() + 20
            while True:
                try:
                    with opener.open(endpoint + "/json/version", timeout=1) as response:
                        if response.status == 200:
                            break
                except OSError:
                    if time.monotonic() >= until:
                        raise RpcError("BROWSER_COMPANION_NOT_READY") from None
                    time.sleep(0.05)
            # 只在本会话第一次选用浏览器工具时创建执行器，其余工具复用它。
            # keep_alive 避免 Python 连接关闭时自行管理浏览器寿命，最终回收归 Backend 负责。
            # 下载写入任务工作区；浏览器用户目录由上面的启动命令设置，每次 attempt 新建。
            shared["browser"] = RemoteExecutor(
                cdp_url=endpoint,
                is_local=False,
                executable_path=None,
                keep_alive=True,
                user_data_dir=None,
                downloads_path="/workspace/.browser-downloads",
                enable_default_extensions=False,
                full_output_save_dir=state.env_observation_persistence_dir,
            )
        return self.tool_type.create(shared["browser"])


# tools.py 调用此函数，将工具登记到 OpenHands 包的统一导出列表中。
# 发布阶段只需要工具名称、说明和参数 schema，不应该启动执行器、浏览器或容器。
def browser_exports():
    from openhands.tools.browser_use import definition as official

    exports = {}
    # 前 14 项直接采用官方工具；末尾 BrowserUploadTool 是本文件定义的 UEnv 上传扩展。
    tool_types = [
        getattr(official, "Browser" + operation + "Tool")
        for operation in (
            "Navigate",
            "Click",
            "Type",
            "GetState",
            "GetContent",
            "Scroll",
            "GoBack",
            "ListTabs",
            "SwitchTab",
            "CloseTab",
            "GetStorage",
            "SetStorage",
            "StartRecording",
            "StopRecording",
        )
    ] + [BrowserUploadTool]
    for tool_type in tool_types:
        # executor=None 表示此时只读取声明；真正执行器在任务准备阶段按需创建。
        metadata = tool_type.create(None)[0]
        exports[metadata.name] = ToolDefinition(
            metadata.description,
            metadata.action_type.model_json_schema(),
            None,
            # 工厂负责接入官方对象；companion 交给 Worker 准备配套容器。
            # required_capabilities 用于调度兼容性检查，不为任务增加额外权限。
            native_factory=BrowserFactory(tool_type),
            companion=COMPANION,
            required_capabilities=("companion_container.v1",),
        )
    return exports
