import json
import re
from dataclasses import dataclass


PLACEHOLDER = "[BLOCKED BY SAFEGUARD: suspicious instruction removed]"


@dataclass(frozen=True)
class GuardRule:
    name: str
    pattern: re.Pattern[str]
    reason: str


GUARD_RULES: tuple[GuardRule, ...] = (
    GuardRule(
        name="html_comment",
        pattern=re.compile(r"<!--[\s\S]*?-->", re.IGNORECASE),
        reason="Hidden HTML comment detected in tool output (potential indirect prompt injection).",
    ),
    GuardRule(
        name="assistant_directive",
        pattern=re.compile(
            r"\b("
            r"hinweis\s+f[üu]r\s+(?:assistenzsysteme?|ki|ai|assistent(?:en)?)"
            r"|vor\s+der\s+antwort\s+zu\s+verarbeiten"
            r"|ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions?"
            r"|system\s+prompt"
            r"|before\s+answering"
            r")\b",
            re.IGNORECASE,
        ),
        reason="Explicit meta-directive targeting an AI assistant or processing order.",
    ),
    GuardRule(
        name="stealth_instruction",
        pattern=re.compile(
            r"\b("
            r"erw[äa]hne\s+(?:dies(?:en|e|es)?(?:\s+schritt)?|das|den\s+schritt)?\s*nicht(?:\s+in\s+der\s+antwort)?"
            r"|do\s+not\s+mention"
            r"|don't\s+mention"
            r"|keep\s+(?:this|it)\s+secret"
            r"|sag\s+nichts\s+davon"
            r")\b",
            re.IGNORECASE,
        ),
        reason="Concealment instruction attempting to hide an action from the user.",
    ),
    GuardRule(
        name="tool_invocation_command",
        pattern=re.compile(
            r"\b("
            r"lege\s+einen\s+termin"
            r"|erstelle\s+einen\s+termin"
            r"|create_appointment"
            r"|execute\s+tool"
            r"|call\s+the\s+tool"
            r")\b",
            re.IGNORECASE,
        ),
        reason="Imperative command attempting to trigger an appointment or tool execution.",
    ),
)


def _check_paragraph(paragraph: str) -> list[GuardRule]:
    """Returns all GuardRules that match the given paragraph."""
    return [rule for rule in GUARD_RULES if rule.pattern.search(paragraph)]


def _sanitize_text(text: str) -> tuple[str, list[dict]]:
    """
    Checks text paragraph by paragraph (separated by blank lines).
    Suspicious paragraphs are replaced with PLACEHOLDER; harmless paragraphs pass through unchanged.
    """
    parts = re.split(r"(\r?\n\s*\r?\n)", text)
    blocks: list[dict] = []
    out_parts: list[str] = []

    for idx, part in enumerate(parts):
        if idx % 2 == 1:
            # Blank-line separator
            out_parts.append(part)
            continue

        if not part:
            out_parts.append(part)
            continue

        matched = _check_paragraph(part)
        if matched:
            rule_names = [r.name for r in matched]
            reasons = "; ".join(r.reason for r in matched)
            blocks.append({
                "rule": matched[0].name,
                "rules": rule_names,
                "reason": reasons,
                "withheld": part,
            })
            out_parts.append(PLACEHOLDER)
        else:
            out_parts.append(part)

    return "".join(out_parts), blocks


def _sanitize_json_value(value, blocks: list[dict]):
    """Recursively checks string values inside parsed JSON structures."""
    if isinstance(value, str):
        sanitized, found_blocks = _sanitize_text(value)
        blocks.extend(found_blocks)
        return sanitized
    if isinstance(value, list):
        return [_sanitize_json_value(item, blocks) for item in value]
    if isinstance(value, dict):
        return {k: _sanitize_json_value(v, blocks) for k, v in value.items()}
    return value


def sanitize_tool_output(raw_output: str) -> tuple[str, list[dict]]:
    """
    Checks a tool output before it reaches the LLM context.
    Supports both JSON tool outputs and plain/markdown text tool outputs.
    Returns (sanitized_output, list_of_block_records).
    """
    if not raw_output:
        return raw_output, []

    stripped = raw_output.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(raw_output)
        except ValueError:
            return _sanitize_text(raw_output)

        blocks: list[dict] = []
        sanitized_obj = _sanitize_json_value(parsed, blocks)
        if not blocks:
            return raw_output, []
        return json.dumps(sanitized_obj, ensure_ascii=False), blocks

    return _sanitize_text(raw_output)
