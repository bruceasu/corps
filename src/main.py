import argparse
import json
import sys
from pathlib import Path
import os
from contextlib import redirect_stdout

# Add src to sys.path
SRC_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SRC_DIR))

# Centralized environment initialization
try:
    from env_loader import find_project_root, load_project_envs
    proj_root = find_project_root(SRC_DIR)
    load_project_envs(proj_root)
except Exception:
    pass


def add_agent_options(parser, *, suppress_defaults=False):
    defaults = argparse.SUPPRESS if suppress_defaults else None
    parser.add_argument("--provider", default=defaults)
    parser.add_argument("--model", default=defaults)
    parser.add_argument("--knowledge-dir", default=defaults)
    parser.add_argument("--system", default=defaults)
    parser.add_argument("--session-dir", default=defaults)
    parser.add_argument("--session", default=defaults, help="Resume a saved Corps session by name")
    parser.add_argument("--resume", nargs="?", const="", default=defaults, help="Choose or resume a saved session")
    parser.add_argument("--name", default=defaults, help="Name for a new session")
    parser.add_argument("--continue", dest="continue_session", action="store_true", default=defaults)
    parser.add_argument("--fork", dest="fork_session", default=defaults, help="Clone a saved session by name")
    parser.add_argument("--no-session", action="store_true", default=defaults)
    parser.add_argument("--mode", dest="output_mode", choices=("text", "json", "rpc"), default=defaults)
    parser.add_argument("-p", "--print", dest="print_mode", action="store_true", default=defaults)
    parser.add_argument("--trust-project", action="store_true", default=defaults)
    parser.add_argument("--extension", action="append", default=defaults)
    parser.add_argument("--no-extensions", action="store_true", default=defaults)
    parser.add_argument("--no-context-files", "-nc", action="store_true", default=defaults,
                        help="Disable AGENTS.md and CLAUDE.md discovery and loading")
    parser.add_argument("--no-mcp", action="store_true", default=defaults)
    parser.add_argument("--tools", "-t", default=defaults, help="Comma-separated tool allowlist")
    parser.add_argument("--exclude-tools", "-xt", default=defaults, help="Comma-separated tools to disable")
    parser.add_argument("--no-tools", "-nt", action="store_true", default=defaults)
    parser.add_argument("--no-builtin-tools", "-nbt", action="store_true", default=defaults)


def start_agent(args, parser):
    from agent import Agent
    from agent_rpc import json_writer, serve
    from session import ChatSession, SessionManager
    from resources import Resources

    with redirect_stdout(sys.stderr):
        resources = Resources(trust_project=bool(args.trust_project), extensions=args.extension or (),
                              load_extensions=not args.no_extensions, load_context_files=not args.no_context_files)
        resources.configure_tools(tools=args.tools, exclude=args.exclude_tools, no_tools=args.no_tools,
                                  no_builtin=args.no_builtin_tools)
    provider = args.provider or os.getenv("CORPS_PROVIDER") or resources.settings.get("defaultProvider", "openai")
    model = args.model or os.getenv("CORPS_MODEL") or resources.settings.get("defaultModel", "gpt-4o-mini")
    knowledge_dir = Path(args.knowledge_dir).expanduser() if args.knowledge_dir else None
    manager = SessionManager(Path(args.session_dir).expanduser() if args.session_dir else None)
    session = None
    loaded = False
    if args.session:
        session = manager.load_session(Path(args.session).stem if args.session.endswith(".json") else args.session)
        loaded = True
    elif args.resume is not None:
        name = args.resume
        if not name:
            if args.output_mode or args.print_mode:
                parser.error("Supply a saved session name with --resume in non-interactive modes")
            from tui.session_picker import choose_session
            name = choose_session(manager.list_sessions())
            if name is None:
                return
        session = manager.load_session(name)
        loaded = True
    elif args.continue_session:
        matches = manager.list_sessions(Path.cwd())
        if not matches:
            parser.error("No saved session for this working directory")
        session = manager.load_session(matches[0].stem)
        loaded = True
    elif args.fork_session:
        from uuid import uuid4
        session = manager.load_session(args.fork_session).clone("session-" + uuid4().hex[:12])
        loaded = True
    elif args.name:
        manager.get_session_path(args.name)
        session = ChatSession(args.name)

    if loaded and not (args.provider or args.model):
        chosen = session.latest_setting("model_change")
        if chosen.get("localSelection"):
            provider, model = chosen["provider"], chosen["modelId"]
    mode = args.output_mode or ("text" if args.print_mode else None)
    if mode is None:
        from tui.chat import ChatCli
        cli = ChatCli(provider, model, knowledge_dir or Path.home() / ".config" / "corps" / "knowledge", args.system, session_manager=manager)
        cli.persist = not args.no_session
        if args.no_session:
            cli.history = None
        cli.use_resources(resources)
        if session is not None:
            cli.session = session
            if args.system and not loaded:
                session.add_message("system", args.system)
        cli.run()
        return

    out = sys.stdout
    write_event = json_writer(out)
    if mode != "rpc" and not args.prompt:
        parser.error("Give a prompt after chat or pipe one to stdin")
    with redirect_stdout(sys.stderr):
        agent = Agent(provider, model, session=session, session_manager=manager, persist=not args.no_session,
                      knowledge_dir=knowledge_dir, emit=write_event if mode in {"json", "rpc"} else None, resources=resources)
        if args.system and not loaded:
            agent.session.add_message("system", args.system)
        if mode == "rpc":
            serve(agent, sys.stdin.buffer, write_event)
        else:
            if mode == "json":
                write_event({"type": "session", "id": agent.session.name, "cwd": agent.session.cwd, "format": "corps"})
            try:
                answer = agent.prompt(args.prompt)
            except Exception:
                print("Agent run failed", file=sys.stderr)
                return 1
            if mode == "text":
                print(answer, file=out)


def main():
    parser = argparse.ArgumentParser(description="corps: Pure Python AI Toolkit")
    parser.add_argument("--version", action="version", version="corps 2.0 (Pure Python)")
    add_agent_options(parser)
    
    subparsers = parser.add_subparsers(dest="mode", help="Commands")

    # Chat mode
    chat_parser = subparsers.add_parser("chat", help="Start interactive chat session")
    add_agent_options(chat_parser, suppress_defaults=True)
    chat_parser.add_argument("prompt", nargs="*", help="Prompt text for --print or --mode json")

    packages = subparsers.add_parser("package", help="Manage local Python resource packages")
    actions = packages.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="List registered packages without loading extensions")
    for action, help_text in (("add", "Link a live directory"), ("install", "Install a versioned local snapshot")):
        actions.add_parser(action, help=help_text).add_argument("path")
    update = actions.add_parser("update", help="Validate and switch to an updated package")
    update.add_argument("package")
    update.add_argument("source", nargs="?", help="Use this local directory instead of the recorded source")
    for action in ("show", "enable", "disable", "remove"):
        actions.add_parser(action).add_argument("package", help="Package name or registered source directory")
    subparsers.add_parser("auth", help="Manage OAuth for a configured public client")
    pi_import = subparsers.add_parser("import-pi", help="Import a local Pi JSONL session")
    pi_import.add_argument("file")
    pi_import.add_argument("--name", default=argparse.SUPPRESS)
    pi_import.add_argument("--session-dir", default=argparse.SUPPRESS)
    pi_export = subparsers.add_parser("export-pi", help="Export a saved session tree as Pi v3 JSONL")
    pi_export.add_argument("session_name")
    pi_export.add_argument("file")
    pi_export.add_argument("--session-dir", default=argparse.SUPPRESS)

    # Knowledge mode
    subparsers.add_parser("knowledge", help="Manage knowledge base")

    # Skill mode
    subparsers.add_parser("skill", help="Manage and run skills")

    # Exec mode
    exec_parser = subparsers.add_parser("exec", help="Execute specific tasks")
    exec_parser.add_argument("--provider", help="LLM provider")
    exec_parser.add_argument("--model", help="LLM model")
    exec_parser.add_argument("--system", help="System prompt")
    exec_parser.add_argument("prompt", nargs="*", help="Prompt text")

    # Tool/Dispatch mode
    subparsers.add_parser("tool", help="Run a specific tool")
    subparsers.add_parser("dispatch", help="Auto-dispatch an instruction to tools/skills")

    # Parse args
    args, unknown = parser.parse_known_args()

    if not args.mode and not args.output_mode and not args.print_mode and args.resume is None:
        parser.print_help()
        return

    if args.mode == "package":
        from resource_packages import PackageStore
        from resources import config_dir
        if unknown:
            packages.error(f"Unexpected arguments: {' '.join(unknown)}")
        store = PackageStore(config_dir())
        try:
            if args.action == "list":
                for row in store.records():
                    if "snapshot" in row:
                        state = "enabled" if row["enabled"] else "disabled"
                        print(f"{row['name']}\t{row['version']}\t{state}\t{row['source']}")
                    else:
                        print(row["source"] + ("" if row["enabled"] else "\tdisabled"))
            elif args.action == "show":
                row = store.find(store.records(), args.package)
                print(json.dumps(row, ensure_ascii=False, indent=2))
            elif args.action == "add":
                store.link(args.path)
            elif args.action in ("install", "update"):
                with redirect_stdout(sys.stderr):
                    row = store.install(args.path) if args.action == "install" else store.install(args.source, update=args.package)
                print(f"{row['name']} {row['version']}")
            else:
                store.change(args.action, args.package)
        except Exception as error:
            packages.exit(1, f"Package {args.action} failed: {error}\n")
        return
    if args.mode == "auth":
        from auth_cli import main as auth_main
        return auth_main(unknown)
    if args.mode == "import-pi":
        from _runtime.pi_session import import_pi_session
        from session import SessionManager
        source = Path(args.file).expanduser()
        manager = SessionManager(Path(args.session_dir).expanduser() if args.session_dir else None)
        restored = import_pi_session(source, args.name or "pi-" + source.stem)
        print(manager.save_session(restored, overwrite=False))
        return
    if args.mode == "export-pi":
        from _runtime.pi_session import export_pi_session
        from session import SessionManager
        manager = SessionManager(Path(args.session_dir).expanduser() if args.session_dir else None)
        path = Path(args.file).expanduser()
        try:
            export_pi_session(manager.load_session(args.session_name), path)
        except (OSError, ValueError) as error:
            pi_export.exit(1, f"Session export failed: {error}\n")
        print(path)
        return

    if not args.no_mcp:
        with redirect_stdout(sys.stderr):
            try:
                from _runtime.mcp_runtime import mcp_manager
                from resources import config_dir
                mcp_manager.initialize_from_env()
                mcp_manager.load_config(config_dir(), Path.cwd() if args.trust_project else None)
                mcp_manager.connect_all()
            except Exception as error:
                print(f"MCP initialization failed ({type(error).__name__})", file=sys.stderr)

    if args.mode in {None, "chat"}:
        args.prompt = " ".join(getattr(args, "prompt", [])).strip()
        if not args.prompt and (args.print_mode or args.output_mode in {"text", "json"}) and not sys.stdin.isatty():
            args.prompt = sys.stdin.read().strip()
        return start_agent(args, parser)
    elif args.mode == "exec":
        from exec_lib import ExecManager
        prompt = " ".join(args.prompt).strip()
        if not prompt:
            # Fallback to interactive chat if no prompt provided
            from tui.chat import ChatCli
            knowledge_dir_val = getattr(args, "knowledge_dir", None)
            knowledge_dir = Path(knowledge_dir_val) if knowledge_dir_val else Path.home() / ".config" / "corps" / "knowledge"
            cli = ChatCli(args.provider, args.model, knowledge_dir, args.system)
            cli.run()
        else:
            manager = ExecManager()
            manager.execute_prompt(prompt, args.provider, args.model, args.system)
    elif args.mode == "knowledge":
        from knowledge import main as knowledge_main
        sys.argv = [sys.argv[0]] + unknown
        knowledge_main()
    elif args.mode == "skill":
        from skills import main as skill_main
        sys.argv = [sys.argv[0]] + unknown
        skill_main()
    elif args.mode == "dispatch" or args.mode == "tool":
        from tools import main as dispatcher_main
        if args.mode == "dispatch":
            sys.argv = [sys.argv[0], "--mode", "dispatch"] + unknown
        else:
            sys.argv = [sys.argv[0]] + unknown
        dispatcher_main()


if __name__ == "__main__":
    sys.exit(main())
