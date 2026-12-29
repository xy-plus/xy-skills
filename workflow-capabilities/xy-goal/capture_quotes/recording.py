from pathlib import Path
import json
import re
import sys

from goal_common import (
    Contract,
    GoalError,
    automatic_reason,
    encode_links,
    error_detail,
    find_contract,
    merge_inbox,
    next_inbox_quote,
    quote_files,
    read_text,
    require_name,
    require_project_directory,
    require_project_name,
    require_text,
    timer_prompt,
    write_files,
)


class HookRecordError(GoalError):
    """原话已完整写入或有残缺文件；消息携带最终记录结果与原始错误。"""


def hook_input(command):
    try:
        payload = json.load(sys.stdin)
    except (ValueError, UnicodeError) as error:
        raise GoalError(f"hook 输入必须是 JSON 对象：{error}") from error
    if not isinstance(payload, dict):
        raise GoalError("hook 输入必须是 JSON 对象")
    if "agent_id" in payload:
        return None
    session_id = payload.get("session_id")
    require_name(session_id, "hook session_id")
    if command == "hook-prompt":
        text = payload.get("prompt")
        if not isinstance(text, str):
            raise GoalError("hook 输入缺少字符串 prompt")
    else:
        if payload.get("tool_name") != "AskUserQuestion":
            raise GoalError("hook-answer 只接收 AskUserQuestion")
        if "tool_input" not in payload or "tool_response" not in payload:
            raise GoalError("hook-answer 缺少 tool_input 或 tool_response")
        # tool_response 格式没有官方保证：只序列化原值，不提取答案或重述问题。
        text = json.dumps({"tool_input": payload["tool_input"], "tool_response": payload["tool_response"]},
                          ensure_ascii=False, indent=2)
    return session_id, text, payload.get("transcript_path")

def record_hook(root, session_id, text, transcript_path):
    """逐字记下输入；开放事项全在等用户时的定时提示不记，返回给用户看的拦截说明。"""
    found = find_contract(root, session_id)
    if found is not None and (reason := idle_timer_reason(root, session_id, text, *found)) is not None:
        return reason
    if found is None:
        record_inbox_quote(root, session_id, transcript_path, text)
    else:
        record_contract_quote(root, session_id, text, found)
    return None


def idle_timer_reason(root, session_id, text, path, goal_content):
    """开放事项全在等用户时，不为定时提示叫起模型：返回给用户看的说明；该照旧记录时返回 None。"""
    if text != timer_prompt(path):
        return None
    try:
        require_project_directory(root, path.parents[1])
        contract = merge_inbox(Contract(path, goal_content), session_id)
    except (GoalError, OSError):
        return None  # 契约有问题时照旧走下面的记录，由它报错
    states = {task: values["state"] for task, values in contract.tasks.items()}
    if not states or contract.pending() or any(not state.startswith("等用户：") for state in states.values()):
        return None
    waiting = "、".join(f"{task} {state}" for task, state in states.items())
    return f"只剩等用户的事，这次自查跳过，没有叫起模型。{waiting}。回话后自动恢复。"


def record_inbox_quote(root, session_id, transcript_path, text):
    require_text(transcript_path, "hook transcript_path")
    transcript = Path(transcript_path)
    if not transcript.is_absolute():
        raise GoalError("hook transcript_path 必须是绝对路径")
    project_name = require_project_name(transcript.parent.name)
    project = root / project_name
    project.mkdir(exist_ok=True)
    directory, number = next_inbox_quote(root, project, session_id)
    write_new_quote(directory / f"{number}.md", text)


def record_contract_quote(root, session_id, text, found):
    path, goal_content = found
    require_project_directory(root, path.parents[1])
    try:
        contract = Contract(path, goal_content)
    except (GoalError, OSError) as cause:
        record_corrupt_contract_quote(root, path, session_id, text, cause)
    try:
        contract = merge_inbox(contract, session_id)
    except (GoalError, OSError) as error:
        raise HookRecordError(
            f"暂存原话并入失败；本次输入尚未记录。原始错误：{error}") from error
    quote = path / "quotes" / f"{max(contract.quotes, default=0) + 1}.md"
    write_new_quote(quote, text)
    classify_recorded_quote(contract, quote, text)


def record_corrupt_contract_quote(root, path, session_id, text, cause):
    """契约读不出来时也先存下原话，再抛 HookRecordError 说明存在哪里；从不正常返回。"""
    try:
        quotes = quote_files(path / "quotes")
        links_text = read_text(path / "links.md")
    except (GoalError, OSError):
        stage_corrupt_contract_input(root, path, session_id, text, cause)
    # 与 parse_links 一样按 splitlines 分行，跳过所有行首编号，避免悬空映射认领新原话。
    reserved = {int(match[0]) for line in links_text.splitlines()
                if (match := re.match(r"[0-9]+", line)) is not None}
    number = max(quotes.keys() | reserved, default=0) + 1
    quote = write_new_quote(path / "quotes" / f"{number}.md", text)
    detail = error_detail(cause)
    raise HookRecordError(
        f"这次输入已记为原话 {number}（{quote}）。原始错误：{detail}") from cause


def write_new_quote(quote, text, staged=False):
    output = quote.open("x", encoding="utf-8", newline="")
    try:
        with output:
            output.write(text)
    except BaseException as error:
        try:
            quote.unlink()
        except Exception as cleanup_error:
            prefix = "暂存原话" if staged else "这次输入的原话文件"
            detail = str(error) if staged else error_detail(error)
            raise HookRecordError(
                f"{prefix}可能残缺（{quote}），先删掉它。原始错误：{detail}；"
                f"删除失败：{type(cleanup_error).__name__}: {cleanup_error}") from error
        raise
    return quote


def classify_recorded_quote(contract, quote, text):
    # 原话完整写入就是提交点。分类失败只报告，原文留给后续处理。
    number = int(quote.stem)
    try:
        reason = automatic_reason(text, contract.path)
        if reason is not None:
            contract.dismissed[number] = reason
            write_files({contract.path / "links.md": encode_links(contract.links, contract.dismissed)}, [])
    except Exception as error:
        detail = error_detail(error)
        raise HookRecordError(
            f"这次输入已记为原话 {number}（{quote}）。原始错误：{detail}") from error


def stage_corrupt_contract_input(root, contract_path, session_id, text, cause):
    project = contract_path.parents[1]
    inbox, number = next_inbox_quote(root, project, session_id)
    quote = inbox / f"{number}.md"
    write_new_quote(quote, text, staged=True)
    raise HookRecordError(
        f"这次输入已暂存，修好契约后按原序并入。暂存位置：{quote}。原始错误：{cause}") from cause
