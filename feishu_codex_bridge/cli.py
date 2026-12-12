"""Local entry point for diagnostics and the bridge worker."""

import argparse
import asyncio
import logging
import signal
import sqlite3
import sys
from pathlib import Path

from .bridge import Bridge, render_threads
from .codex import CodexClient, CodexError
from .config import ConfigError, Settings, load_settings
from .feishu import FeishuClient, FeishuError
from .state import State


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="feishu-codex-bridge", description="通过飞书私聊查看和续接本机 Codex 会话。")
    parser.add_argument("--config", type=Path, default=Path("config.json"), help="配置文件，默认 config.json")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("doctor", help="检查飞书事件预检和 Codex 会话接口")
    commands.add_parser("list", help="在本地终端预览会话列表")
    commands.add_parser("run", help="在前台启动飞书监听")
    return parser


async def _configure_cards(feishu: FeishuClient, enabled: bool) -> None:
    feishu.cards_enabled = False
    feishu.cards_pending = False
    if enabled:
        try:
            await feishu.doctor_cards()
        except FeishuError as error:
            feishu.cards_pending = True
            logging.warning("卡片回调预检未通过，检查 card.action.trigger 的回调配置和应用发布状态。%s", error)
        else:
            feishu.cards_enabled = True


async def _run(settings: Settings, command: str) -> None:
    codex = CodexClient(
        settings.codex_command,
        env=settings.codex_environment(),
        socket_path=settings.codex_socket,
        request_timeout=settings.request_timeout,
        turn_timeout=settings.turn_timeout,
    )
    feishu = FeishuClient(settings.lark_cli, profile=settings.lark_profile)

    async with codex:
        if command == "doctor":
            await feishu.doctor()
            print("飞书：机器人事件预检通过。", flush=True)
            await _configure_cards(feishu, settings.cards_enabled)
            if feishu.cards_enabled:
                print("飞书：卡片回调预检通过。请确认机器人有更新消息卡片的权限。", flush=True)
            else:
                print("飞书：使用文字和富文本模式，支持 /status。", flush=True)
            result = await codex.list_threads(1, 1)
            visible = "已找到本地会话" if result.threads else "列表为空"
            print(f"Codex：会话接口正常，{visible}。", flush=True)
            return
        if command == "list":
            result = await codex.list_threads(1, settings.page_size)
            print(render_threads(result, 1, settings.timezone))
            return

        with State(settings.state_db) as state, state.running_instance():
            await _configure_cards(feishu, settings.cards_enabled)
            logging.info("飞书监听已启动（%s）。按 Ctrl+C 停止。", "卡片" if feishu.cards_enabled else "文字")
            await Bridge(settings, state, feishu, codex).run()


async def _with_shutdown(settings: Settings, command: str) -> None:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    assert task is not None
    has_signal_handler = False
    try:
        loop.add_signal_handler(signal.SIGTERM, task.cancel)
    except NotImplementedError:
        pass
    else:
        has_signal_handler = True
    try:
        await _run(settings, command)
    finally:
        if has_signal_handler:
            loop.remove_signal_handler(signal.SIGTERM)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        settings = load_settings(args.config)
        asyncio.run(_with_shutdown(settings, args.command))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    except (ConfigError, CodexError, FeishuError, OSError, sqlite3.Error) as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1
    return 0
