"""验证人工判定表的填写页面：读写 CSV、本地服务只写判定表、页面脚本的保存和导出。"""

import json
import shutil
import subprocess
import threading
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
from evals.runners import agent_checks as checks
from evals.runners import agent_scenarios, label_server

HEADER = ["条目编号", "用户消息", "判定", "备注"]
ROWS = [["F001", '有逗号,和\n换行 "引号"', "", ""], ["F002", "普通", "", ""]]


def _write_sheets(directory: Path) -> tuple[Path, Path]:
    """两张判定表，外加一个不该被当成判定表的文件。"""
    test_sha = agent_scenarios.digest("e8", "test")[:12]
    fidelity = directory / f"e8-fidelity-{test_sha}.csv"
    no_answer = directory / "e13-no-answer-unknown0000.csv"
    checks.write_csv(fidelity, HEADER, ROWS)
    checks.write_csv(no_answer, HEADER, ROWS[:1])
    (directory / "label.html").write_text("<html></html>", encoding="utf-8")
    return fidelity, no_answer


def test_csv_round_trip_keeps_the_bytes_of_a_sheet(tmp_path: Path) -> None:
    path = tmp_path / "sheet.csv"
    checks.write_csv(path, HEADER, ROWS)
    original = path.read_bytes()
    header, rows = checks.read_csv(path)
    checks.write_csv(path, header, rows)
    assert path.read_bytes() == original
    # 带 BOM、CRLF 换行：用 Excel 打开中文不乱码。
    assert original.startswith(b"\xef\xbb\xbf") and b"\r\n" in original
    assert (header, rows) == (HEADER, ROWS)


def test_sheets_carry_options_columns_and_split(tmp_path: Path) -> None:
    fidelity, no_answer = _write_sheets(tmp_path)
    ordered = label_server.label_sheets(tmp_path)
    sheets = {sheet["file"]: sheet for sheet in ordered}
    assert set(sheets) == {fidelity.name, no_answer.name}
    sheet = sheets[fidelity.name]
    assert sheet["options"] == list(checks.LABEL_OPTIONS["e8-fidelity"])
    assert (sheet["verdict"], sheet["note"]) == (2, 3)
    assert sheet["rows"] == ROWS
    assert sheet["title"] == "记下的内容是否忠实于原话（测试，2 条）"
    # 指纹对不上任何一版数据集：测试集封存后不变，所以是标注改过之前导出的旧版开发集。
    assert sheets[no_answer.name]["title"] == "没找到时是否编造（开发，旧版，1 条）"
    # 测试集排在开发集前面。
    assert [sheet["file"] for sheet in ordered] == [fidelity.name, no_answer.name]


def test_set_label_writes_one_row_and_refuses_other_files(tmp_path: Path) -> None:
    fidelity, _ = _write_sheets(tmp_path)
    label_server.set_label(tmp_path, fidelity.name, 1, "忠实", "范围没放大")
    header, rows = checks.read_csv(fidelity)
    assert header == HEADER
    assert rows == [ROWS[0], ["F002", "普通", "忠实", "范围没放大"]]
    with pytest.raises(ValueError, match="不是判定表"):
        label_server.set_label(tmp_path, "../notes.md", 0, "忠实", "")
    with pytest.raises(ValueError, match="没有这一行"):
        label_server.set_label(tmp_path, fidelity.name, 9, "忠实", "")


def test_page_embeds_sheets_and_cannot_be_closed_early_by_the_data(
    tmp_path: Path,
) -> None:
    rows = [["F001", "恶意 </script><script>alert(1)</script>", "", ""]]
    checks.write_csv(tmp_path / "e8-recall-abc123.csv", HEADER, rows)
    html = label_server.render_label_page(label_server.label_sheets(tmp_path), "tok")
    assert '"token": "tok"' in html
    # 数据里每一处 </ 都被写成 <\/，脚本块不会被数据提前结束。
    assert "恶意 </script>" not in html
    assert "恶意 <\\/script><script>alert(1)<\\/script>" in html


def test_server_serves_the_page_and_saves_only_with_the_token(tmp_path: Path) -> None:
    fidelity, _ = _write_sheets(tmp_path)
    server = label_server.make_server(tmp_path, port=0, token="secret")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    body = json.dumps(
        {"sheet": fidelity.name, "row": 0, "verdict": "不忠实", "note": "改了范围"}
    ).encode()
    try:
        page = urlopen(base + "/").read().decode()
        assert fidelity.name in page and '"token": "secret"' in page
        # 没有令牌的请求（别的网页发来的）不能改文件。
        with pytest.raises(HTTPError) as caught:
            urlopen(Request(base + "/api/label", data=body))
        assert caught.value.code == 403
        with urlopen(
            Request(
                base + "/api/label",
                data=body,
                headers={"Content-Type": "application/json", "X-Label-Token": "secret"},
            )
        ) as response:
            assert response.status == 204
        _, rows = checks.read_csv(fidelity)
        assert rows[0][2:] == ["不忠实", "改了范围"]
    finally:
        server.shutdown()
        server.server_close()


# 在 node 里跑页面脚本：页面只留最少的替身，记下脚本写了什么、给哪些元素挂了处理函数。
NODE_WORLD = r"""(async function () {
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const element = () => ({
    innerHTML: "", textContent: "", checked: false, hidden: true, dataset: {},
    classList: { add() {}, toggle() {} }, scrollIntoView() {}, click() {},
  });
  const els = {};
  const cards = new Map();
  const card = (index) => {
    if (!cards.has(index)) {
      const radio = { value: "", onchange: null };
      const note = { oninput: null };
      const clear = { onclick: null };
      cards.set(index, {
        ...element(), dataset: { index: String(index) }, radio,
        querySelectorAll: (selector) =>
          (selector === "input[type=radio]" ? [radio] : []),
        querySelector: (selector) =>
          ({ ".note input": note, ".clear": clear })[selector],
      });
    }
    return cards.get(index);
  };
  const document = {
    querySelector: (selector) => {
      const match = /^#list \.card\[data-index="(\d+)"\]$/.exec(selector);
      if (match) return card(Number(match[1]));
      if (!(selector in els)) els[selector] = element();
      return els[selector];
    },
    // 列表里的卡片按脚本写进 #list 的 data-index 来建。
    querySelectorAll: (selector) => {
      if (selector !== "#list .card") return [];
      const found = [...els["#list"].innerHTML.matchAll(/data-index="(\d+)"/g)];
      return found.map((match) => card(Number(match[1])));
    },
    createElement: () => element(),
  };
  let storage = {};
  const localStorage = {
    getItem: (key) => (key in storage ? storage[key] : null),
    setItem: (key, text) => { storage[key] = String(text); },
  };
  const requests = [];
  let refuse = false;
  const fetch = async (url, init) => {
    requests.push({ url, ...init });
    return { ok: !refuse };
  };
  const downloads = [];
  URL.createObjectURL = (blob) => { downloads.push(blob); return "blob:1"; };
  URL.revokeObjectURL = () => {};
  const window = { scrollTo() {} };
  const results = [];
"""
# 第 1 张表第 2 行选「不忠实」，第 2 张表第 1 行只填备注，再导出全部有改动的表。
LABEL_OFFLINE = """
  card(1).radio.value = "不忠实";
  card(1).radio.onchange();
  current = 1;
  render();
  const noteInput = card(0).querySelector(".note input");
  noteInput.oninput({ target: { value: "闭馆后的安排没提" } });
  els["#export-all"].onclick();
  // 按字节读：blob.text() 会把开头的 BOM 去掉。
  const bom = { ignoreBOM: true };
  return {
    storage: { ...storage },
    progress: els["#progress"].innerHTML,
    exported: await Promise.all(downloads.map(async (blob) => {
      const bytes = new Uint8Array(await blob.arrayBuffer());
      const decoder = new TextDecoder("utf-8", bom);
      return { bom: [...bytes.slice(0, 3)], text: decoder.decode(bytes) };
    })),
  };
"""
READ_PAGE = """
  return {
    current,
    progress: els["#progress"].innerHTML,
    status: els["#status"].textContent,
    labeled: els["#list"].innerHTML.includes('value="不忠实" checked'),
  };
"""
LABEL_ONLINE = """
  card(0).radio.value = "忠实";
  card(0).radio.onchange();
  await wait(400);
  return {
    requests: [...requests],
    storage: { ...storage },
    status: els["#status"].textContent,
    rows: sheets[0].rows,
  };
"""
READ_AFTER_PUSH = """
  await wait(400);
  return {
    requests: [...requests],
    storage: { ...storage },
    status: els["#status"].textContent,
    rows: sheets[0].rows,
  };
"""
needs_node = pytest.mark.skipif(
    shutil.which("node") is None, reason="页面脚本要在 node 里跑"
)


def _run_page(*scenarios: tuple[dict, str, str]) -> list[dict]:
    """按顺序跑几遍页面脚本。每遍是（内嵌的数据，跑之前在替身里做的事，脚本跑完后的操作）。"""
    template = label_server.PAGE_TEMPLATE.read_text(encoding="utf-8")
    script = template.split("<script>", 1)[1].split("</script>", 1)[0]
    runs = []
    for data, before, actions in scenarios:
        page = script.replace("__DATA__", json.dumps(data, ensure_ascii=False))
        opening = "  results.push(await (async function () {\n"
        runs.append(f"  {before}\n{opening}{page}\n{actions}\n  }})());")
    program = (
        NODE_WORLD
        + "\n".join(runs)
        + "\n  process.stdout.write(JSON.stringify(results));\n})();\n"
    )
    try:
        done = subprocess.run(
            ["node", "-"], input=program, capture_output=True, text=True, check=True
        )
    except subprocess.CalledProcessError as error:
        pytest.fail(error.stderr)
    return json.loads(done.stdout)


@needs_node
def test_page_script_keeps_pending_labels_per_sheet_offline_and_exports_them(
    tmp_path: Path,
) -> None:
    fidelity, no_answer = _write_sheets(tmp_path)
    sheets = label_server.label_sheets(tmp_path)
    # 不连服务：改动只存在浏览器里，下次打开还在；导出的是标过的内容。
    saved, restored = _run_page(
        ({"sheets": sheets, "token": None}, "", LABEL_OFFLINE),
        ({"sheets": sheets, "token": None}, "", READ_PAGE),
    )
    key = "jobpilot-labels:"
    # 每张表用自己的键存待写的条目：共用一个键会把一张表的判定套到别的表的同序号行上。
    assert {k: json.loads(v) for k, v in saved["storage"].items()} == {
        key + fidelity.name: {"1": {"verdict": "不忠实", "note": "", "dirty": True}},
        key + no_answer.name: {
            "0": {"verdict": "", "note": "闭馆后的安排没提", "dirty": True}
        },
    }
    assert "已标 2 / 3 条" in saved["progress"]
    # 导出的文件和计分脚本读的格式一致（BOM、CRLF、必要的引号），放回目录就能用。
    assert [item["text"] for item in saved["exported"]] == [
        "\ufeff" + checks.csv_text(HEADER, [ROWS[0], ["F002", "普通", "不忠实", ""]]),
        "\ufeff"
        + checks.csv_text(HEADER, [["F001", ROWS[0][1], "", "闭馆后的安排没提"]]),
    ]
    assert {tuple(item["bom"]) for item in saved["exported"]} == {(0xEF, 0xBB, 0xBF)}
    assert (restored["current"], restored["labeled"]) == (0, True)
    assert "已标 2 / 3 条" in restored["progress"]


@needs_node
def test_page_script_posts_each_change_and_retries_after_the_server_was_down(
    tmp_path: Path,
) -> None:
    fidelity, no_answer = _write_sheets(tmp_path)
    sheets = label_server.label_sheets(tmp_path)
    online = {"sheets": sheets, "token": "tok"}
    body = {"sheet": fidelity.name, "row": 0, "verdict": "忠实", "note": ""}
    key, other = ("jobpilot-labels:" + f.name for f in (fidelity, no_answer))
    fresh, refused, retried = _run_page(
        (online, "", LABEL_ONLINE),
        (online, "storage = {}; requests.length = 0; refuse = true;", LABEL_ONLINE),
        (online, "requests.length = 0; refuse = false;", READ_AFTER_PUSH),
    )

    def pending(result: dict) -> dict:
        """浏览器里还没写回磁盘的条目，按表。"""
        return {k: json.loads(v) for k, v in result["storage"].items()}

    # 连着服务：每条改动发一次，带令牌；写回之后浏览器里不留待写的条目。
    assert [(r["url"], r["method"]) for r in fresh["requests"]] == [
        ("api/label", "POST")
    ]
    assert json.loads(fresh["requests"][0]["body"]) == body
    assert fresh["requests"][0]["headers"]["X-Label-Token"] == "tok"
    assert (fresh["rows"][0][2:], pending(fresh)) == (
        ["忠实", ""],
        {key: {}, other: {}},
    )
    # 服务没连上：改动留在浏览器里，页面里的行不变。
    assert refused["status"].startswith("没连上本地服务")
    assert (refused["rows"][0][2], pending(refused)) == (
        "",
        {key: {"0": {"verdict": "忠实", "note": "", "dirty": True}}, other: {}},
    )
    # 下次打开自动补写：只写它自己那张表的那一行。
    assert [json.loads(r["body"]) for r in retried["requests"]] == [body]
    assert (retried["rows"][0][2:], pending(retried)) == (
        ["忠实", ""],
        {key: {}, other: {}},
    )
