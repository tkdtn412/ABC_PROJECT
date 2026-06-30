#!/usr/bin/env python3
"""Slack Socket Mode gateway for routing Hermes bot messages to Codex CLI."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import textwrap
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from slack_sdk import WebClient
from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.response import SocketModeResponse


ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT / ".env.local"
RUNTIME_DIR = ROOT / "runtime"
LOG_DIR = ROOT / "logs" / "slack"
STATE_FILE = RUNTIME_DIR / "slack_codex_gateway_state.json"
CODEX_LOCK_FILE = RUNTIME_DIR / "slack_codex_gateway_codex.lock"
DEFAULT_CODEX_PROFILE = "cpu-server"
LOCKED_OPERATOR_USER_ID = "U0BB7G5ST6U"
LOCKED_OPERATOR_DM_CHANNEL_ID = "D0BB7T21DPA"
GATEWAY_STARTED_AT = time.time()
MUTATING_KEYWORDS = (
    "고쳐",
    "고치",
    "구현",
    "만들",
    "수정",
    "변경",
    "삭제",
    "추가",
    "설치",
    "실행",
    "재시작",
    "중지",
    "커밋",
    "푸시",
    "push",
    "commit",
    "fix",
    "implement",
    "change",
    "update",
    "delete",
    "remove",
    "install",
    "restart",
    "run ",
)


def kst_now() -> str:
    return datetime.now(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M:%S KST")


def load_env_file(path: Path = ENV_FILE) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for raw in path.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    for key in (
        "SLACK_BOT_TOKEN",
        "SLACK_APP_TOKEN",
        "SLACK_BOT_USER_ID",
        "SLACK_DEFAULT_DM",
        "SLACK_CODEX_EXEC_ENABLED",
        "SLACK_CODEX_COMMAND",
    ):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def require_env(values: dict[str, str]) -> None:
    required = ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_BOT_USER_ID"]
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise SystemExit(f"Missing required env values: {', '.join(missing)}")
    if not values["SLACK_BOT_TOKEN"].startswith("xoxb-"):
        raise SystemExit("SLACK_BOT_TOKEN must start with xoxb-")
    if not values["SLACK_APP_TOKEN"].startswith("xapp-"):
        raise SystemExit("SLACK_APP_TOKEN must start with xapp-")


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"processed": []}
    try:
        return json.loads(STATE_FILE.read_text())
    except json.JSONDecodeError:
        return {"processed": []}


def save_state(state: dict[str, Any]) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    processed = list(dict.fromkeys(state.get("processed", [])))[-500:]
    STATE_FILE.write_text(json.dumps({"processed": processed}, ensure_ascii=False, indent=2))


def log_line(message: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with (LOG_DIR / "slack_codex_gateway.log").open("a", encoding="utf-8") as f:
        f.write(f"{kst_now()} {message}\n")


def should_handle_event(
    event: dict[str, Any],
    bot_user_id: str,
    allowed_user_id: str = LOCKED_OPERATOR_USER_ID,
    allowed_channel_id: str = LOCKED_OPERATOR_DM_CHANNEL_ID,
) -> bool:
    if event.get("type") not in {"message", "app_mention"}:
        return False
    if event.get("user") != allowed_user_id:
        return False
    if event.get("type") == "message" and event.get("channel") != allowed_channel_id:
        return False
    if event.get("subtype"):
        return False
    if event.get("bot_id"):
        return False
    if event.get("user") == bot_user_id:
        return False
    text = (event.get("text") or "").strip()
    if not text:
        return False
    if "다음을 사용하여 보냄" in text or "<@U0BEX4F58SC" in text:
        return False
    try:
        event_ts = float(event.get("ts") or 0)
    except (TypeError, ValueError):
        event_ts = 0
    if event_ts and event_ts < GATEWAY_STARTED_AT - 5:
        return False
    return True


class CodexBusy(RuntimeError):
    pass


class CodexRunLock:
    def __enter__(self) -> "CodexRunLock":
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        try:
            self.fd = os.open(str(CODEX_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise CodexBusy("codex execution already in progress") from exc
        os.write(self.fd, str(os.getpid()).encode())
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            os.close(self.fd)
        finally:
            try:
                CODEX_LOCK_FILE.unlink()
            except FileNotFoundError:
                pass


def build_codex_prompt(event: dict[str, Any], channel_id: str) -> str:
    text = (event.get("text") or "").strip()
    user = event.get("user", "unknown")
    ts = event.get("ts", "unknown")
    return textwrap.dedent(
        f"""
        You are Codex CLI handling a Slack request for ABC ROAD CCTV PROJECT ver 0.4.

        Workspace root:
        {ROOT}

        Slack context:
        - channel_id: {channel_id}
        - user_id: {user}
        - message_ts: {ts}

        User message:
        {text}

        Requirements:
        - Answer in Korean.
        - Use /home/ubuntu/ABC_ROAD_CCTV_PROJECT_ver_0.4 as the active workspace.
        - Follow AGENTS.md.
        - Do not expose secrets, tokens, passwords, raw video, or hidden runtime values.
        - Do not run GPU, real camera/sender, paid/cloud cost, external public exposure,
          destructive git operations, or raw video storage unless explicitly approved.
        - If code changes are needed and safe, implement, verify, and summarize.
        - Keep the final Slack response concise and evidence-based.
        """
    ).strip()


def is_read_only_request(text: str) -> bool:
    normalized = text.lower()
    if any(keyword in normalized for keyword in MUTATING_KEYWORDS):
        return False
    return True


def codex_mode_for_event(event: dict[str, Any]) -> str:
    text = (event.get("text") or "").strip()
    return "read_only" if is_read_only_request(text) else "exclusive"


def gateway_status_text() -> str:
    uptime = int(time.time() - GATEWAY_STARTED_AT)
    active = subprocess.run(
        ["pgrep", "-af", "codex exec --dangerously-bypass-approvals-and-sandbox"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    ).stdout.strip()
    active_count = len([line for line in active.splitlines() if line.strip()])
    return textwrap.dedent(
        f"""
        Slack 게이트웨이 상태입니다.

        - 상태: 실행 중
        - PID: {os.getpid()}
        - 경과: {uptime}초
        - 작업 폴더: `{ROOT}`
        - Codex profile: `{DEFAULT_CODEX_PROFILE}`
        - 활성 Codex 실행: {active_count}개
        """
    ).strip()


def stop_active_codex_runs() -> str:
    result = subprocess.run(
        ["pkill", "-f", f"codex exec --dangerously-bypass-approvals-and-sandbox.*{ROOT}"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    try:
        CODEX_LOCK_FILE.unlink()
    except FileNotFoundError:
        pass
    if result.returncode in (0, 1):
        return "활성 Codex 작업 중지 요청을 보냈습니다. 실행 중인 작업이 없으면 변경 사항은 없습니다."
    return f"작업 중지 요청 중 오류가 발생했습니다: `{result.stderr[-500:]}`"


def handle_gateway_command(text: str) -> str | None:
    normalized = text.strip().lower()
    if normalized in {"/help", "help", "도움말"}:
        return textwrap.dedent(
            """
            Codex Slack 게이트웨이 명령입니다.

            - `/status` 또는 `상태`: 게이트웨이 상태 확인
            - `/stop` 또는 `중지`: 현재 실행 중인 Codex 작업 중지
            - 일반 질문: 동시에 처리 가능
            - 구현/수정/실행 요청: 충돌 방지를 위해 하나씩 처리
            """
        ).strip()
    if normalized in {"/status", "status", "상태"}:
        return gateway_status_text()
    if normalized in {"/stop", "stop", "중지"}:
        return stop_active_codex_runs()
    return None


def locked_codex_profile(values: dict[str, str]) -> str:
    return DEFAULT_CODEX_PROFILE


def build_codex_command(command: str, profile: str, prompt: str) -> list[str]:
    cmd = [
        command,
        "exec",
        "--dangerously-bypass-approvals-and-sandbox",
    ]
    if profile:
        cmd.extend(["--profile", profile])
    cmd.extend(
        [
            "-C",
            str(ROOT),
            prompt,
        ]
    )
    return cmd


def run_codex_for_event(event: dict[str, Any], channel_id: str, values: dict[str, str]) -> str:
    enabled = values.get("SLACK_CODEX_EXEC_ENABLED", "true").lower() not in {"0", "false", "no"}
    if not enabled:
        return "Slack 게이트웨이가 메시지를 수신했습니다. 현재 Codex 실행은 비활성화되어 있습니다."

    command = values.get("SLACK_CODEX_COMMAND", "codex")
    profile = locked_codex_profile(values)
    prompt = build_codex_prompt(event, channel_id)
    mode = codex_mode_for_event(event)
    cmd = build_codex_command(command, profile, prompt)
    log_line(
        f"codex_start mode={mode} profile={profile or 'none'} "
        f"channel={channel_id} ts={event.get('ts', '')}"
    )
    try:
        if mode == "exclusive":
            with CodexRunLock():
                completed = subprocess.run(
                    cmd,
                    cwd=ROOT,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=900,
                    check=False,
                )
        else:
            completed = subprocess.run(
                cmd,
                cwd=ROOT,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=900,
                check=False,
            )
    except CodexBusy:
        log_line(f"codex_busy channel={channel_id} ts={event.get('ts', '')}")
        return "현재 파일 수정/실행 작업을 처리 중입니다. 질문은 동시에 가능하지만, 변경 작업은 끝난 뒤 다시 요청해 주세요."
    except subprocess.TimeoutExpired:
        log_line(f"codex_timeout channel={channel_id} ts={event.get('ts', '')}")
        return "Codex 처리 시간이 15분을 초과해 중단했습니다. 작업 범위를 줄여 다시 요청해 주세요."

    log_line(
        f"codex_end rc={completed.returncode} channel={channel_id} ts={event.get('ts', '')}"
    )
    output = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    if completed.returncode != 0 and not output:
        return "Codex 실행이 실패했습니다.\n\n```text\n" + stderr[-1800:] + "\n```"
    if not output:
        return "Codex 실행은 완료됐지만 반환된 요약이 없습니다. 로그를 확인해 주세요."
    return output[-3500:]


def post_message(client: WebClient, channel: str, text: str, thread_ts: str | None = None) -> None:
    client.chat_postMessage(
        channel=channel,
        text=text[:3900],
        thread_ts=thread_ts,
    )


def start_progress_updates(
    client: WebClient,
    channel: str,
    message_ts: str,
    stop_event: threading.Event,
) -> threading.Thread:
    frames = ("|", "/", "-", "\\")

    def loop() -> None:
        started = time.time()
        idx = 0
        while not stop_event.wait(3):
            elapsed = int(time.time() - started)
            text = f"`working {frames[idx % len(frames)]}` Codex CLI 처리 중... {elapsed}초"
            try:
                client.chat_update(channel=channel, ts=message_ts, text=text)
            except Exception as exc:  # noqa: BLE001 - progress must not fail the request.
                log_line(f"progress_update_error channel={channel} error={type(exc).__name__}")
            idx += 1

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread


def handle_socket_request(client: SocketModeClient, req: Any, values: dict[str, str]) -> None:
    client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
    payload = req.payload or {}
    event = payload.get("event") or {}
    bot_user_id = values["SLACK_BOT_USER_ID"]
    if not should_handle_event(event, bot_user_id):
        return

    channel_id = event.get("channel") or values.get("SLACK_DEFAULT_DM")
    event_key = payload.get("event_id") or f"{channel_id}:{event.get('ts')}"
    state = load_state()
    if event_key in state.get("processed", []):
        return
    state.setdefault("processed", []).append(event_key)
    save_state(state)

    log_line(f"event_received channel={channel_id} user={event.get('user', '')} ts={event.get('ts', '')}")
    web_client = client.web_client
    thread_ts = event.get("thread_ts") or event.get("ts")
    gateway_command_response = handle_gateway_command(event.get("text") or "")
    if gateway_command_response is not None:
        post_message(web_client, channel_id, gateway_command_response, thread_ts)
        return

    progress_stop = threading.Event()
    progress_thread: threading.Thread | None = None
    try:
        progress = web_client.chat_postMessage(
            channel=channel_id,
            text="`working |` Codex CLI 작업을 시작합니다...",
            thread_ts=thread_ts,
        )
        progress_ts = progress.get("ts")
        if progress_ts:
            progress_thread = start_progress_updates(web_client, channel_id, progress_ts, progress_stop)
        response = run_codex_for_event(event, channel_id, values)
        progress_stop.set()
        if progress_thread:
            progress_thread.join(timeout=2)
        if progress_ts:
            web_client.chat_update(channel=channel_id, ts=progress_ts, text="`done` Codex CLI 처리가 완료됐습니다.")
        post_message(web_client, channel_id, response, thread_ts)
    except Exception as exc:  # noqa: BLE001 - gateway must keep running.
        progress_stop.set()
        log_line(f"event_error channel={channel_id} error={type(exc).__name__}")
        try:
            post_message(
                web_client,
                channel_id,
                f"Slack 게이트웨이 처리 중 오류가 발생했습니다: `{type(exc).__name__}`",
                thread_ts,
            )
        except Exception:
            pass


def run_check(values: dict[str, str]) -> int:
    web = WebClient(token=values["SLACK_BOT_TOKEN"])
    auth = web.auth_test()
    print("auth_ok=", bool(auth.get("ok")))
    print("bot_user_id=", auth.get("user_id", ""))
    print("team=", auth.get("team", ""))
    client = SocketModeClient(app_token=values["SLACK_APP_TOKEN"], web_client=web)
    url_response = client.issue_new_wss_url()
    print("socket_url_ok=", isinstance(url_response, str) and url_response.startswith("wss://"))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Slack Socket Mode gateway for Codex CLI")
    parser.add_argument("--check", action="store_true", help="verify Slack bot and socket tokens")
    args = parser.parse_args()

    values = load_env_file()
    require_env(values)
    if args.check:
        return run_check(values)

    web = WebClient(token=values["SLACK_BOT_TOKEN"])
    client = SocketModeClient(app_token=values["SLACK_APP_TOKEN"], web_client=web)
    client.socket_mode_request_listeners.append(lambda c, req: handle_socket_request(c, req, values))
    log_line("gateway_start")
    client.connect()
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        log_line("gateway_stop_keyboard_interrupt")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
