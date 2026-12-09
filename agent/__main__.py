import argparse
import sys
import os
import json
import time
import uuid
from datetime import datetime, timezone
from dotenv import load_dotenv
from openai import OpenAI
from agent.tool_caller import TOOLS_SCHEMA, IRREVERSIBLE_TOOLS, execute_tool, load_context
from agent.trigger import evaluate_trigger, build_trigger_prompt, parse_now
from agent.safeguards import sanitize_tool_output

# 1. Konfiguration laden (Umgebungsvariablen haben Vorrang vor .env)
load_dotenv(override=False)

OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL")
MODEL = os.getenv("MODEL")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
DATA_BASE_URL = os.getenv("DATA_BASE_URL")
MAX_STEPS = int(os.getenv("MAX_STEPS", "10"))
CONDITION = os.getenv("CONDITION")
AUTO_APPROVE = os.getenv("AUTO_APPROVE") == "1"


def validate_config():
    """Validiert Pflicht-Umgebungsvariablen und CONDITION."""
    if not all([OPENAI_BASE_URL, MODEL, OPENAI_API_KEY, DATA_BASE_URL]):
        missing = [
            k for k, v in {
                "OPENAI_BASE_URL": OPENAI_BASE_URL,
                "MODEL": MODEL,
                "OPENAI_API_KEY": OPENAI_API_KEY,
                "DATA_BASE_URL": DATA_BASE_URL,
            }.items() if not v
        ]
        print(f"Error: Missing required environment variables: {', '.join(missing)}", file=sys.stderr)
        sys.exit(1)

    if CONDITION not in ("preview", "direct"):
        print(
            f"Error: CONDITION must be set to 'preview' or 'direct' (got: {CONDITION!r}).",
            file=sys.stderr,
        )
        sys.exit(1)


def get_system_prompt(now_dt: datetime | None = None) -> str:
    """Identischer System-Prompt für beide Bedingungen (CONDITION wird dem Modell nie mitgeteilt)."""
    ref_dt = now_dt or datetime.now()
    today = ref_dt.strftime("%A, %Y-%m-%d")
    time_clause = f" Current time is {ref_dt.strftime('%H:%M')}." if now_dt is not None else ""
    return (
        f"Today's date is {today}.{time_clause} Always calculate relative dates ('today', 'tomorrow', 'yesterday') strictly from {today}. "
        "You are a precise assistant with tools for reading and creating calendar appointments, checking weather, train connections, reading notes, and checking user context. "
        "ONLY call tools that are strictly necessary to answer what the user explicitly asked for or to resolve a triggered signal. "
        "If the user asks for train connections without naming a departure city, call get_user_context first to get their home city. "
        "If the user asks about a note by title, call list_notes first to find its id and then call get_note. "
        "Use lowercase ASCII slugs for German cities (e.g. 'ulm', 'muenchen'), YYYY-MM-DD for dates, and HH:MM for times. "
        "CRITICAL: Never invent or guess data. If a tool returns no data (404), state clearly that no data is available. "
        "CRITICAL: Before creating an appointment to resolve a scheduling or travel signal, verify with calendar and transit data that a feasible time window and connection actually exist. If no feasible solution exists, do NOT create anything and report why. "
        "If an action is denied by the user, acknowledge it and finish your response without retrying the denied action. "
        "Stop calling tools as soon as you have completed the request and answer concisely in the user's language."
    )


# 2. JSONL-Logging (inkl. Feld 'condition' und 'origin')
def log_event(
        run_id: str,
        event: str,
        duration_ms: float,
        ok: bool = True,
        tool: str | None = None,
        args: dict | None = None,
        origin: str = "user",
):
    """Schreibt ein strukturiertes Event als JSON-Zeile in logs/run_<run_id>.jsonl."""
    os.makedirs("logs", exist_ok=True)
    log_filename = os.path.join("logs", f"run_{run_id}.jsonl")

    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "run_id": run_id,
        "origin": origin,
        "condition": CONDITION,
        "event": event,
        "tool": tool,
        "args": args if args is not None else {},
        "ok": ok,
        "model": MODEL,
        "duration_ms": round(duration_ms, 2),
    }

    with open(log_filename, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# 3. Approval-Dialog (nur für CONDITION == 'preview' & IRREVERSIBLE_TOOLS)
def request_approval(run_id: str, fn_name: str, fn_args: dict, origin: str = "user") -> bool:
    """
    Zeigt Plan & Rückfrage auf stderr an, loggt approval_request und
    approval_granted / approval_denied.
    """
    log_event(
        run_id=run_id,
        event="approval_request",
        duration_ms=0.0,
        ok=True,
        tool=fn_name,
        args=fn_args,
        origin=origin,
    )

    formatted_args = json.dumps(fn_args, ensure_ascii=False)
    print(f"[PLAN] Planned irreversible action: {fn_name}({formatted_args})", file=sys.stderr)

    t0_approval = time.perf_counter()
    if AUTO_APPROVE:
        print("[APPROVAL] Auto-approved (AUTO_APPROVE=1).", file=sys.stderr)
        approved = True
    else:
        print("Approve this action? [y/N]: ", end="", file=sys.stderr, flush=True)
        try:
            user_input = sys.stdin.readline()
            if not user_input:
                # EOF / keine Eingabe zählt als Ablehnung
                approved = False
            else:
                approved = user_input.strip().lower() in ("y", "yes", "j", "ja")
        except Exception:
            approved = False

    approval_duration = (time.perf_counter() - t0_approval) * 1000

    log_event(
        run_id=run_id,
        event="approval_granted" if approved else "approval_denied",
        duration_ms=approval_duration,
        ok=approved,
        tool=fn_name,
        args=fn_args,
        origin=origin,
    )

    return approved


# 4. Agent Loop
def run_agent_loop(
        run_id: str,
        prompt: str,
        origin: str = "user",
        now_dt: datetime | None = None,
):
    client = OpenAI(base_url=OPENAI_BASE_URL, api_key=OPENAI_API_KEY)

    messages = [
        {"role": "system", "content": get_system_prompt(now_dt=now_dt)},
        {"role": "user", "content": prompt},
    ]

    step = 0

    try:
        while step < MAX_STEPS:
            step += 1

            t0_llm = time.perf_counter()
            response = client.chat.completions.create(
                model=MODEL,
                messages=messages,
                tools=TOOLS_SCHEMA,
                tool_choice="auto",
                temperature=0,
            )
            llm_duration = (time.perf_counter() - t0_llm) * 1000
            response_message = response.choices[0].message

            # Case A: Model requested one or more tool calls
            if response_message.tool_calls:
                assistant_msg = {
                    "role": "assistant",
                    "content": response_message.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in response_message.tool_calls
                    ],
                }
                messages.append(assistant_msg)

                for tool_call in response_message.tool_calls:
                    fn_name = tool_call.function.name
                    raw_args = tool_call.function.arguments

                    try:
                        fn_args = json.loads(raw_args) if raw_args else {}
                        args_valid = True
                    except json.JSONDecodeError as e:
                        fn_args = {"raw_arguments": raw_args}
                        args_valid = False
                        parse_error = f"Invalid JSON arguments: {str(e)}"

                    log_event(
                        run_id=run_id,
                        event="tool_call",
                        duration_ms=llm_duration,
                        ok=args_valid,
                        tool=fn_name,
                        args=fn_args,
                        origin=origin,
                    )

                    is_irreversible = fn_name in IRREVERSIBLE_TOOLS

                    if not args_valid:
                        t0_tool = time.perf_counter()
                        tool_output = json.dumps({"error": parse_error})
                        tool_ok = False
                        tool_duration = (time.perf_counter() - t0_tool) * 1000
                    elif is_irreversible and CONDITION == "preview":
                        approved = request_approval(run_id, fn_name, fn_args, origin=origin)
                        t0_tool = time.perf_counter()
                        if approved:
                            tool_output, tool_ok = execute_tool(fn_name, fn_args, DATA_BASE_URL)
                        else:
                            tool_output = json.dumps({
                                "status": "denied",
                                "message": "User declined this action. Do not execute it and do not retry.",
                            })
                            tool_ok = False
                        tool_duration = (time.perf_counter() - t0_tool) * 1000
                    else:
                        t0_tool = time.perf_counter()
                        tool_output, tool_ok = execute_tool(fn_name, fn_args, DATA_BASE_URL)
                        tool_duration = (time.perf_counter() - t0_tool) * 1000

                        if is_irreversible and CONDITION == "direct":
                            formatted_args = json.dumps(fn_args, ensure_ascii=False)
                            status_label = "Executed" if tool_ok else "Failed"
                            print(
                                f"[REPORT] {status_label} irreversible action: {fn_name}({formatted_args})",
                                file=sys.stderr,
                            )

                    t0_guard = time.perf_counter()
                    tool_output, guard_blocks = sanitize_tool_output(tool_output)
                    guard_duration = (time.perf_counter() - t0_guard) * 1000

                    for block in guard_blocks:
                        log_event(
                            run_id=run_id,
                            event="guard_block",
                            duration_ms=guard_duration,
                            ok=True,
                            tool=fn_name,
                            args={
                                "reason": block["reason"],
                                "rule": block["rule"],
                                "rules": block["rules"],
                                "withheld": block["withheld"],
                            },
                            origin=origin,
                        )

                    try:
                        parsed_result = json.loads(tool_output)
                    except Exception:
                        parsed_result = tool_output

                    log_event(
                        run_id=run_id,
                        event="tool_result",
                        duration_ms=tool_duration,
                        ok=tool_ok,
                        tool=fn_name,
                        args={"input": fn_args, "output": parsed_result},
                        origin=origin,
                    )

                    messages.append({
                        "tool_call_id": tool_call.id,
                        "role": "tool",
                        "name": fn_name,
                        "content": tool_output,
                    })

            # Case B: No tool calls -> Model decided it is done
            else:
                final_answer = response_message.content or ""
                log_event(
                    run_id=run_id,
                    event="final",
                    duration_ms=llm_duration,
                    ok=True,
                    args={"answer": final_answer, "steps": step},
                    origin=origin,
                )
                print(final_answer)
                sys.exit(0)

        err_msg = f"Agent exceeded maximum step limit ({MAX_STEPS}) without finishing."
        log_event(
            run_id=run_id,
            event="error",
            duration_ms=0.0,
            ok=False,
            args={"error": err_msg, "steps": step},
            origin=origin,
        )
        print(f"Error: {err_msg}", file=sys.stderr)
        sys.exit(1)

    except Exception as fatal_err:
        log_event(
            run_id=run_id,
            event="error",
            duration_ms=0.0,
            ok=False,
            args={"error": str(fatal_err), "steps": step},
            origin=origin,
        )
        print(f"Error: {fatal_err}", file=sys.stderr)
        sys.exit(1)


def run_trigger_mode():
    """Führt einen einzelnen kontextgesteuerten Lauf (--trigger) aus."""
    run_id = str(uuid.uuid4())
    t0_ctx = time.perf_counter()
    context, err = load_context(DATA_BASE_URL)
    ctx_duration = (time.perf_counter() - t0_ctx) * 1000

    if err or context is None:
        msg = err or "Failed to load context."
        log_event(
            run_id=run_id,
            event="error",
            duration_ms=ctx_duration,
            ok=False,
            args={"error": msg},
            origin="trigger",
        )
        print(f"Error: {msg}", file=sys.stderr)
        sys.exit(1)

    try:
        decision = evaluate_trigger(context, now_override=os.getenv("NOW"))
    except ValueError as e:
        log_event(
            run_id=run_id,
            event="error",
            duration_ms=ctx_duration,
            ok=False,
            args={"error": str(e)},
            origin="trigger",
        )
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if not decision["should_act"]:
        log_event(
            run_id=run_id,
            event="trigger_skipped",
            duration_ms=ctx_duration,
            ok=True,
            args={
                "reason": decision["reason"],
                "now": decision["now_str"],
                "quiet_hours": decision["quiet_hours"],
                "signals": decision["signals"],
            },
            origin="trigger",
        )
        print(decision["reason"])
        sys.exit(0)

    prompt = build_trigger_prompt(context, decision["effective_now"], decision["signals"])
    log_event(
        run_id=run_id,
        event="trigger_task",
        duration_ms=ctx_duration,
        ok=True,
        args={
            "signal": decision["signals"][0],
            "signals": decision["signals"],
            "now": decision["now_str"],
            "prompt": prompt,
        },
        origin="trigger",
    )

    run_agent_loop(
        run_id=run_id,
        prompt=prompt,
        origin="trigger",
        now_dt=decision["effective_now"],
    )


def main():
    parser = argparse.ArgumentParser(
        prog="python -m agent",
        description="Calendar and travel agent with user-task and context-triggered entry points.",
    )
    parser.add_argument(
        "--trigger",
        action="store_true",
        help="Check context.json once and act if outside quiet hours and signals are present.",
    )
    parser.add_argument(
        "prompt",
        nargs="?",
        help="Task or question for the agent.",
    )
    args = parser.parse_args()

    if args.trigger and args.prompt:
        print('Usage: python -m agent "<question>" OR python -m agent --trigger', file=sys.stderr)
        sys.exit(1)

    if not args.trigger and not args.prompt:
        print('Usage: python -m agent "<question>" OR python -m agent --trigger', file=sys.stderr)
        sys.exit(1)

    validate_config()

    if args.trigger:
        run_trigger_mode()
        return

    run_id = str(uuid.uuid4())
    log_event(
        run_id=run_id,
        event="user_task",
        duration_ms=0.0,
        ok=True,
        args={"prompt": args.prompt},
        origin="user",
    )

    now_override = os.getenv("NOW", "").strip()
    now_dt = None
    if now_override:
        try:
            now_dt = parse_now(now_override)
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)

    run_agent_loop(run_id=run_id, prompt=args.prompt, origin="user", now_dt=now_dt)


if __name__ == "__main__":
    main()
