import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path.home() / ".local/share/ai-bot-browser"))
import bot_browser  # noqa: E402  共用模組，只引用不修改

BRAVE_TOOLS = ["browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_find",
               "browser_click", "browser_type", "browser_press_key", "browser_wait_for",
               "browser_tabs", "browser_close"]
BRAVE_BLOCKED = ["browser_file_upload", "browser_drop", "browser_evaluate", "browser_run_code_unsafe",
                 "browser_take_screenshot", "browser_network_requests", "browser_network_request",
                 "browser_console_messages", "browser_fill_form", "browser_select_option",
                 "browser_drag", "browser_hover", "browser_handle_dialog", "browser_resize",
                 "browser_emulate_media"]
MAX_OUTPUT = 512 * 1024


class ProviderFailed(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def run_process(cmd, stdin_text, cwd, timeout):
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                cwd=cwd, start_new_session=True)
    except OSError:
        raise ProviderFailed("LAUNCH_ERROR")

    def kill():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def feed():
        try:
            proc.stdin.write(stdin_text.encode())
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    timed_out = threading.Event()
    timer = threading.Timer(timeout, lambda: (timed_out.set(), kill()))
    timer.start()
    threading.Thread(target=feed, daemon=True).start()
    try:
        data = proc.stdout.read(MAX_OUTPUT + 1)
        if len(data) > MAX_OUTPUT:
            kill()
            raise ProviderFailed("OUTPUT_TOO_LARGE")
        proc.wait()
    finally:
        timer.cancel()
        kill()  # 正常結束後仍要殺整個程序群組，MCP、Brave 子程序可能殘留
        proc.stdout.close()
        proc.wait()
    if timed_out.is_set():
        raise ProviderFailed("TIMEOUT")
    return proc.returncode, data.decode("utf-8", errors="replace")


def claude_cmd():
    return ["claude", "-p", "--output-format", "json", "--tools", "",
            "--no-session-persistence", "--disable-slash-commands", "--setting-sources", "",
            *bot_browser.claude_options(blocked_tools=[f"mcp__brave__{t}" for t in BRAVE_BLOCKED]),
            "--allowedTools", *[f"mcp__brave__{t}" for t in BRAVE_TOOLS]]


def codex_cmd(out_file):
    opts = bot_browser.codex_options()
    flags = []
    for flag, value in zip(opts[::2], opts[1::2]):
        if not value.startswith("mcp_servers.brave.disabled_tools="):
            flags += [flag, value]
    extra = {"mcp_servers.brave.enabled_tools": BRAVE_TOOLS, "mcp_servers.brave.disabled_tools": BRAVE_BLOCKED,
             "features.shell_tool": False, "approval_policy": "never"}
    for k, v in extra.items():
        flags += ["-c", f"{k}={json.dumps(v)}"]
    return ["codex", "exec", "--ignore-user-config", "--skip-git-repo-check", "-s", "read-only",
            "--output-last-message", str(out_file), *flags, "-"]


def parse_claude(out):
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        raise ProviderFailed("PROTOCOL_ERROR")
    if not isinstance(data, dict) or data.get("type") != "result" or not isinstance(data.get("result"), str):
        raise ProviderFailed("PROTOCOL_ERROR")
    if data.get("is_error"):
        raise ProviderFailed("REPORTED_ERROR")
    if not data["result"].strip():
        raise ProviderFailed("EMPTY")
    return data["result"]


def run_claude(prompt, timeout):
    with tempfile.TemporaryDirectory(prefix="brief-claude-") as cwd:
        rc, out = run_process(claude_cmd(), prompt, cwd, timeout)
    if rc != 0:
        raise ProviderFailed("EXIT_ERROR")
    return parse_claude(out)


def run_codex(prompt, timeout):
    with tempfile.TemporaryDirectory(prefix="brief-codex-") as cwd:
        out_file = Path(cwd) / "last-message.txt"
        rc, _ = run_process(codex_cmd(out_file), prompt, cwd, timeout)
        if rc != 0:
            raise ProviderFailed("EXIT_ERROR")
        if out_file.exists() and out_file.stat().st_size > MAX_OUTPUT:
            raise ProviderFailed("OUTPUT_TOO_LARGE")
        try:
            text = out_file.read_text(encoding="utf-8") if out_file.exists() else ""
        except (OSError, UnicodeDecodeError):
            raise ProviderFailed("PROTOCOL_ERROR")
    if not text.strip():
        raise ProviderFailed("EMPTY")
    return text
