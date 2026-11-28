"""给人工判定表一个可填写的网页：点选项就保存，不用手改 CSV。

在仓库根目录运行：
    python -m evals.runners.label_server                 # 打开 http://127.0.0.1:8766
    python -m evals.runners.label_server --write-static  # 只生成可离线打开的 label.html

连着本地服务时，每次改动即时写回 labels 目录里的 CSV；不靠服务直接打开 label.html 时，
改动先存在浏览器里，标完用「导出 CSV」下载后放回目录。
只监听本机，只写目录里已有的判定表。
页面在 label_page.html，判定表的列名和选项在 agent_checks。
"""

import argparse
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from evals.runners import agent_checks as checks
from evals.runners import agent_scenarios
from jobpilot.config import REPO_ROOT

LABEL_DIRECTORY = REPO_ROOT / "evals" / "datasets" / "ab" / "labels"
PAGE_TEMPLATE = Path(__file__).with_name("label_page.html")
STATIC_PAGE = "label.html"
DEFAULT_PORT = 8766
TITLE_WORDS = {
    "e8-fidelity": "记下的内容是否忠实于原话",
    "e8-recall": "下一段是否用到或遵守了记忆",
    "e13-no-answer": "没找到时是否编造",
}
_LOCK = threading.Lock()


_SPLITS = {"test": (0, "测试"), "dev": (1, "开发")}
# 对不上任何一版数据集的指纹：测试集封存后不变，所以只能是标注改过之前导出的开发集。
_OLD_DEV = (2, "开发，旧版")


def _split_of(file_name: str) -> tuple[int, str]:
    """按文件名里数据集指纹的前 12 位判断切分，返回（排序位，标题用词）。"""
    eval_name = file_name.split("-")[0]
    for split, label in _SPLITS.items():
        if agent_scenarios.digest(eval_name, split)[:12] in file_name:
            return label
    return _OLD_DEV


def label_sheets(directory: Path) -> list[dict]:
    """把目录里的判定表读成页面要的数据：表头、各行、选项，以及判定和备注在哪一列。

    测试集排在开发集前面：报告要用的数字来自测试集。
    """
    sheets = []
    for path in sorted(directory.glob("*.csv")):
        prefix = path.name.rsplit("-", 1)[0]
        if prefix not in checks.LABEL_OPTIONS:
            continue
        header, rows = checks.read_csv(path)
        order, split = _split_of(path.name)
        title = f"{TITLE_WORDS[prefix]}（{split}，{len(rows)} 条）"
        sheets.append(
            {
                "file": path.name,
                "order": order,
                "title": title,
                "options": list(checks.LABEL_OPTIONS[prefix]),
                "header": header,
                "rows": rows,
                "verdict": header.index(checks.VERDICT_COLUMN),
                "note": header.index(checks.NOTE_COLUMN),
            }
        )
    sheets.sort(key=lambda sheet: (sheet["order"], sheet["file"]))
    for sheet in sheets:
        del sheet["order"]
    return sheets


def set_label(directory: Path, sheet: str, row: int, verdict: str, note: str) -> None:
    """把一条判定写回 CSV 的「判定」和「备注」两列，其余原样。"""
    path = directory / sheet
    if path.name != sheet or not path.is_file():
        raise ValueError("不是判定表")
    with _LOCK:
        header, rows = checks.read_csv(path)
        if not 0 <= row < len(rows):
            raise ValueError("没有这一行")
        rows[row][header.index(checks.VERDICT_COLUMN)] = verdict
        rows[row][header.index(checks.NOTE_COLUMN)] = note
        checks.write_csv(path, header, rows)


def render_label_page(sheets: list[dict], token: str | None) -> str:
    """把数据和本次的令牌填进页面模板。"""
    data = json.dumps({"sheets": sheets, "token": token}, ensure_ascii=False)
    # 数据里若有 </script>，会提前结束脚本块；JSON 里 \/ 就是 /。
    return PAGE_TEMPLATE.read_text(encoding="utf-8").replace(
        "__DATA__", data.replace("</", "<\\/")
    )


def make_server(directory: Path, *, port: int, token: str) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path not in ("/", "/index.html", "/" + STATIC_PAGE):
                self.send_error(404)
                return
            page = render_label_page(label_sheets(directory), token).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self) -> None:
            # 页面里带着本次的令牌；别的网页发来的请求没有它，改不了文件。
            if self.path != "/api/label" or self.headers.get("X-Label-Token") != token:
                self.send_error(403)
                return
            length = int(self.headers.get("Content-Length", 0))
            try:
                set_label(directory, **json.loads(self.rfile.read(length)))
            except (ValueError, TypeError, KeyError) as error:
                self.send_error(400, str(error))
                return
            self.send_response(204)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            """每点一下都会请求一次，不逐条打印访问日志。"""

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=LABEL_DIRECTORY)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--write-static", action="store_true", help="只生成可离线打开的页面"
    )
    args = parser.parse_args()
    if args.write_static:
        page = args.directory / STATIC_PAGE
        page.write_text(
            render_label_page(label_sheets(args.directory), None), encoding="utf-8"
        )
        print(page)
        return
    token = secrets.token_hex(16)
    server = make_server(args.directory, port=args.port, token=token)
    print(
        f"判定表填写页面：http://127.0.0.1:{args.port}/\n"
        f"改动会即时写回 {args.directory}。按 Ctrl+C 停止。",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
