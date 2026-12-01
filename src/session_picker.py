"""Choose an existing session in recency order, keeping pipes free of UI input."""

import sys


def choose_session(paths, prepare_prompt=None):
    names = [path.stem for path in paths]
    if not names:
        print("No saved sessions.", file=sys.stderr)
        return None
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("\n".join(names), file=sys.stderr)
        return None
    try:
        from prompt_toolkit import PromptSession
    except ImportError:
        print("\n".join(names))
        try:
            name = input("Session name (Enter to cancel): ").strip()
        except (EOFError, KeyboardInterrupt):
            return None
        return name if name in names else None
    prompt = PromptSession()
    if prepare_prompt is not None:
        prepare_prompt(prompt)
    return pick_from_names(names, prompt)


def pick_from_names(names, prompt):
    from prompt_toolkit.completion import WordCompleter
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.validation import Validator

    keys = KeyBindings()

    @keys.add("escape", eager=True)
    @keys.add("c-c")
    def cancel(event):
        event.app.exit(result=None)

    try:
        query = prompt.prompt("Find session (↑/↓ select, Enter open, Esc cancel)\n> ",
                              completer=WordCompleter(names, ignore_case=True, match_middle=True, sentence=True),
                              complete_while_typing=True, key_bindings=keys, validate_while_typing=False,
                              validator=Validator.from_callable(lambda q: any(q.casefold() in n.casefold() for n in names),
                                                                error_message="No matching session"),
                              pre_run=lambda: prompt.default_buffer.start_completion(select_first=False))
    except (EOFError, KeyboardInterrupt):
        return None
    if query is None or query in names:
        return query
    return next((name for name in names if query.casefold() in name.casefold()), None)
