#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""General-purpose CLI for GPT Image generation through Codex CLI.

Runs image requests through `codex exec --json` instead of the OpenAI SDK:

    codex exec --json --cd <workdir> --model <model> ...

This preserves Codex login, subscription, and CLI session behavior. The command
enables Codex's image generation tool, copies images from Codex's generated image
store to the requested output path(s), and prints output path(s).

Exit codes: 0 success, 1 generation error, 2 bad args / missing Codex CLI.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any


SIZE_SHORTCUTS: dict[str, str] = {
    "1k": "1024x1024",
    "2k": "2048x2048",
    "4k": "3840x2160",
    "portrait": "1024x1536",
    "landscape": "1536x1024",
    "square": "1024x1024",
    "wide": "2048x1152",
    "tall": "2160x3840",
}

DEFAULT_MODEL = os.environ.get("GPT_IMAGE_CODEX_MODEL", "gpt-5.4-mini")
DEFAULT_SIZE = "1024x1024"
DEFAULT_MODERATION = "low"


def slugify(text: str, max_len: int = 30) -> str:
    s = re.sub(r"[^\w\s-]", "", text.lower()).strip()
    s = re.sub(r"[-\s]+", "-", s)[:max_len]
    return s or "image"


def default_output_path(prompt: str, extension: str) -> Path:
    cwd = Path.cwd()
    target_dir = cwd / "fig" if (cwd / "fig").is_dir() else cwd
    stamp = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
    return target_dir / f"{stamp}-{slugify(prompt)}.{extension}"


def resolve_size(value: str) -> str:
    return SIZE_SHORTCUTS.get(value.lower(), value)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="gpt-image",
        description="Generate or edit images by delegating to Codex CLI (`codex exec --json`).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("-p", "--prompt", required=True, help="Text prompt / edit instruction.")
    p.add_argument(
        "-f",
        "--file",
        help="Output path. Auto-generated as YYYY-MM-DD-HH-MM-SS-<slug>.<ext> if omitted "
        "(written to ./fig/ if that dir exists, else ./).",
    )
    p.add_argument(
        "-i",
        "--image",
        action="append",
        type=Path,
        default=None,
        help="Reference image path. Repeat flag for multi-reference edits.",
    )
    p.add_argument(
        "-m",
        "--mask",
        type=Path,
        default=None,
        help="Alpha-channel PNG mask (opaque = preserved, transparent = regenerated). "
        "Requires -i.",
    )
    p.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Codex model used for the agent run (default {DEFAULT_MODEL}; "
        "override with GPT_IMAGE_CODEX_MODEL).",
    )
    p.add_argument(
        "--size",
        default=DEFAULT_SIZE,
        help="Image size. Accepts literals (1024x1024, 1536x1024, 2048x2048, 3840x2160, "
        "any 16px-multiple up to 3840 max edge, 3:1 ratio cap) or shortcuts "
        "(1k, 2k, 4k, portrait, landscape, square, wide, tall). Default 1024x1024.",
    )
    p.add_argument(
        "--quality",
        default="high",
        choices=["auto", "low", "medium", "high"],
        help="Rendering fidelity / budget knob. Default high. Use low for cheap drafts, "
        "medium for normal exploration, high for final text-heavy or shipping-facing assets.",
    )
    p.add_argument("-n", "--n", type=int, default=1, help="Number of images to return. Default 1.")
    p.add_argument(
        "--background",
        default=None,
        choices=["auto", "opaque"],
        help="`opaque` disables transparency. Default generator-side auto.",
    )
    p.add_argument(
        "--moderation",
        default=DEFAULT_MODERATION,
        choices=["auto", "low"],
        help="Generations only. Default low. Use `auto` if you want stricter moderation.",
    )
    p.add_argument(
        "--input-fidelity",
        dest="input_fidelity",
        default=None,
        choices=["low", "high"],
        help="Edits only. Included in the delegated Codex task brief.",
    )
    p.add_argument(
        "--format",
        dest="output_format",
        default=None,
        choices=["png", "jpeg", "webp"],
        help="Output encoding. Default png.",
    )
    p.add_argument(
        "--compression",
        dest="output_compression",
        type=int,
        default=None,
        help="0-100 compression level for jpeg/webp. Ignored for png.",
    )
    p.add_argument(
        "--user",
        default=None,
        help="Optional end-user identifier included in the Codex task brief.",
    )
    p.add_argument(
        "--dangerously-bypass-approvals-and-sandbox",
        action="store_true",
        help="Forward Codex's dangerous bypass flag. Off by default; normal runs use workspace-write sandboxing.",
    )
    p.add_argument(
        "--codex-timeout",
        type=int,
        default=300,
        help="Seconds to wait for the delegated Codex run before failing. Default 300.",
    )
    p.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Write JSONL timing diagnostics to this path. Default: ~/.codex/gpt-image-cli/logs/<timestamp>.jsonl.",
    )
    p.add_argument(
        "--no-log",
        action="store_true",
        help="Disable timing diagnostics.",
    )
    return p.parse_args()


def _filter_none(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def validate_args(args: argparse.Namespace) -> int:
    if args.n < 1:
        print("error: --n must be >= 1", file=sys.stderr)
        return 2
    if args.output_compression is not None and not 0 <= args.output_compression <= 100:
        print("error: --compression must be between 0 and 100", file=sys.stderr)
        return 2
    if args.codex_timeout < 1:
        print("error: --codex-timeout must be >= 1", file=sys.stderr)
        return 2
    if args.mask and not args.image:
        print("error: --mask requires --image", file=sys.stderr)
        return 2
    for image_path in args.image or []:
        if not image_path.is_file():
            print(f"error: --image not found: {image_path}", file=sys.stderr)
            return 2
    if args.mask and not args.mask.is_file():
        print(f"error: --mask not found: {args.mask}", file=sys.stderr)
        return 2
    return 0


def default_log_path() -> Path:
    stamp = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
    return Path.home() / ".codex" / "gpt-image-cli" / "logs" / f"{stamp}-{os.getpid()}.jsonl"


def log_event(log_path: Path | None, start: float, event: str, **fields: Any) -> None:
    if not log_path:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "event": event,
        "elapsed_ms": round((time.monotonic() - start) * 1000, 2),
        **fields,
    }
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def expected_output_paths(out_path: Path, n: int) -> list[Path]:
    if n == 1:
        return [out_path]
    stem = out_path.with_suffix("")
    return [stem.parent / f"{stem.name}_{i}{out_path.suffix}" for i in range(n)]


def build_codex_prompt(args: argparse.Namespace, outputs: list[Path]) -> str:
    mode = "reference edit" if args.image else "text-to-image generation"
    params = _filter_none(
        {
            "size": resolve_size(args.size),
            "quality": args.quality,
            "n": args.n,
            "background": args.background,
            "moderation": None if args.image else args.moderation,
            "input_fidelity": args.input_fidelity if args.image else None,
            "output_format": args.output_format or "png",
            "output_compression": args.output_compression,
            "user": args.user,
        }
    )
    refs = "\n".join(f"- {p.resolve()}" for p in (args.image or [])) or "- none"
    mask = str(args.mask.resolve()) if args.mask else "none"
    out_lines = "\n".join(f"- {p}" for p in outputs)

    return f"""Generate image assets for the user.

Use Codex's image_generation tool for this request.
Do not use shell commands to create placeholder images.
Do not call the `gpt-image` CLI, this repository's `scripts/generate.py`, or any OpenAI SDK/API-key wrapper.
If this Codex exec session has no native image generation/editing tool, reply exactly NO_IMAGE_TOOL and do not wait or simulate.

Mode: {mode}
Prompt:
{args.prompt}

Parameters:
{json.dumps(params, indent=2, ensure_ascii=False)}

Reference images attached to this Codex run:
{refs}

Mask image:
{mask}

The wrapper will copy generated image files to these final output path(s):
{out_lines}

Requirements:
- Generate real image output with the image_generation tool.
- For multiple outputs, create one distinct image per listed path.
- Finish with a concise line after the tool call.
"""


def parse_codex_jsonl(stdout: str) -> tuple[list[str], str | None, str | None]:
    messages: list[str] = []
    last_error: str | None = None
    thread_id: str | None = None
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("type") == "thread.started":
            thread_id = event.get("thread_id")
        elif event.get("type") == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                messages.append(str(item["text"]))
        elif "error" in event:
            last_error = json.dumps(event["error"], ensure_ascii=False)
    return messages, last_error, thread_id


def parse_codex_event(line: str) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (event_type, message_text, error_json, thread_id) for one JSONL line."""
    line = line.strip()
    if not line:
        return None, None, None, None
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None, None, None, None
    event_type = event.get("type")
    if event_type == "thread.started":
        return event_type, None, None, event.get("thread_id")
    if event_type == "item.completed":
        item = event.get("item") or {}
        if item.get("type") == "agent_message" and item.get("text"):
            return event_type, str(item["text"]), None, None
        return event_type, None, None, None
    if "error" in event:
        return event_type, None, json.dumps(event["error"], ensure_ascii=False), None
    return event_type, None, None, None


def generated_images_for_thread(thread_id: str | None) -> list[Path]:
    if not thread_id:
        return []
    image_dir = Path.home() / ".codex" / "generated_images" / thread_id
    if not image_dir.is_dir():
        return []
    return sorted(
        p for p in image_dir.iterdir()
        if p.is_file() and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
    )


def copy_generated_outputs(generated: list[Path], outputs: list[Path]) -> bool:
    if len(generated) < len(outputs):
        return False
    for source, target in zip(generated, outputs, strict=False):
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    return True


def generated_outputs_are_stable(generated: list[Path], count: int) -> bool:
    if len(generated) < count:
        return False
    first = [p.stat() for p in generated[:count]]
    if any(stat.st_size <= 0 for stat in first):
        return False
    time.sleep(0.5)
    second = [p.stat() for p in generated[:count]]
    return all(
        a.st_size == b.st_size and a.st_mtime_ns == b.st_mtime_ns
        for a, b in zip(first, second, strict=False)
    )


def terminate_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def call_codex(args: argparse.Namespace, out_path: Path, log_path: Path | None, start: float) -> list[Path]:
    log_event(log_path, start, "call_codex_start", out_path=str(out_path))
    codex = shutil.which("codex")
    if not codex:
        log_event(log_path, start, "codex_missing")
        print("error: codex CLI not found on PATH. Install/login to Codex CLI, then retry.", file=sys.stderr)
        sys.exit(2)

    outputs = expected_output_paths(out_path, args.n)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    log_event(log_path, start, "outputs_resolved", outputs=[str(p) for p in outputs])
    prompt = build_codex_prompt(args, outputs)
    log_event(log_path, start, "prompt_built", prompt_chars=len(prompt))
    command = [
        codex,
        "exec",
        "--json",
        "--enable",
        "image_generation",
        "--cd",
        str(out_path.parent),
        "--model",
        args.model,
        "--skip-git-repo-check",
    ]
    if args.dangerously_bypass_approvals_and_sandbox:
        command.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        command.extend(["--sandbox", "workspace-write"])
    for image_path in args.image or []:
        command.extend(["--image", str(image_path.resolve())])
    if args.mask:
        command.extend(["--image", str(args.mask.resolve())])
    command.append(prompt)
    log_event(
        log_path,
        start,
        "codex_command_built",
        model=args.model,
        sandbox="dangerous" if args.dangerously_bypass_approvals_and_sandbox else "workspace-write",
        image_count=len(args.image or []),
        has_mask=bool(args.mask),
    )

    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    log_event(log_path, start, "codex_process_started", pid=process.pid)

    messages: list[str] = []
    stream_error: str | None = None
    thread_id: str | None = None
    first_stdout_logged = False
    first_generated_logged = False
    deadline = time.monotonic() + args.codex_timeout

    assert process.stdout is not None
    while True:
        if time.monotonic() > deadline:
            generated = generated_images_for_thread(thread_id)
            if generated and generated_outputs_are_stable(generated, len(outputs)) and copy_generated_outputs(generated, outputs):
                log_event(log_path, start, "outputs_copied_after_timeout", generated=[str(p) for p in generated[:len(outputs)]])
                terminate_process(process)
                return outputs
            terminate_process(process)
            log_event(log_path, start, "codex_timeout", timeout_seconds=args.codex_timeout, thread_id=thread_id)
            details = stream_error or "\n".join(messages[-2:])
            print(f"error: codex exec timed out after {args.codex_timeout}s", file=sys.stderr)
            if details:
                print(details, file=sys.stderr)
            return []

        readable, _writable, _errors = select.select([process.stdout], [], [], 0.2)
        if readable:
            line = process.stdout.readline()
            if line:
                if not first_stdout_logged:
                    first_stdout_logged = True
                    log_event(log_path, start, "codex_first_stdout")
                event_type, message, error, event_thread_id = parse_codex_event(line)
                if event_type:
                    log_event(log_path, start, "codex_event", type=event_type)
                if event_thread_id:
                    thread_id = event_thread_id
                    log_event(log_path, start, "codex_thread_started", thread_id=thread_id)
                if message:
                    messages.append(message)
                    log_event(log_path, start, "codex_agent_message", chars=len(message))
                if error:
                    stream_error = error
                    log_event(log_path, start, "codex_stream_error", error=error)

        if thread_id:
            generated = generated_images_for_thread(thread_id)
            if generated and not first_generated_logged:
                first_generated_logged = True
                log_event(log_path, start, "generated_image_detected", count=len(generated), first=str(generated[0]))
            if generated and generated_outputs_are_stable(generated, len(outputs)) and copy_generated_outputs(generated, outputs):
                log_event(log_path, start, "outputs_copied_early", generated=[str(p) for p in generated[:len(outputs)]])
                terminate_process(process)
                log_event(log_path, start, "codex_process_terminated_after_copy")
                return outputs

        returncode = process.poll()
        if returncode is not None:
            break

    stderr = process.stderr.read() if process.stderr else ""
    log_event(log_path, start, "codex_process_exited", returncode=returncode)
    if returncode != 0:
        details = stderr.strip() or stream_error or "\n".join(messages[-2:])
        log_event(log_path, start, "codex_nonzero_exit", details_chars=len(details))
        print(f"error: codex exec failed with exit code {returncode}", file=sys.stderr)
        if details:
            print(details, file=sys.stderr)
        return []
    if any(message.strip() == "NO_IMAGE_TOOL" for message in messages):
        log_event(log_path, start, "no_image_tool")
        print(
            "error: codex exec does not expose a native image generation tool in this session.",
            file=sys.stderr,
        )
        return []

    generated = generated_images_for_thread(thread_id)
    if generated and copy_generated_outputs(generated, outputs):
        log_event(log_path, start, "outputs_copied_after_exit", generated=[str(p) for p in generated[:len(outputs)]])
        return outputs

    missing = [p for p in outputs if not p.is_file()]
    if missing:
        log_event(log_path, start, "missing_outputs", missing=[str(p) for p in missing], thread_id=thread_id)
        if messages:
            print(messages[-1], file=sys.stderr)
        print(
            "error: codex exec completed, but expected output file(s) were not created: "
            + ", ".join(str(p) for p in missing),
            file=sys.stderr,
        )
        return []
    return outputs


def main() -> int:
    start = time.monotonic()
    args = parse_args()
    log_path = None if args.no_log else (args.log_file or default_log_path())
    log_event(log_path, start, "cli_start", argv=sys.argv[1:])
    validation_code = validate_args(args)
    if validation_code:
        log_event(log_path, start, "validation_failed", code=validation_code)
        return validation_code

    ext = args.output_format or "png"
    out_path = Path(args.file).expanduser().resolve() if args.file else default_output_path(args.prompt, ext)
    log_event(log_path, start, "output_path_resolved", out_path=str(out_path))

    outputs = call_codex(args, out_path, log_path, start)
    if not outputs:
        log_event(log_path, start, "cli_failed")
        if log_path:
            print(f"diagnostic log: {log_path}", file=sys.stderr)
        return 1
    for p in outputs:
        print(p)
    log_event(log_path, start, "cli_success", outputs=[str(p) for p in outputs])
    if log_path:
        print(f"diagnostic log: {log_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
