#!/usr/bin/env python3
"""Slack Socket Mode gateway routing bot messages to the official Claude Code CLI.

This runs on the CAMERA/NOTEBOOK node. It receives Slack instructions from the
user or the CPU-server agent and answers/acts through `claude -p` (Claude Code),
which uses the Claude Max subscription via the official client (no extra billing).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import textwrap
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from slack_sdk import WebClient
from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.response import SocketModeResponse


ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = Path(os.path.expanduser("~/.hermes/.env"))
RUNTIME_DIR = ROOT / "runtime"
LOG_DIR = ROOT / "logs" / "slack"
STATE_FILE = RUNTIME_DIR / "slack_claude_gateway_state.json"
SESSION_FILE = RUNTIME_DIR / "slack_claude_gateway_sessions.json"
CLAUDE_LOCK_FILE = RUNTIME_DIR / "slack_claude_gateway_claude.lock"

# Who is allowed to command this notebook agent over Slack.
ALLOWED_USER_IDS = {
    "U0BB7G5ST6U",  # 사용자(전제윤)
    "U0BADJN9JKU",  # CPU 서버 에이전트
}

GATEWAY_STARTED_AT = time.time()
RUN_TIMEOUT_SECONDS = int(os.environ.get("SLACK_CLAUDE_RUN_TIMEOUT", "900"))

MUTATING_KEYWORDS = (
    "고쳐", "고치", "구현", "만들", "수정", "변경", "삭제", "추가", "설치",
    "실행", "재시작", "중지", "커밋", "푸시", "pull", "받아", "센더", "sender",
    "push", "commit", "fix", "implement", "change", "update", "delete",
    "remove", "install", "restart", "run ",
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
        "SLACK_DEFAULT_DM",
        "SLACK_CLAUDE_EXEC_ENABLED",
        "SLACK_CLAUDE_COMMAND",
        "SLACK_CLAUDE_MODEL",
    ):
        if os.environ.get(key):
            values[key] = os.environ[key]
    return values


def require_env(values: dict[str, str]) -> None:
    missing = [k for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN") if not values.get(k)]
    if missing:
        raise SystemExit(f"Missing required env values: {', '.join(missing)}")
    if not values["SLACK_BOT_TOKEN"].startswith("xoxb-"):
        raise SystemExit("SLACK_BOT_TOKEN must start with xoxb-")
    if not values["SLACK_APP_TOKEN"].startswith("xapp-"):
        raise SystemExit("SLACK_APP_TOKEN must start with xapp-")


def resolve_claude_command(values: dict[str, str]) -> str:
    explicit = values.get("SLACK_CLAUDE_COMMAND")
    if explicit:
        return explicit
    found = shutil.which("claude")
    if found:
        return found
    fallback = os.path.expanduser("~/.hermes/node/bin/claude")
    if os.path.exists(fallback):
        return fallback
    raise SystemExit("claude CLI not found; set SLACK_CLAUDE_COMMAND")


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError:
        return default


def load_state() -> dict[str, Any]:
    data = _load_json(STATE_FILE, {"processed": []})
    return data if isinstance(data, dict) else {"processed": []}


def save_state(state: dict[str, Any]) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    processed = list(dict.fromkeys(state.get("processed", [])))[-500:]
    STATE_FILE.write_text(json.dumps({"processed": processed}, ensure_ascii=False, indent=2))


def load_sessions() -> dict[str, str]:
    data = _load_json(SESSION_FILE, {})
    return data if isinstance(data, dict) else {}


def save_sessions(sessions: dict[str, str]) -> None:
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    SESSION_FILE.write_text(json.dumps(sessions, ensure_ascii=False, indent=2))


def log_line(message: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with (LOG_DIR / "slack_claude_gateway.log").open("a", encoding="utf-8") as f:
        f.write(f"{kst_now()} {message}\n")


def should_handle_event(event: dict[str, Any], bot_user_id: str) -> bool:
    if event.get("type") not in {"message", "app_mention"}:
        return False
    if event.get("user") not in ALLOWED_USER_IDS:
        return False
    if event.get("subtype"):
        return False
    if event.get("bot_id"):
        return False
    if event.get("user") == bot_user_id:
        return False
    # Plain messages only from direct-message channels (id starts with 'D').
    # app_mention events are accepted anywhere.
    if event.get("type") == "message" and not str(event.get("channel", "")).startswith("D"):
        return False
    text = (event.get("text") or "").strip()
    if not text:
        return False
    try:
        event_ts = float(event.get("ts") or 0)
    except (TypeError, ValueError):
        event_ts = 0
    if event_ts and event_ts < GATEWAY_STARTED_AT - 5:
        return False
    return True


class ClaudeBusy(RuntimeError):
    pass


class ClaudeRunLock:
    def __enter__(self) -> "ClaudeRunLock":
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        try:
            self.fd = os.open(str(CLAUDE_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise ClaudeBusy("claude execution already in progress") from exc
        os.write(self.fd, str(os.getpid()).encode())
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            os.close(self.fd)
        finally:
            try:
                CLAUDE_LOCK_FILE.unlink()
            except FileNotFoundError:
                pass


SYSTEM_PROMPT = textwrap.dedent(
    f"""
    당신은 ABC ROAD CCTV PROJECT ver 0.4의 '카메라(노트북) 에이전트'입니다.
    이 노트북의 역할: USB 카메라 sender 작동, GitHub release manifest 기준 pull,
    카메라/센더 상태 점검·보고. 사용자(U0BB7G5ST6U) 또는 CPU 서버 에이전트
    (U0BADJN9JKU)의 Slack 지시를 받아 수행합니다.

    작업 폴더: {ROOT}

    규칙:
    - 한국어로 답변한다.
    - {ROOT}/AGENTS.md 와 plan.md 정책을 따른다.
    - secret/token/비밀번호/password hash/원본 영상/숨김 runtime 값은 노출하지 않는다.
    - GPU 실행, 유료/클라우드 비용 발생, 인증 없는 외부 공개, 파괴적 git 작업
      (force push/reset --hard 등), 원본 영상 저장은 사용자 명시 승인 없이는 하지 않는다.
    - 이 노트북은 제품 DB를 직접 수정하지 않는다. 필요한 상태는 API로 조회한다.
    - 노트북/GPU 서버에서 코드를 직접 고치지 않는다. 코드 변경은 CPU 서버가 담당한다.
    - 안전하고 요청받은 작업이면 실행하고 검증한 뒤 결과를 요약한다.
    - 최종 Slack 응답은 간결하고 근거 기반으로 작성한다.
    """
).strip()


def build_user_prompt(event: dict[str, Any], channel_id: str) -> str:
    text = (event.get("text") or "").strip()
    user = event.get("user", "unknown")
    who = "사용자" if user == "U0BB7G5ST6U" else ("CPU서버" if user == "U0BADJN9JKU" else user)
    ts = event.get("ts", "unknown")
    return textwrap.dedent(
        f"""
        [Slack] channel={channel_id} from={who}({user}) ts={ts}

        {text}
        """
    ).strip()


def is_read_only_request(text: str) -> bool:
    normalized = text.lower()
    return not any(keyword in normalized for keyword in MUTATING_KEYWORDS)


def mode_for_event(event: dict[str, Any]) -> str:
    return "read_only" if is_read_only_request((event.get("text") or "").strip()) else "exclusive"


def gateway_status_text(command: str) -> str:
    uptime = int(time.time() - GATEWAY_STARTED_AT)
    active = subprocess.run(
        ["pgrep", "-af", "claude"],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
    ).stdout.strip()
    active_count = len([ln for ln in active.splitlines() if " -p " in ln or "--print" in ln])
    return textwrap.dedent(
        f"""
        Slack → Claude Code 게이트웨이 상태입니다.

        - 상태: 실행 중
        - PID: {os.getpid()}
        - 경과: {uptime}초
        - 작업 폴더: `{ROOT}`
        - claude 명령: `{command}`
        - 활성 claude 실행 추정: {active_count}개
        """
    ).strip()


def stop_active_runs() -> str:
    result = subprocess.run(
        ["pkill", "-f", f"claude .*--dangerously-skip-permissions"],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    try:
        CLAUDE_LOCK_FILE.unlink()
    except FileNotFoundError:
        pass
    if result.returncode in (0, 1):
        return "활성 Claude 작업 중지 요청을 보냈습니다. 실행 중인 작업이 없으면 변경 사항은 없습니다."
    return f"작업 중지 요청 중 오류가 발생했습니다: `{result.stderr[-500:]}`"


def handle_gateway_command(text: str, command: str, channel_id: str, sessions: dict[str, str]) -> str | None:
    normalized = text.strip().lower()
    if normalized in {"/help", "help", "도움말"}:
        return textwrap.dedent(
            """
            Claude Code Slack 게이트웨이 명령입니다.

            - `/status` 또는 `상태`: 게이트웨이 상태 확인
            - `/stop` 또는 `중지`: 실행 중인 Claude 작업 중지
            - `/new` 또는 `새대화`: 이 채널의 대화 세션 초기화
            - 일반 질문: 동시에 처리 가능
            - 수정/실행 요청: 충돌 방지를 위해 하나씩 처리
            """
        ).strip()
    if normalized in {"/status", "status", "상태"}:
        return gateway_status_text(command)
    if normalized in {"/stop", "stop", "중지"}:
        return stop_active_runs()
    if normalized in {"/new", "새대화", "reset", "/reset"}:
        if channel_id in sessions:
            sessions.pop(channel_id, None)
            save_sessions(sessions)
        return "이 채널의 대화 세션을 초기화했습니다. 다음 메시지는 새 대화로 시작합니다."
    return None


def build_claude_command(command: str, model: str, prompt: str, session_args: list[str]) -> list[str]:
    cmd = [
        command,
        "-p", prompt,
        "--dangerously-skip-permissions",
        "--append-system-prompt", SYSTEM_PROMPT,
        "--output-format", "text",
    ]
    if model:
        cmd.extend(["--model", model])
    cmd.extend(session_args)
    return cmd


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, cwd=ROOT, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=RUN_TIMEOUT_SECONDS, check=False,
    )


def run_claude_for_event(event: dict[str, Any], channel_id: str, values: dict[str, str],
                         command: str, sessions: dict[str, str]) -> str:
    enabled = values.get("SLACK_CLAUDE_EXEC_ENABLED", "true").lower() not in {"0", "false", "no"}
    if not enabled:
        return "Slack 게이트웨이가 메시지를 수신했습니다. 현재 Claude 실행은 비활성화되어 있습니다."

    model = values.get("SLACK_CLAUDE_MODEL", "")
    prompt = build_user_prompt(event, channel_id)
    mode = mode_for_event(event)

    existing = sessions.get(channel_id)
    new_session_id = None
    if existing:
        session_args = ["--resume", existing]
    else:
        new_session_id = str(uuid.uuid4())
        session_args = ["--session-id", new_session_id]

    cmd = build_claude_command(command, model, prompt, session_args)
    log_line(f"claude_start mode={mode} channel={channel_id} ts={event.get('ts', '')} resume={bool(existing)}")

    def execute() -> subprocess.CompletedProcess:
        if mode == "exclusive":
            with ClaudeRunLock():
                return _run(cmd)
        return _run(cmd)

    try:
        completed = execute()
        # If resume failed (stale/missing session), retry once as a fresh session.
        if existing and completed.returncode != 0 and "session" in (completed.stderr or "").lower():
            log_line(f"claude_resume_failed retry_fresh channel={channel_id}")
            new_session_id = str(uuid.uuid4())
            cmd = build_claude_command(command, model, prompt, ["--session-id", new_session_id])
            completed = execute()
    except ClaudeBusy:
        log_line(f"claude_busy channel={channel_id} ts={event.get('ts', '')}")
        return "현재 수정/실행 작업을 처리 중입니다. 질문은 동시에 가능하지만, 변경 작업은 끝난 뒤 다시 요청해 주세요."
    except subprocess.TimeoutExpired:
        log_line(f"claude_timeout channel={channel_id} ts={event.get('ts', '')}")
        return f"Claude 처리 시간이 {RUN_TIMEOUT_SECONDS // 60}분을 초과해 중단했습니다. 작업 범위를 줄여 다시 요청해 주세요."

    log_line(f"claude_end rc={completed.returncode} channel={channel_id} ts={event.get('ts', '')}")

    # Persist the session id on success so the conversation continues next time.
    if completed.returncode == 0 and new_session_id:
        sessions[channel_id] = new_session_id
        save_sessions(sessions)

    output = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    if completed.returncode != 0 and not output:
        return "Claude 실행이 실패했습니다.\n\n```text\n" + stderr[-1800:] + "\n```"
    if not output:
        return "Claude 실행은 완료됐지만 반환된 요약이 없습니다. 로그를 확인해 주세요."
    return output[-3500:]


def post_message(client: WebClient, channel: str, text: str, thread_ts: str | None = None) -> None:
    client.chat_postMessage(channel=channel, text=text[:3900], thread_ts=thread_ts)


def start_progress_updates(client: WebClient, channel: str, message_ts: str,
                           stop_event: threading.Event) -> threading.Thread:
    frames = ("|", "/", "-", "\\")

    def loop() -> None:
        started = time.time()
        idx = 0
        while not stop_event.wait(3):
            elapsed = int(time.time() - started)
            text = f"`working {frames[idx % len(frames)]}` Claude Code 처리 중... {elapsed}초"
            try:
                client.chat_update(channel=channel, ts=message_ts, text=text)
            except Exception as exc:  # noqa: BLE001 - progress must not fail the request.
                log_line(f"progress_update_error channel={channel} error={type(exc).__name__}")
            idx += 1

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread


def handle_socket_request(client: SocketModeClient, req: Any, values: dict[str, str],
                          command: str, bot_user_id: str, sessions: dict[str, str]) -> None:
    client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
    payload = req.payload or {}
    event = payload.get("event") or {}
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

    cmd_response = handle_gateway_command(event.get("text") or "", command, channel_id, sessions)
    if cmd_response is not None:
        post_message(web_client, channel_id, cmd_response, thread_ts)
        return

    progress_stop = threading.Event()
    progress_thread: threading.Thread | None = None
    try:
        progress = web_client.chat_postMessage(
            channel=channel_id,
            text="`working |` Claude Code 작업을 시작합니다...",
            thread_ts=thread_ts,
        )
        progress_ts = progress.get("ts")
        if progress_ts:
            progress_thread = start_progress_updates(web_client, channel_id, progress_ts, progress_stop)
        response = run_claude_for_event(event, channel_id, values, command, sessions)
        progress_stop.set()
        if progress_thread:
            progress_thread.join(timeout=2)
        if progress_ts:
            web_client.chat_update(channel=channel_id, ts=progress_ts, text="`done` Claude Code 처리가 완료됐습니다.")
        post_message(web_client, channel_id, response, thread_ts)
    except Exception as exc:  # noqa: BLE001 - gateway must keep running.
        progress_stop.set()
        log_line(f"event_error channel={channel_id} error={type(exc).__name__}")
        try:
            post_message(web_client, channel_id,
                         f"Slack 게이트웨이 처리 중 오류가 발생했습니다: `{type(exc).__name__}`", thread_ts)
        except Exception:
            pass


def run_check(values: dict[str, str], command: str) -> int:
    web = WebClient(token=values["SLACK_BOT_TOKEN"])
    auth = web.auth_test()
    print("auth_ok=", bool(auth.get("ok")))
    print("bot_user_id=", auth.get("user_id", ""))
    print("team=", auth.get("team", ""))
    print("claude_command=", command)
    print("claude_exists=", os.path.exists(command) or bool(shutil.which(command)))
    client = SocketModeClient(app_token=values["SLACK_APP_TOKEN"], web_client=web)
    url_response = client.issue_new_wss_url()
    print("socket_url_ok=", isinstance(url_response, str) and url_response.startswith("wss://"))
    print("allowed_user_ids=", ",".join(sorted(ALLOWED_USER_IDS)))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Slack Socket Mode gateway for Claude Code CLI")
    parser.add_argument("--check", action="store_true", help="verify Slack + claude readiness and exit")
    args = parser.parse_args()

    values = load_env_file()
    require_env(values)
    command = resolve_claude_command(values)

    if args.check:
        return run_check(values, command)

    web = WebClient(token=values["SLACK_BOT_TOKEN"])
    bot_user_id = web.auth_test().get("user_id", "")
    sessions = load_sessions()
    client = SocketModeClient(app_token=values["SLACK_APP_TOKEN"], web_client=web)
    client.socket_mode_request_listeners.append(
        lambda c, req: handle_socket_request(c, req, values, command, bot_user_id, sessions)
    )
    log_line(f"gateway_start bot={bot_user_id} claude={command}")
    client.connect()
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        log_line("gateway_stop_keyboard_interrupt")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
