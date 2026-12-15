import argparse
import os
import sys
import urllib.parse
from pathlib import Path


def add_runtime_path() -> None:
    scripts_dir = os.getenv("CORPS_PYTHON_SCRIPTS_DIR")
    if scripts_dir:
        runtime_dir = Path(scripts_dir).resolve() / "_runtime"
    else:
        runtime_dir = Path(__file__).resolve().parents[3] / "_runtime"
    sys.path.insert(0, str(runtime_dir))


add_runtime_path()

from tool_runtime import clamp, emit_result, failure, join_lines, parse_int, success  # noqa: E402
from content_io import duckduckgo_results, fetch_native_page  # noqa: E402


def fetch(url: str, max_chars: int) -> str:
    body = fetch_native_page(url)
    body = body.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(body) <= max_chars:
        return body
    return body[: max(0, max_chars)] + "\n...(truncated)"


def parse_results(html_text: str, limit: int) -> list[str]:
    return [f"{index}. {title} | {href}" for index, (title, href)
            in enumerate(duckduckgo_results(html_text or "", max(1, limit)), start=1)]


def main() -> None:
    parser = argparse.ArgumentParser(description="Search the web and return compact results.")
    parser.add_argument("--query", required=True)
    parser.add_argument("--site", default="")
    parser.add_argument("--limit", default="5")
    args = parser.parse_args()

    query = str(args.query).strip()
    if not query:
        emit_result(failure("web-search", "No search query provided."))
        raise SystemExit(1)

    effective_query = query
    if str(args.site).strip():
        effective_query = f"{effective_query} site:{str(args.site).strip()}"
    encoded = urllib.parse.quote_plus(effective_query)
    url = f"https://lite.duckduckgo.com/lite/?q={encoded}"
    html_text = fetch(url, 40_000)
    limit = clamp(parse_int(args.limit, 5), 1, 10)
    lines = parse_results(html_text, limit)
    if not lines:
        emit_result(success("web-search", f"No search results found for query: {effective_query}", {
            "query": query,
            "site": str(args.site).strip(),
            "limit": limit,
            "url": url,
            "results": [],
        }))
        return

    output = join_lines(lines)
    emit_result(success("web-search", output, {
        "query": query,
        "site": str(args.site).strip(),
        "limit": limit,
        "url": url,
        "results": lines,
    }))


if __name__ == "__main__":
    main()
