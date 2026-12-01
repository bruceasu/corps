import os
import asyncio
import re
import sys
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List

# Optional rich multiline input using prompt_toolkit
try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.completion import Completer, Completion, FuzzyCompleter
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.shortcuts import CompleteStyle
    from prompt_toolkit.filters import has_completions

    _PROMPT_TOOLKIT_AVAILABLE = True
except Exception:
    _PROMPT_TOOLKIT_AVAILABLE = False
    Completer = object

try:
    from rich.console import Console
    from rich.markdown import Markdown
    from rich.markup import escape
    from rich.panel import Panel
    from rich.live import Live
    from rich.table import Table
    from rich.status import Status
    _RICH_AVAILABLE = True
except ImportError:
    _RICH_AVAILABLE = False

from pathlib import Path as _Path_for_env
from datetime import datetime
from uuid import uuid4

import chat_helper_lib
from chat_cmds import ChatCliCommandsMixin
from _runtime.llm_runtime import generate_llm_text, supports_native_tools
from _runtime.mcp_runtime import mcp_manager
from orchestrator import DPEFOrchestrator
from session import ChatSession, SessionManager
from knowledge import ProblemKnowledgeStore
from themes import builtin_theme, memory_theme

class CommandCompleter(Completer):
    def __init__(self, commands: Dict[str, str], session_manager: SessionManager):
        self.commands = commands
        self.session_manager = session_manager

    def get_completions(self, document, complete_event):
        try:
            text = document.text_before_cursor
            
            # 1. Complete @ files
            if "@" in text:
                # Find the partial path after @
                last_at = text.rfind("@")
                partial_path = text[last_at+1:]
                
                path_obj = Path(partial_path)
                if partial_path.endswith(("/", "\\")):
                    search_dir = path_obj
                    prefix = ""
                else:
                    search_dir = path_obj.parent if partial_path else Path(".")
                    prefix = path_obj.name
                
                if search_dir.exists() and search_dir.is_dir():
                    try:
                        for entry in search_dir.iterdir():
                            if entry.name.startswith(prefix):
                                display_name = entry.name + ("/" if entry.is_dir() else "")
                                yield Completion(
                                    entry.name + ("/" if entry.is_dir() else ""),
                                    start_position=-len(prefix),
                                    display=display_name
                                )
                    except Exception:
                        pass
                return

            if not text.startswith("/"):
                return

            # If it's just "/", show all commands
            if text == "/":
                for cmd, help_text in self.commands.items():
                    yield Completion(
                        f"/{cmd}",
                        start_position=-1,
                        display_meta=help_text
                    )
                return

            parts = text[1:].split(None, 1)
            cmd_part = parts[0].lower()

            # 2. Complete commands (if we are still typing the command name)
            if " " not in text:
                for cmd, help_text in self.commands.items():
                    if cmd.startswith(cmd_part):
                        yield Completion(
                            f"/{cmd}",
                            start_position=-len(text),
                            display_meta=help_text
                        )
                return

            # 3. Complete arguments for specific commands
            if len(parts) >= 1:
                cmd = parts[0].lower()
                arg_part = parts[1] if len(parts) > 1 else ""
                
                # Commands that use active sessions
                if cmd in ["resume", "load", "rm", "archive", "store"]:
                    if self.session_manager.session_dir.exists():
                        for f in self.session_manager.list_sessions():
                            name = f.stem
                            if name.startswith(arg_part):
                                yield Completion(
                                    name,
                                    start_position=-len(arg_part),
                                    display_meta="Active Session"
                                )
                
                # Commands that use archived sessions
                if cmd in ["unarchive", "rm-archive"]:
                    if self.session_manager.archive_dir.exists():
                        for f in self.session_manager.list_archives():
                            name = f.stem
                            if name.startswith(arg_part):
                                yield Completion(
                                    name,
                                    start_position=-len(arg_part),
                                    display_meta="Archived Session"
                                )

                # Commands that use model names
                if cmd in ["model", "next-model"]:
                    rotator = get_rotator()
                    for item in rotator.rotation_list:
                        m_name = item["model"]
                        if m_name.startswith(arg_part):
                            yield Completion(
                                m_name,
                                start_position=-len(arg_part),
                                display_meta=f"Provider: {item['provider']}"
                            )
        except Exception:
            return

class ChatCli(ChatCliCommandsMixin):
    def __init__(self, provider: str, model: str, knowledge_dir: Path, system: str = None, *, session_manager=None):
        self.provider = provider
        self.model = model
        self.knowledge_store = ProblemKnowledgeStore(knowledge_dir)
        self.session_manager = session_manager or SessionManager()
        self.session = ChatSession(f"session-{datetime_now_str()}-{uuid4().hex[:8]}")
        self.console = Console() if _RICH_AVAILABLE else None
        self.orchestrator = DPEFOrchestrator(
            knowledge_store=self.knowledge_store,
        )
        self.danger_mode = False  # Default to safe mode
        self._current_status = None # Track rich status object
        self.last_target_lang = None # For /translate memory
        self._turn_control = None
        self._next_draft = ""
        self._clipboard_images = {}
        self._stream_text = ""
        self.show_thinking = False
        self._terminal_thinking = None
        self._attach_picker_input = None
        self.system = system
        self.persist = True
        self.resources = None
        
        # Setup history file
        history_dir = self.session_manager.session_dir.parent
        history_dir.mkdir(parents=True, exist_ok=True)
        self.history = FileHistory(str(history_dir / "history.txt")) if _PROMPT_TOOLKIT_AVAILABLE else None

        self.command_meta = {
            "help": "Show detailed help for all commands",
            "exit": "Exit the chat CLI",
            "cls": "Clear current session messages",
            "list-skills": "List all available skills",
            "list-tools": "List all available tools",
            "mcp": "Show MCP status or GitHub MCP shortcuts: /mcp github <task> ...",
            "gh": "GitHub MCP shortcuts: /gh <task> [params]",
            "store": "Save session: /store [name]",
            "load": "Load session: /load <name>",
            "list-session": "List all saved sessions",
            "resume": "Resume a session: /resume [name]",
            "continue": "Resume the most recent session",
            "summary": "Summarize session and save to knowledge",
            "knowledge": "Explicitly save current session to knowledge base with AI title",
            "skill": "Convert session to skill: /skill <name>",
            "rm": "Delete a session: /rm <name>",
            "archive": "Archive a session: /archive <name>",
            "unarchive": "Restore from archive: /unarchive <name>",
            "list-archive": "List archived sessions",
            "rm-archive": "Delete an archived session",
            "danger": "Toggle danger mode (auto-confirm): /danger [on|off]",
            "translate": "Translate content: /translate [LANG] [polite] <Content>",
            "fix": "Fix typos, casing, and punctuation: /fix <Content>",
            "summarize": "Summarize text in 3 sentences: /summarize <Content>",
            "snarky": "Generate a snarky 3-sentence paragraph: /snarky <Topic>",
            "status": "Show current session and environment status",
            "model": "Change current model: /model <name>",
            "provider": "Change current provider: /provider <name>",
            "set": "Set environment variable: /set KEY=VALUE",
            "rename": "Rename current session: /rename <new_name>",
            "next-model": "Switch to the next available model in rotation"
        }
        self.command_meta.update({
            "new": "Start a new session: /new [name]", "name": "Rename this session", "session": "Show session information",
            "tree": "List the session tree or select a point: /tree [number] [--summarize]",
            "fork": "Fork from a point: /fork <name> [number]", "clone": "Copy the active branch: /clone <name>",
            "compact": "Summarize older context: /compact [focus]", "export": "Export to a new .html or .jsonl file",
            "abort": "Stop the active turn", "follow": "Queue a prompt after the active turn",
            "steer": "Guide the next model response", "thinking": "Set thinking visibility: /thinking [on|off]",
            "reload": "Reload local prompts, skills and trusted extensions", "settings": "Show active settings",
            "theme": "Select a local theme: /theme <name>", "copy": "Copy the last answer to your clipboard",
            "usage": "Show reported session token usage and cost",
            "tools": "Expand or collapse tool output", "models": "List configured model IDs",
            "login": "Enter an API key for this process", "logout": "Remove a provider's API key from this process",
        })
        self._builtin_commands = self.command_meta.copy()
        self.tool_output_expanded = False
        self._refresh_tool_history = None
        self._on_tools_expanded = None
        self.theme = builtin_theme("system")
        if system:
            self.session.add_message("system", system)

    def run(self):
        tips=self._build_prompt_hint()
        builtin_cmds = self._get_builtin_cmds()
        if self.console:
            banner = "\n".join(self._build_startup_banner())
            self.console.print(Panel(
                f"[bold cyan]Corps Chat CLI[/]\n\n{banner}\n"
                f"[dim]Commands:{builtin_cmds}[/]\n"
                f"[dim]Tips: {tips} [/]\n"
                "[dim]Special: use @filename to include file content.",
                border_style=self.theme["accent"], padding=(1, 2)
            ))
        else:
            for line in self._build_startup_banner():
                print(line)
            print(f"Commands: {builtin_cmds}")
            print(f"Tips: {tips}\n")
            print("Special: use @filename to include file content.")

        if _PROMPT_TOOLKIT_AVAILABLE and sys.stdin.isatty() and sys.stdout.isatty():
            from terminal_agent import run_terminal
            asyncio.run(run_terminal(self))
            return

        while True:
            try:
                user_input = self._read_input()
                if not user_input:
                    continue
                expanded = self._resource_prompt(user_input)
                if expanded is not None:
                    self._complete_turn(expanded)
                    continue

                if user_input.startswith("/") or user_input.startswith("!"):
                    if self._handle_command(user_input):
                        break
                    continue

                self._complete_turn(user_input)

            except KeyboardInterrupt:
                if self.console:
                    self.console.print("\n[yellow]Interrupted. Type /exit or press Alt+Q to quit.[/]")
                else:
                    print("\nInterrupted. Type /exit or press Alt+Q to quit.")
            except EOFError:
                break
            except Exception as e:
                if self.console:
                    self.console.print(f"\n[red]Error: {e}[/]")
                else:
                    print(f"\nError: {e}")

    def _checkpoint(self):
        refresh = self._refresh_tool_history
        if self.tool_output_expanded and refresh is not None:
            refresh()
        if self.persist:
            self.session_manager.save_session(self.session)

    def _complete_turn(self, text, control=None, confirm=None):
        if control is not None and control.stop.is_set():
            return
        self._stream_text = ""
        if self.resources is not None:
            self.resources.notify("agent_start", cwd=str(Path.cwd()))
        native = supports_native_tools(self.provider, self.model)
        images = [] if native else None
        if "[clipboard-image-" in text:
            def attach(match):
                item = self._clipboard_images.get(match.group())
                if item is None or item[0] is not self.session:
                    raise ValueError("Paste the clipboard image again for this session")
                if images is None or len(images) >= 4:
                    raise ValueError("Choose an image-capable session and attach up to four images")
                images.append(item[1])
                return "[Image attachment: clipboard]"
            text = re.sub(r"\[clipboard-image-[0-9a-f]{12}\]", attach, text)
        processed = self._process_file_references(text, images=images)
        self.session.add_message("user", processed, images=images)
        self._clipboard_images = {}
        self._checkpoint()
        usage = {}
        answer = self.orchestrator.run_task(
            self.session, self.provider, self.model, observer=self, confirm_func=confirm or self.confirm_action,
            checkpoint=self._checkpoint, control=control,
            on_delta=self.on_delta if native else None, final_usage=usage,
        )
        reply = self.session.add_message("assistant", answer, usage=usage)
        if self._terminal_thinking is not None:
            self._terminal_thinking.finish(reply)
        self._checkpoint()
        if self.resources is not None:
            self.resources.notify("agent_end", answer=answer)
        if self._stream_text and answer == self._stream_text:
            print(flush=True)
        elif self.console:
            self.console.print(Panel(Markdown(answer), title="Assistant", border_style=self.theme["assistant"], padding=(1, 2)))
        else:
            print(f"\n{answer}\n")

    def on_delta(self, kind, text):
        if self._terminal_thinking is not None:
            self._terminal_thinking.delta(kind, text)
            if kind == "thinking":
                return
        if kind == "text":
            self._stream_text += text
        elif kind == "thinking" and not self.show_thinking:
            return
        safe = "".join(char for char in text if char in "\t\n" or char.isprintable())
        print(safe, end="" if kind in {"text", "thinking"} else "\n", flush=True)

    def on_tool_batch(self, row, batch):
        if self._terminal_thinking is not None:
            self._terminal_thinking.finish(row)

    def on_retry(self, event):
        if self._terminal_thinking is not None and event["type"] == "retry_attempt":
            self._terminal_thinking.finish()

    def on_context_compaction(self, event, *, overflow_error):
        if self._terminal_thinking is not None and event.get("willRetry"):
            self._terminal_thinking.finish()

    def use_resources(self, resources):
        self.resources = self.orchestrator.resources = resources
        self.command_meta.clear()
        self.command_meta.update(self._builtin_commands)
        for name, (description, _) in (*resources.templates.items(), *resources.commands.items()):
            self.command_meta.setdefault(name, description)
        for name, (description, _, _) in resources.skills.items():
            self.command_meta.setdefault("skill:" + name, description)
        self.show_thinking = bool(resources.settings.get("showThinking", self.show_thinking))
        self.theme.replace(resources.configured_theme())

    def apply_theme(self, value, *, persist=False):
        try:
            if isinstance(value, str):
                try:
                    selected = self.resources.theme(value) if self.resources else builtin_theme(value)
                except (ValueError, OSError):
                    if persist:
                        self.theme.replace(builtin_theme("system"))
                    raise
                if persist and self.resources and self.resources.settings.get("theme") != value:
                    self.resources.save_theme(value)
            else:
                selected = memory_theme(value)
            self.theme.replace(selected)
            return {"success": True}
        except (ValueError, OSError) as error:
            return {"success": False, "error": str(error)}

    def _resource_prompt(self, text):
        if self.resources is None or not text.startswith("/") or not text[1:].strip():
            return None
        parts = text[1:].split(None, 1)
        command, arguments = parts[0], parts[1] if len(parts) > 1 else ""
        if command in self._builtin_commands or command in self.resources.commands:
            return None
        return self.resources.slash_prompt(command, arguments)

    def _build_startup_banner(self) -> list[str]:
        return [
            f"Chat session started: {self.session.name}",
            f"Provider: {self.provider}",
            f"Model: {self.model}",
        ]

    def _read_input(self) -> str:
        prompt = self._build_prompt_label()
        return self._read_multiline_prompt(input, prompt)

    def _prompt_session(self, pastes):
        prompt = PromptSession(multiline=True, key_bindings=self._build_prompt_key_bindings(pastes),
            completer=FuzzyCompleter(CommandCompleter(self.command_meta, self.session_manager)),
            complete_while_typing=True, history=self.history, complete_style=CompleteStyle.MULTI_COLUMN,
            reserve_space_for_menu=6)
        accept = prompt.default_buffer.accept_handler
        def submit(buffer):
            # PromptSession takes both the submitted text and its history entry from this buffer.
            buffer.document = pastes.expanded_document(buffer.document)
            return accept(buffer)
        prompt.default_buffer.accept_handler = submit
        return prompt

    def _build_prompt_label(self) -> str:
        return f"{self.session.name} > [{self._build_prompt_hint()}] \n"

    def _build_prompt_hint(self) -> str:
        if getattr(self, "_turn_control", None) is not None:
            return "Enter 插话 · Alt+Enter 排队 · Alt+↑ 取回 · Esc 停止"
        paste = "Alt+V" if os.name == "nt" else "Ctrl+V"
        return f"Enter 发送 · Ctrl+J 换行 · {paste} 粘贴图片 · Alt+Q 退出"

    def _build_prompt_key_bindings(self, pastes):
        from terminal_agent import bind_editor_newlines, edit_in_external_editor
        key_bindings = KeyBindings()
        bind_editor_newlines(key_bindings)
        pastes.bind_keys(key_bindings)
        resources = getattr(self, "resources", None)
        keys = resources.keys if resources is not None else lambda feature, *default: default


        @key_bindings.add(*keys("tui.input.submit", "enter"))
        def _(event):
            buffer = event.app.current_buffer
            
            if buffer.complete_state and buffer.complete_state.current_completion is not None:
                submit = getattr(buffer.complete_state, "submit_on_accept", False)
                applied = buffer.apply_completion(buffer.complete_state.current_completion)
                if not (submit and applied):
                    return

            buffer.validate_and_handle()

        @key_bindings.add("escape", "j")
        def _(event):
            event.current_buffer.insert_text("\n")

        @key_bindings.add(*keys("app.message.followUp", "escape", "enter"))
        @key_bindings.add("c-q")
        def _(event):
            if self._turn_control is not None and event.current_buffer.text.strip():
                event.app.exit(result="/follow " + pastes.expand(event.current_buffer.text))

        @key_bindings.add("escape", "up")
        def _(event):
            if self._turn_control is not None:
                drafts = self._turn_control.recover()
                if drafts:
                    event.current_buffer.insert_text("\n\n".join(drafts))

        @key_bindings.add(*keys("app.interrupt", "escape"))
        def _(event):
            if self._turn_control is not None:
                self._next_draft = pastes.expand(event.current_buffer.text)
                event.app.exit(result="/abort")

        @key_bindings.add("escape", "escape")
        def _(event):
            """Double Esc clears the buffer."""
            event.app.current_buffer.reset()

        paste_keys = ("escape", "v") if os.name == "nt" else ("c-v",)
        @key_bindings.add(*keys("app.clipboard.pasteImage", *paste_keys))
        def _(event):
            if self._turn_control is None:
                try:
                    self._paste_image(event.current_buffer)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                    print(f"Clipboard: {error}")

        @key_bindings.add("c-g")
        async def external_editor(event):
            pastes.clear(event.current_buffer)
            await edit_in_external_editor(event)

        @key_bindings.add("escape", "s")
        def _(event):
            """Alt+S (Escape then s) submits the current multiline buffer."""
            event.app.current_buffer.validate_and_handle()

        @key_bindings.add(*keys("app.tools.expand", "c-o"))
        def _(event):
            self._cmd_tools("")

        @key_bindings.add(*keys("app.thinking.toggle", "c-t"))
        def _(event):
            self._cmd_thinking("")

        @key_bindings.add("c-x")
        def _(event):
            if self._turn_control is None:
                try:
                    self._cmd_copy("")
                except (ValueError, OSError, subprocess.SubprocessError) as error:
                    print(error)

        @key_bindings.add("escape", "q") # "c-q" 容易冲突，改为 "escape q"
        def _(event):
            """Alt+Qexits immediately from the chat prompt."""
            event.app.exit(result="/exit")

        # Completion navigation with arrow keys
        @key_bindings.add("down", filter=has_completions)
        def _(event):
            event.current_buffer.complete_next()

        @key_bindings.add("up", filter=has_completions)
        def _(event):
            event.current_buffer.complete_previous()

        @key_bindings.add("left", filter=has_completions)
        def _(event):
            event.current_buffer.complete_previous()

        @key_bindings.add("right", filter=has_completions)
        def _(event):
            event.current_buffer.complete_next()

        return key_bindings

    def _paste_image(self, buffer):
        if not supports_native_tools(self.provider, self.model):
            raise ValueError("The selected model adapter cannot send images")
        pending = {key: value for key, value in self._clipboard_images.items()
                   if key in buffer.text and value[0] is self.session}
        if len(pending) >= 4:
            raise ValueError("A prompt can include up to four images")
        marker = "[clipboard-image-" + uuid4().hex[:12] + "]"
        pending[marker] = (self.session, chat_helper_lib.clipboard_image())
        self._clipboard_images = pending
        buffer.insert_text(marker)

    def _read_multiline_prompt(self, read_line, prompt: str) -> str:
        lines: List[str] = []
        line = read_line(prompt)
        if line.startswith("/"):
            return line.strip()

        lines.append(line)
        while self._should_continue("\n".join(lines)):
            line = read_line("... ")
            lines.append(line)

        return "\n".join(lines).strip()

    def _should_continue(self, text: str) -> bool:
        if text.strip().endswith("\\"):
            return True
        if text.count("```") % 2 != 0:
            return True
        return False
    
    def _get_builtin_cmds(self):
        return "/help, /exit, /list-skills, /list-tools, /store <name>, /resume, /continue, /summary, /cls";

    def _handle_command(self, cmd_line: str) -> bool:
        if cmd_line.startswith("!"):
            private = cmd_line.startswith("!!")
            shell_cmd = cmd_line[2 if private else 1:].strip()
            if not shell_cmd:
                print("Error: Provide shell command after !")
                return False
            
            # Special handling for 'cd' to change current process directory
            if shell_cmd.startswith("cd "):
                target_dir = shell_cmd[3:].strip().strip('"').strip("'")
                try:
                    os.chdir(Path(target_dir).expanduser())
                    print(f"Changed directory to: {os.getcwd()}")
                except Exception as e:
                    print(f"Error changing directory: {e}")
                return False

            print(f"Executing shell command: {shell_cmd}")
            try:
                if private:
                    subprocess.run(shell_cmd, shell=True, check=False)
                else:
                    with tempfile.TemporaryFile() as output:
                        result = subprocess.run(shell_cmd, shell=True, stdout=output, stderr=subprocess.STDOUT,
                                                check=False, timeout=60)
                        output.seek(0)
                        payload = output.read(16385)
                    receipt = payload[:16384].decode(errors="replace")
                    if len(payload) > 16384:
                        receipt += "\n[Output truncated]"
                    self.session.add_message("shell", f"Command: {shell_cmd}\nExit: {result.returncode}\n{receipt}")
                    self._checkpoint()
                    print(receipt)
            except Exception as e:
                print(f"Error executing shell command: {e}")
            return False

        parts = cmd_line[1:].split(None, 1)
        if not parts:
            return False
        cmd = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""

        handler_name = f"_cmd_{cmd.replace('-', '_')}"
        handler = getattr(self, handler_name, None)
        if handler:
            return bool(handler(args))
        if self.resources is not None and cmd in self.resources.commands:
            self.resources.commands[cmd][1](args)
            return False

        print(f"Unknown command: /{cmd}. Type /help for assistance.")
        return False

    def _process_file_references(self, text: str, *, images=None) -> str:
        def log_fn(file_path: str, msg: str):
            if self.console:
                if msg.startswith("Failed"):
                    self.console.print(f"[red]{msg}[/]")
                else:
                    self.console.print(f"[dim]{msg}[/]")
            else:
                print(msg)
        return chat_helper_lib.resolve_file_references(text, log_fn=log_fn, images=images)



    def on_plan_updated(self, checklist: List[str]):
        if self.console:
            self.console.print("\n[bold yellow]Plan updated:[/]")
            for item in checklist:
                self.console.print(f"  [yellow][/] {item}")
        else:
            print("\nPlan updated:")
            for item in checklist:
                print(f"  {item}")

    def on_action_started(self, action: Dict[str, Any]):
        self._stream_text = ""
        kind = action.get("action", "tool")
        if self.console:
            self.console.print(f"\n[bold green]>> Executing:[/] [cyan]{escape(kind)}:{escape(action['name'])}[/]")
        else:
            print(f"\n>> Executing: {kind}:{action['name']}")

    def on_action_finished(self, action: Dict[str, Any], result: Dict[str, Any]):
        if result.get("ok"):
            output = str(result.get("output", ""))
            limit = 4000 if self.tool_output_expanded else 200
            preview = output[:limit]
            if self.console:
                suffix = "..." if len(output) > limit else ""
                self.console.print(f"  [bold green]SUCCESS:[/] [dim]{escape(preview)}{suffix}[/]")
            else:
                print(f"SUCCESS: {preview}")
        else:
            if self.console:
                self.console.print(f"  [bold red]FAILED:[/] {escape(str(result.get('error')))}")
            else:
                print(f"FAILED: {result.get('error')}")

    def _save_session(self, quiet: bool = False):
        if not self.persist:
            return
        try:
            path = self.session_manager.save_session(self.session)
            if not quiet:
                msg = f"Session stored to {path}"
                if self.console:
                    self.console.print(f"[green]{msg}[/]")
                else:
                    print(msg)
        except Exception as e:
            if not quiet:
                print(f"Error auto-saving session: {e}")

    def requires_confirmation(self, action):
        return (action.get("action", "tool") != "tool" or action.get("name", "").startswith("extension:")) and not self.danger_mode

    def confirm_action(self, action: Dict[str, Any]) -> bool:
        action_type = action.get("action", "tool")
        
        # 1. Trusted built-in tools do not need confirmation
        if not self.requires_confirmation(action):
            return True
            
        # 3. Otherwise, manual confirmation for skills/external commands
        action_name = action.get("name", "unknown")
        args = action.get("args", {})
        
        # STOP the spinner to ensure the prompt is visible
        was_running = False
        if self._current_status:
            self._current_status.stop()
            was_running = True

        msg = f"\n[bold yellow]SENSITIVE ACTION REQUIRED[/]\nType: {action_type} '{action_name}'\nArgs: {json.dumps(args, ensure_ascii=False)}\nProceed? (y/n): "
        
        if self.console:
            self.console.print(msg, end="")
        else:
            print(msg, end="")
            
        try:
            choice = input().lower().strip()
            result = (choice == 'y')
        except EOFError:
            result = False
        
        # RESTART the spinner if it was running
        if was_running and self._current_status:
            self._current_status.start()
            
        return result


def datetime_now_str() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y%m%d-%H%M%S")

