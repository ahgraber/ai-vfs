"""Hermetic tests for the demo backend.

Nothing here needs a live model server: the chat route is driven with pydantic-ai's
`TestModel` and must stream the Vercel AI v6 wire format (including tool-call parts).
The remaining tests cover the read-only introspection routes over the seeded VFS,
uploads and text extraction, the agent tool renderers and tool sets, the history
compactor, and context-window resolution.
"""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import zipfile

from demo.backend.agent import (
    LINE_MAX_CHARS,
    OUTPUT_MAX_CHARS,
    READ_DEFAULT_LINES,
    AgentDeps,
    _collapse_listing,
    _fmt_exec,
    _render_hits,
    _render_lines,
    build_agent,
    find_files,
    list_dir,
    registered_tool_names,
    run_bash,
    search_content,
    undo,
)
from demo.backend.app import MAX_UPLOAD_BYTES, create_app
from demo.backend.config import Settings
import demo.backend.extract as extract_mod
from demo.backend.extract import (
    ContentExtractor,
    OfficeTextExtractor,
    _strip_ooxml_text,
    _trim_trailing_blank_rows,
    resolve_extractor,
)
from demo.backend.history import SUMMARY_MARKER, _safe_cut, build_compactor
from demo.backend.introspect import diff as introspect_diff, read_file as introspect_read_file
import demo.backend.model_info as model_info_mod
from demo.backend.model_info import resolve_context_window
from demo.backend.vfs_setup import build_world, teardown_world
import httpx
from httpx import ASGITransport, AsyncClient
from pydantic_ai import RunContext
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
import pytest
import pytest_asyncio

from vfs import ExecutionResult, Session
from vfs.errors import NotFoundError
from vfs.models import SearchResult

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

HAS_HARNESS = importlib.util.find_spec("pydantic_ai_harness") is not None
skip_no_harness = pytest.mark.skipif(not HAS_HARNESS, reason="pydantic-ai-harness (codemode extra) not installed")

FILE_TEXT = "alpha\nbravo\ncharlie\ndelta\n"


def _minimal_pdf(text: str) -> bytes:
    """A one-page PDF with `text` in its text layer and a valid xref — enough for liteparse."""
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
    ]
    stream = b"BT /F1 24 Tf 20 100 Td (%s) Tj ET" % text.encode("ascii")
    objs.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    pdf = b"%PDF-1.4\n"
    offsets: list[int] = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n%s\nendobj\n" % (i, body)
    xref_pos = len(pdf)
    pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        pdf += b"%010d 00000 n \n" % off
    pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref_pos)
    return pdf


_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_OOXML = "http://schemas.openxmlformats.org/"


_FIXED_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


def _zip(parts: dict[str, str], *, date_time: tuple[int, int, int, int, int, int] = _FIXED_ZIP_DATE) -> bytes:
    """Zip a mapping of archive-name -> XML string into an OOXML package.

    Each entry is stamped with an explicit `date_time` rather than the process clock, so
    the builder never raises `struct.error` if another test leaves the clock before
    zipfile's 1980 DOS-date floor.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in parts.items():
            info = zipfile.ZipInfo(name, date_time=date_time)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, body)
    return buffer.getvalue()


def _docx(text: str, *, date_time: tuple[int, int, int, int, int, int] = _FIXED_ZIP_DATE) -> bytes:
    """A minimal but structurally valid .docx with one paragraph of `text`."""
    return _zip(
        {
            "[Content_Types].xml": f'<?xml version="1.0"?><Types xmlns="{_OOXML}package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument'
            '.wordprocessingml.document.main+xml"/></Types>',
            "_rels/.rels": f'<?xml version="1.0"?><Relationships xmlns="{_OOXML}package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{_OOXML}officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/></Relationships>',
            "word/document.xml": f'<?xml version="1.0"?><w:document xmlns:w="{_OOXML}wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        },
        date_time=date_time,
    )


def _pptx(text: str, *, date_time: tuple[int, int, int, int, int, int] = _FIXED_ZIP_DATE) -> bytes:
    """A .pptx package with a single slide part holding `text` (enough for the stdlib strip)."""
    return _zip(
        {
            "ppt/slides/slide1.xml": f'<?xml version="1.0"?><p:sld xmlns:p="{_OOXML}presentationml/2006/main" '
            f'xmlns:a="{_OOXML}drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody>'
            f"<a:p><a:r><a:t>{text}</a:t></a:r></a:p>"
            "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
        },
        date_time=date_time,
    )


def _xlsx_with_formulas(*, date_time: tuple[int, int, int, int, int, int] = _FIXED_ZIP_DATE) -> bytes:
    """A one-sheet ("Data") .xlsx: a cached formula (=B1*2 -> 200) and an uncached one (=B1+1)."""
    main = f"{_OOXML}spreadsheetml/2006/main"
    rel = f"{_OOXML}officeDocument/2006/relationships"
    rows = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>100</v></c></row>'
        '<row r="2"><c r="A2"><v>7</v></c>'
        '<c r="B2"><f>B1*2</f><v>200</v></c>'  # cached result present
        '<c r="C2"><f>B1+1</f></c></row>'  # no cached <v> -> openpyxl reads None
    )
    return _zip(
        {
            "[Content_Types].xml": f'<?xml version="1.0"?><Types xmlns="{_OOXML}package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument'
            '.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument'
            '.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument'
            '.spreadsheetml.sharedStrings+xml"/></Types>',
            "_rels/.rels": f'<?xml version="1.0"?><Relationships xmlns="{_OOXML}package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
            "xl/workbook.xml": f'<?xml version="1.0"?><workbook xmlns="{main}" xmlns:r="{rel}">'
            '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": f'<?xml version="1.0"?><Relationships xmlns="{_OOXML}package/2006/relationships">'
            f'<Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/>'
            f'<Relationship Id="rId2" Type="{rel}/sharedStrings" Target="sharedStrings.xml"/></Relationships>',
            "xl/sharedStrings.xml": f'<?xml version="1.0"?><sst xmlns="{main}" count="1" uniqueCount="1">'
            "<si><t>Item</t></si></sst>",
            "xl/worksheets/sheet1.xml": f'<?xml version="1.0"?><worksheet xmlns="{main}"><sheetData>{rows}</sheetData></worksheet>',
        },
        date_time=date_time,
    )


def test_render_lines_without_bounds_returns_full_text():
    assert _render_lines(FILE_TEXT, start=None, end=None) == FILE_TEXT


def test_render_lines_span_is_inclusive_and_numbered():
    assert _render_lines(FILE_TEXT, start=2, end=3) == "2\tbravo\n3\tcharlie"


def test_render_lines_open_bounds_default_to_file_extent():
    assert _render_lines(FILE_TEXT, start=None, end=2) == "1\talpha\n2\tbravo"
    assert _render_lines(FILE_TEXT, start=3, end=None) == "3\tcharlie\n4\tdelta"


def test_render_lines_clamps_out_of_range_bounds():
    assert _render_lines(FILE_TEXT, start=0, end=99) == "1\talpha\n2\tbravo\n3\tcharlie\n4\tdelta"


def test_render_lines_empty_span_reports_file_length():
    assert _render_lines(FILE_TEXT, start=10, end=20) == "(no lines in requested span; file has 4 lines)"


def test_render_lines_default_window_caps_long_file_with_footer():
    text = "\n".join(f"line{i}" for i in range(1, 501)) + "\n"
    out = _render_lines(text, start=None, end=None)
    body, _, footer = out.partition("\n\n-- ")
    assert body.splitlines()[0] == "1\tline1"
    assert body.splitlines()[-1] == f"{READ_DEFAULT_LINES}\tline{READ_DEFAULT_LINES}"
    assert f"line{READ_DEFAULT_LINES + 1}" not in body  # the window stops at the cap
    assert footer == f"showing lines 1-{READ_DEFAULT_LINES} of 500; pass start/end to read more --"


def test_trim_trailing_blank_rows_drops_only_trailing():
    rows = [["1", "2"], ["", ""], ["3", ""], ["", ""], ["", ""]]
    assert _trim_trailing_blank_rows(rows) == [["1", "2"], ["", ""], ["3", ""]]


def test_trim_trailing_blank_rows_all_blank_yields_empty():
    assert _trim_trailing_blank_rows([["", ""], ["", ""]]) == []


def _tool_turn(call_id: str, *, result: str) -> list:
    """One complete read_file tool exchange: an assistant call then its return."""
    return [
        ModelResponse(parts=[ToolCallPart(tool_name="read_file", args={"path": f"/{call_id}"}, tool_call_id=call_id)]),
        ModelRequest(parts=[ToolReturnPart(tool_name="read_file", content=result, tool_call_id=call_id)]),
    ]


def test_safe_cut_never_splits_a_tool_call_from_its_return():
    messages = [
        ModelRequest(parts=[UserPromptPart(content="hi")]),
        *_tool_turn("c1", result="A"),  # indices 1 (call), 2 (return)
        *_tool_turn("c2", result="B"),  # indices 3 (call), 4 (return)
    ]
    # A cut at index 2 would leave c1's call in the head but its return at the boundary;
    # it must snap back to before the call (index 1).
    assert _safe_cut(messages, desired=2) == 1
    # A cut between two complete pairs is already safe.
    assert _safe_cut(messages, desired=3) == 3


@pytest.mark.asyncio
async def test_compactor_summarizes_head_and_keeps_tail_orphan_free():
    compact = build_compactor(TestModel(custom_output_text="BRIEFING"), token_budget=1, keep_tail=2)
    messages = [
        ModelRequest(parts=[UserPromptPart(content="x" * 100)]),
        *_tool_turn("c1", result="y" * 100),
        *_tool_turn("c2", result="z" * 100),
    ]  # 5 messages, well over a 1-token budget

    out = await compact(messages)

    # Head collapses to one summary message; the last two messages are kept verbatim.
    assert len(out) == 3
    assert out[0].parts[0].content.startswith(SUMMARY_MARKER)
    assert "BRIEFING" in out[0].parts[0].content
    # Tool-pair-safe: every surviving return has its call present (c1's return was summarized
    # away together with c1's call, so nothing is orphaned).
    call_ids = {
        p.tool_call_id for m in out if isinstance(m, ModelResponse) for p in m.parts if isinstance(p, ToolCallPart)
    }
    return_ids = {
        p.tool_call_id for m in out if isinstance(m, ModelRequest) for p in m.parts if isinstance(p, ToolReturnPart)
    }
    assert return_ids <= call_ids


@pytest.mark.asyncio
async def test_compactor_leaves_history_under_budget_untouched():
    compact = build_compactor(TestModel(custom_output_text="unused"), token_budget=1_000_000, keep_tail=2)
    messages = [ModelRequest(parts=[UserPromptPart(content="small")]), *_tool_turn("c1", result="ok")]
    assert await compact(messages) is messages


def _stub_models_get(monkeypatch, *, payload=None, exc=None):
    """Replace `model_info.httpx.get` with a stub returning `payload` (200) or raising `exc`."""

    def fake_get(url, *, headers=None, timeout=None):
        if exc is not None:
            raise exc
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(model_info_mod.httpx, "get", fake_get)


def test_resolve_context_window_reads_omlx_max_model_len(monkeypatch):
    _stub_models_get(monkeypatch, payload={"data": [{"id": "Qwen3.6-27B-4bit", "max_model_len": 524288}]})
    assert resolve_context_window("Qwen3.6-27B-4bit", base_url="http://x/v1", api_key="k", fallback=32768) == (
        524288,
        "endpoint:max_model_len",
    )


def test_resolve_context_window_prefers_max_input_tokens(monkeypatch):
    # Both keys present: the Anthropic-shape key wins (first in the candidate list).
    _stub_models_get(monkeypatch, payload={"data": [{"id": "m", "max_input_tokens": 200000, "max_model_len": 999}]})
    assert resolve_context_window("m", base_url="http://x/v1", api_key="k", fallback=32768) == (
        200000,
        "endpoint:max_input_tokens",
    )


def test_resolve_context_window_falls_back_on_null_field(monkeypatch):
    # omlx reports `max_model_len: null` for some models (e.g. MarkItDown).
    _stub_models_get(monkeypatch, payload={"data": [{"id": "MarkItDown", "max_model_len": None}]})
    assert resolve_context_window("MarkItDown", base_url="http://x/v1", api_key="k", fallback=32768) == (
        32768,
        "fallback:no-window-field",
    )


def test_resolve_context_window_falls_back_when_model_not_listed(monkeypatch):
    _stub_models_get(monkeypatch, payload={"data": [{"id": "other", "max_model_len": 8192}]})
    assert resolve_context_window("absent", base_url="http://x/v1", api_key="k", fallback=32768) == (
        32768,
        "fallback:model-not-listed",
    )


def test_resolve_context_window_falls_back_on_connection_error(monkeypatch):
    _stub_models_get(monkeypatch, exc=httpx.ConnectError("refused"))
    assert resolve_context_window("m", base_url="http://x/v1", api_key="k", fallback=32768) == (
        32768,
        "fallback:ConnectError",
    )


def test_render_hits_includes_line_and_context_when_present():
    hits = [
        SearchResult(path="/a.md", line_number=7, match_context="found here"),
        SearchResult(path="/b.md"),
    ]
    assert _render_hits(hits) == "/a.md:7: found here\n/b.md"


def test_render_hits_empty_reports_no_matches():
    assert _render_hits([]) == "(no matches)"


def test_render_hits_says_when_more_matches_may_follow():
    out = _render_hits([SearchResult(path="/a.md")], more=True)
    assert out.splitlines()[0] == "/a.md"
    assert "more may follow" in out.splitlines()[-1]
    assert _render_hits([SearchResult(path="/a.md")]) == "/a.md"


def test_fmt_exec_shows_stderr_and_truncation_on_success():
    result = ExecutionResult(success=True, output="a\nb\n", stderr="ls: note\n", output_truncated=True)
    out = _fmt_exec(result)
    assert out.startswith("a\nb")
    assert "ls: note" in out
    assert "truncated" in out.splitlines()[-1]


def test_fmt_exec_does_not_repeat_stderr_already_in_the_error():
    result = ExecutionResult(
        success=False,
        error_type="nonzero_exit",
        exit_code=1,
        error_message="grep: missing pattern",
        stderr="grep: missing pattern\n",
    )
    assert _fmt_exec(result).count("grep: missing pattern") == 1


def test_fmt_exec_failure_keeps_output_and_stderr_added_after_the_error():
    result = ExecutionResult(
        success=False,
        output="/a.txt:1:hit\n",
        error_type="nonzero_exit",
        exit_code=1,
        error_message="ls: cannot access '/x'",
        stderr="ls: cannot access '/x'\ngrep: output truncated after 200 results\n",
    )
    out = _fmt_exec(result)
    assert out.startswith("ERROR [nonzero_exit]: ls: cannot access '/x'\n/a.txt:1:hit")
    assert out.count("cannot access") == 1
    assert out.endswith("[stderr]\ngrep: output truncated after 200 results")


def test_fmt_exec_plain_success_has_no_extra_lines():
    assert _fmt_exec(ExecutionResult(success=True, output="ok")) == "ok"


def test_fmt_exec_cuts_long_output_but_keeps_the_error_its_head_and_its_tail():
    output = "".join(f"line {n}\n" for n in range(20_000))
    stderr = "".join(f"warning {n}\n" for n in range(20_000))
    result = ExecutionResult(
        success=False,
        output=output,
        error_type="nonzero_exit",
        exit_code=1,
        error_message="make: failed",
        stderr=stderr,
    )
    out = _fmt_exec(result)
    assert len(out) <= OUTPUT_MAX_CHARS + 200
    assert out.startswith("ERROR [nonzero_exit]: make: failed\nline 0\n")
    assert out.endswith("warning 19999")
    assert out.count("characters cut") == 1


def test_render_lines_cuts_a_long_line_and_gives_its_length():
    text = "short\n" + "x" * 5_000 + "\nend\n"
    out = _render_lines(text, start=None, end=None).splitlines()
    assert out[0] == "short" and out[2] == "end"
    assert len(out[1]) <= LINE_MAX_CHARS + 100
    assert "5000 characters" in out[1]


def test_render_hits_keeps_a_window_around_a_match_deep_in_a_long_line():
    line = "a" * 5_000 + "NEEDLE" + "b" * 5_000
    out = _render_hits([SearchResult(path="/min.js", line_number=1, match_context=line)], pattern="NEEDLE")
    assert "NEEDLE" in out
    assert len(out) <= LINE_MAX_CHARS + 200
    assert "10006 characters" in out


def test_render_hits_keeps_the_start_of_a_long_line_without_a_pattern():
    line = "START" + "c" * 5_000
    out = _render_hits([SearchResult(path="/min.js", line_number=1, match_context=line)])
    assert "START" in out and "5005 characters" in out


def test_enabled_sets_all_expands_to_codemode_and_bash(monkeypatch):
    monkeypatch.setenv("AIVFS_TOOLS", "all")
    assert Settings().enabled_sets == {"codemode", "bash"}


def test_enabled_sets_all_unions_with_extra_flags(monkeypatch):
    monkeypatch.setenv("AIVFS_TOOLS", "all,python")
    assert Settings().enabled_sets == {"codemode", "bash", "python"}


def test_enabled_sets_passes_explicit_flags_through(monkeypatch):
    monkeypatch.setenv("AIVFS_TOOLS", "files,bash")
    assert Settings().enabled_sets == {"files", "bash"}


def test_enabled_sets_rejects_unknown_flag(monkeypatch):
    monkeypatch.setenv("AIVFS_TOOLS", "code")  # "code" is not a tool-set name
    with pytest.raises(ValueError, match="AIVFS_TOOLS"):
        _ = Settings().enabled_sets


def test_collapse_listing_folds_subdirs_and_dedupes():
    paths = ["/NORTH-STAR.md", "/README.md", "/specs/auth/spec.md", "/specs/search/spec.md"]
    # Root: files as basenames, one entry per immediate subdir with a trailing slash.
    assert _collapse_listing(paths, path="/") == ["NORTH-STAR.md", "README.md", "specs/"]
    # A nested prefix collapses to its own one level, deduped across deeper files.
    assert _collapse_listing(paths, path="/specs") == ["auth/", "search/"]
    # A leaf directory shows its files.
    assert _collapse_listing(paths, path="/specs/auth") == ["spec.md"]


@pytest_asyncio.fixture
async def client_and_world():
    world = await build_world(REPO_ROOT)
    # call_tools=['list_dir'] exercises one safe, no-mutation tool so the stream
    # carries tool-input/tool-output parts without depending on a real model.
    agent = build_agent(TestModel(call_tools=["list_dir"]), enabled_sets={"files"})
    app = create_app(world, agent=agent, model_name="test-model", enabled_sets={"files"})
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://demo.test") as client:
        yield client, world
    await teardown_world(world)


@pytest_asyncio.fixture
async def world():
    w = await build_world(REPO_ROOT)
    yield w
    await teardown_world(w)


def _ctx(world) -> RunContext[AgentDeps]:
    """A RunContext whose deps carry the world's VFS, scoped to the agent principal."""
    deps = AgentDeps(vfs=world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    return RunContext(deps=deps, model=TestModel(), usage=RunUsage())


@pytest.mark.asyncio
async def test_list_dir_shows_one_level_like_ls(world):
    ctx = _ctx(world)
    entries = (await list_dir(ctx, "/")).splitlines()
    assert "NORTH-STAR.md" in entries  # a file at root, as a bare name
    assert "specs/" in entries  # the subdirectory, surfaced with a trailing slash
    assert not any(e.rstrip("/").find("/") >= 0 for e in entries)  # nothing is a full path


@pytest.mark.asyncio
async def test_list_dir_recursive_returns_full_paths(world):
    ctx = _ctx(world)
    paths = (await list_dir(ctx, "/", recursive=True)).splitlines()
    assert "/NORTH-STAR.md" in paths
    assert any(p.startswith("/specs/") and p.endswith("/spec.md") for p in paths)


@pytest.mark.asyncio
async def test_search_content_greps_file_contents(world):
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    await session.write("/notes.txt", data=b"alpha\nbravo zulu\ncharlie\n")
    out = await search_content(_ctx(world), "bravo")
    assert "/notes.txt:2:" in out and "bravo zulu" in out


@pytest.mark.asyncio
async def test_search_content_says_when_hits_are_cut(world):
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    # The world seeds the repo's specs, so the term must occur in none of them.
    for i in range(100):
        await session.write(f"/many/{i:03}.txt", data=b"qx7needle\n")
    assert "more may follow" not in await search_content(_ctx(world), "qx7needle")

    await session.write("/many/100.txt", data=b"qx7needle\n")
    lines = (await search_content(_ctx(world), "qx7needle")).splitlines()
    assert len([line for line in lines if line.startswith("/many/")]) == 100
    assert "more may follow" in lines[-1]


@pytest.mark.asyncio
async def test_search_content_windows_a_long_line_around_the_match(world):
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    await session.write("/min.js", data=("a" * 5_000 + "zebra_marker" + "b" * 5_000).encode())
    out = await search_content(_ctx(world), "zebra_marker")
    assert "zebra_marker" in out and "characters cut" in out


@pytest.mark.asyncio
async def test_list_dir_says_when_entries_are_cut(world):
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    for i in range(100):
        await session.write(f"/wide/{i:03}.txt", data=b"x")
    assert len((await list_dir(_ctx(world), "/wide")).splitlines()) == 100

    await session.write("/wide/100.txt", data=b"x")
    lines = (await list_dir(_ctx(world), "/wide")).splitlines()
    assert len(lines) == 101
    assert "100 of 101" in lines[-1]


@pytest.mark.asyncio
async def test_run_bash_shows_stderr_of_a_successful_run(world):
    out = await run_bash(_ctx(world), "ls /no-such-dir; echo done")
    assert "ERROR [" not in out
    assert out.startswith("done")
    assert "cannot access '/no-such-dir'" in out


@pytest_asyncio.fixture
async def small_page_world(monkeypatch):
    """A demo world whose collection calls default to pages of 1."""
    monkeypatch.setenv("AIFS_PAGE_SIZE", "1")
    w = await build_world(REPO_ROOT)
    yield w
    await teardown_world(w)


@pytest.mark.asyncio
async def test_introspection_lists_every_version_across_pages(small_page_world):
    world = small_page_world
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    for n in range(3):
        await session.write("/paged.txt", data=f"v{n}".encode())
    result = await introspect_read_file(
        "/paged.txt", vfs=world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id
    )
    assert [v["version_number"] for v in result["versions"]] == [3, 2, 1]


@pytest.mark.asyncio
async def test_introspection_diff_defaults_to_the_two_newest_versions(small_page_world):
    world = small_page_world
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    for n in range(3):
        await session.write("/diffed.txt", data=f"v{n}\n".encode())
    result = await introspect_diff(
        "/diffed.txt", vfs=world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id
    )
    assert (result["older"], result["newer"]) == (2, 3)
    assert "-v1" in result["diff"] and "+v2" in result["diff"]


@pytest.mark.asyncio
async def test_find_files_matches_basename_at_any_depth(world):
    lines = (await find_files(_ctx(world), "spec.md")).splitlines()
    assert lines and all(p.endswith("/spec.md") for p in lines)


@pytest.mark.asyncio
async def test_undo_restores_previous_version_then_toggles(world):
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    await session.write("/doc.txt", data=b"v1 content")
    await session.write("/doc.txt", data=b"v2 content")
    ctx = _ctx(world)

    msg = await undo(ctx, "/doc.txt")
    assert "undid /doc.txt" in msg
    assert await session.read("/doc.txt") == b"v1 content"

    # A second undo appends again, toggling back to the later content (redo).
    await undo(ctx, "/doc.txt")
    assert await session.read("/doc.txt") == b"v2 content"


@pytest.mark.asyncio
async def test_undo_of_an_undone_delete_deletes_again(world):
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    await session.write("/gone.txt", data=b"kept")
    await session.delete("/gone.txt")
    ctx = _ctx(world)

    await undo(ctx, "/gone.txt")
    assert await session.read("/gone.txt") == b"kept"

    msg = await undo(ctx, "/gone.txt")
    assert "deleted again as v4" in msg
    with pytest.raises(NotFoundError):
        await session.read("/gone.txt")


@pytest.mark.asyncio
async def test_undo_reports_nothing_when_single_version(world):
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    await session.write("/once.txt", data=b"only")
    assert "nothing to undo" in await undo(_ctx(world), "/once.txt")


@skip_no_harness
@pytest.mark.asyncio
async def test_code_mode_runs_a_program_that_calls_tools_against_the_vfs(world):
    # Code mode exposes the file tools as async sandbox functions. The harness runs Monty
    # synchronously on the event loop, so tool access must go through awaited tool dispatch
    # (not an `os` mount, which would deadlock the loop). This drives read_file + write_file
    # from inside one `run_code` program and checks the mutation reached the VFS.
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    await session.write("/note.txt", data=b"hello world")

    code = (
        "c = await read_file(path='/note.txt')\n"
        "await write_file(path='/note.txt', content=c.upper())\n"
        "await read_file(path='/note.txt')\n"
    )
    calls = {"i": 0}

    def model_fn(messages, info):
        calls["i"] += 1
        if calls["i"] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name="run_code", args={"code": code})])
        return ModelResponse(parts=[TextPart("done")])

    agent = build_agent(FunctionModel(model_fn), enabled_sets={"codemode"})
    deps = AgentDeps(vfs=world.vfs, namespace_id=world.namespace_id, principal_id=world.agent_id)
    result = await agent.run("uppercase /note.txt", deps=deps)

    assert result.output == "done"
    assert (await session.read("/note.txt")).decode() == "HELLO WORLD"
    assert "run_code" in registered_tool_names({"codemode"})


@pytest.mark.asyncio
async def test_health_reports_model_and_tools(client_and_world):
    client, _ = client_and_world
    resp = await client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["model"] == "test-model"
    assert "read_file" in body["tools"] and "list_dir" in body["tools"]


@pytest.mark.asyncio
async def test_introspection_sees_seeded_specs(client_and_world):
    client, _ = client_and_world
    tree = (await client.get("/api/vfs/tree", params={"directory": "/"})).json()
    assert "/NORTH-STAR.md" in tree["paths"]

    north_star = (await client.get("/api/vfs/file", params={"path": "/NORTH-STAR.md"})).json()
    assert north_star["content"]
    assert north_star["version_number"] is not None


@pytest.mark.asyncio
async def test_introspection_routes_take_version_parameters(client_and_world):
    """The file and diff routes pass their optional query parameters through to the introspection functions."""
    client, world = client_and_world
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.admin_id)
    for text in (b"one\n", b"two\n", b"three\n"):
        await session.write("/versions.txt", data=text)

    first = (await client.get("/api/vfs/file", params={"path": "/versions.txt", "version": 1})).json()
    diffed = (await client.get("/api/vfs/diff", params={"path": "/versions.txt", "older": 1, "newer": 3})).json()

    assert (first["version_number"], first["content"]) == (1, "one\n")
    assert (diffed["older"], diffed["newer"]) == (1, 3)
    assert "-one" in diffed["diff"] and "+three" in diffed["diff"]


@pytest.mark.asyncio
async def test_upload_writes_file_and_appears_in_tree(client_and_world):
    client, _ = client_and_world
    resp = await client.post("/api/vfs/upload", files={"file": ("hello.txt", b"hi there\n", "text/plain")})
    assert resp.status_code == 200
    body = resp.json()
    assert body["path"] == "/uploads/hello.txt"
    assert body["size"] == len(b"hi there\n")

    tree = (await client.get("/api/vfs/tree", params={"directory": "/"})).json()
    assert "/uploads/hello.txt" in tree["paths"]

    got = (await client.get("/api/vfs/file", params={"path": "/uploads/hello.txt"})).json()
    assert got["content"] == "hi there\n"


@pytest.mark.asyncio
async def test_upload_stores_binary_as_opaque_bytes(client_and_world):
    client, world = client_and_world
    # A PNG signature: not valid UTF-8, and no registered extractor, so it stays opaque.
    blob = b"\x89PNG\r\n\x1a\n\x00\x01\x02\x03"
    resp = await client.post("/api/vfs/upload", files={"file": ("pixel.png", blob, "image/png")})
    assert resp.status_code == 200
    body = resp.json()
    assert body["size"] == len(blob)
    assert "derived_paths" not in body  # no extractor for .png -> no sidecar

    # Bytes round-trip exactly through the VFS regardless of type.
    session = Session(world.vfs, namespace_id=world.namespace_id, principal_id=world.admin_id)
    assert await session.read("/uploads/pixel.png") == blob


@pytest.mark.asyncio
async def test_upload_pdf_writes_extracted_text_sidecar(client_and_world):
    client, _ = client_and_world
    pdf = _minimal_pdf("Hello VFS")
    resp = await client.post("/api/vfs/upload", files={"file": ("doc.pdf", pdf, "application/pdf")})
    assert resp.status_code == 200
    body = resp.json()
    assert "extract_error" not in body
    assert body["derived_paths"] == ["/uploads/doc.pdf.md"]

    # Both the original and the derived sidecar appear in the tree.
    tree = (await client.get("/api/vfs/tree", params={"directory": "/"})).json()
    assert "/uploads/doc.pdf" in tree["paths"]
    assert "/uploads/doc.pdf.md" in tree["paths"]

    # The sidecar holds the extracted text — searchable/readable by the ordinary tools.
    sidecar = (await client.get("/api/vfs/file", params={"path": "/uploads/doc.pdf.md"})).json()
    assert "Hello VFS" in sidecar["content"]


@pytest.mark.asyncio
async def test_upload_docx_writes_text_sidecar(client_and_world, monkeypatch):
    monkeypatch.setattr(extract_mod.shutil, "which", lambda _name: None)
    client, _ = client_and_world
    resp = await client.post(
        "/api/vfs/upload",
        files={"file": ("memo.docx", _docx("Hello from DOCX"), _DOCX_MIME)},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "extract_error" not in body
    assert body["derived_paths"] == ["/uploads/memo.docx.txt"]

    sidecar = (await client.get("/api/vfs/file", params={"path": "/uploads/memo.docx.txt"})).json()
    assert "Hello from DOCX" in sidecar["content"]


@pytest.mark.asyncio
async def test_upload_xlsx_writes_one_csv_sidecar_per_sheet_with_cached_values(client_and_world):
    client, _ = client_and_world
    resp = await client.post(
        "/api/vfs/upload",
        files={"file": ("book.xlsx", _xlsx_with_formulas(), _XLSX_MIME)},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "extract_error" not in body
    assert body["derived_paths"] == ["/uploads/book.xlsx.Data.csv"]

    csv_text = (await client.get("/api/vfs/file", params={"path": "/uploads/book.xlsx.Data.csv"})).json()["content"]
    assert "Item" in csv_text and "100" in csv_text
    assert "200" in csv_text  # =B1*2 cached result is surfaced (data_only=True)
    assert "101" not in csv_text  # =B1+1 has no cached value -> empty cell, never recomputed


def test_strip_ooxml_text_reads_docx_and_pptx_runs():
    assert _strip_ooxml_text(_docx("Hello from DOCX")) == "Hello from DOCX"
    assert _strip_ooxml_text(_pptx("Hello from PPTX")) == "Hello from PPTX"


@pytest.mark.parametrize("date_time", [(1980, 1, 1, 0, 0, 0), (2026, 7, 18, 12, 0, 0)])
def test_ooxml_fixtures_stamp_explicit_date_and_ignore_the_clock(date_time):
    # The builder stamps a fixed date_time, so it round-trips at zipfile's 1980 DOS floor
    # and at a present-day date alike, and never consults the process clock (a pre-1980
    # clock would otherwise make zipfile.writestr raise struct.error).
    assert _strip_ooxml_text(_docx("clock immune", date_time=date_time)) == "clock immune"


@pytest.mark.asyncio
async def test_office_extractor_falls_back_to_stdlib_strip_without_soffice(monkeypatch):
    # No LibreOffice on PATH -> the stdlib zip+XML strip path, not liteparse.
    monkeypatch.setattr(extract_mod.shutil, "which", lambda _name: None)
    artifacts = await OfficeTextExtractor().extract(_docx("Fallback text"))
    assert [(a.suffix, a.text) for a in artifacts] == [(".txt", "Fallback text")]


def test_resolve_extractor_dispatches_by_extension_case_insensitively():
    assert isinstance(resolve_extractor(".pdf"), ContentExtractor)
    assert isinstance(resolve_extractor(".PDF"), ContentExtractor)  # extension is lowercased
    assert resolve_extractor(".png") is None  # no registered extractor
    assert resolve_extractor("") is None


@pytest.mark.asyncio
async def test_upload_rejects_oversized_file(client_and_world):
    client, _ = client_and_world
    oversized = b"\x00" * (MAX_UPLOAD_BYTES + 1)
    resp = await client.post("/api/vfs/upload", files={"file": ("big.bin", oversized, "application/octet-stream")})
    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_chat_streams_v6_tool_and_text_parts(client_and_world):
    client, _ = client_and_world
    body = {
        "trigger": "submit-message",
        "id": "conv-1",
        "messages": [
            {"id": "m1", "role": "user", "parts": [{"type": "text", "text": "List everything under /specs."}]}
        ],
    }
    seen: set[str] = set()
    async with client.stream("POST", "/api/chat", json=body) as resp:
        assert resp.status_code == 200
        async for line in resp.aiter_lines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[len("data:") :].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                seen.add(json.loads(payload).get("type", ""))
            except json.JSONDecodeError:
                continue

    # v6 tool-call lifecycle and a final text stream must both be present.
    assert "tool-input-available" in seen
    assert "tool-output-available" in seen
    assert {"text-start", "text-delta"} & seen
    assert "finish" in seen
