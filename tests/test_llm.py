from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_engine import llm  # noqa: E402


CONFIG_TOML = """
default_provider = "cloud"

[providers.cloud]
base_url = "https://api.example.test/v1"
api_key_cmd = "printf SECRET-NEW-1234567890"
default_model = "glm"
context_tokens = 1000000
max_output_tokens = 32768

[providers.cloud.models.glm]
id = "zai-org/glm-5.3-flash"
reasoning_efforts = ["low", "high", "max"]

[providers.cloud.models.ds]
id = "deepseek-ai/deepseek-v4.1-flash-1017"
aliases = ["deepseek"]

[providers.local]
base_url = "http://127.0.0.1:11434/v1"
timeout = 600

[providers.local.models.qwen]
id = "qwen3:8b"
context_tokens = 8192
max_output_tokens = 2048
"""


class _FakeHttpResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _OllamaLikeHandler(BaseHTTPRequestHandler):
    """Mimics Ollama's documented /v1 surface: key ignored, models list, chat completions with usage."""

    requests: list[dict] = []

    def log_message(self, *args):
        pass

    def _send(self, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.requests.append({"path": self.path, "auth": self.headers.get("Authorization")})
        self._send({"object": "list", "data": [{"id": "qwen3:8b", "object": "model", "created": 1790000000, "owned_by": "library"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        user = body["messages"][-1]["content"]
        text = user if isinstance(user, str) else user[0]["text"]
        self._send({
            "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": f"seen {len(text)} chars"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": len(text) // 3, "completion_tokens": 4, "total_tokens": len(text) // 3 + 4},
        })


class LlmWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name)
        self.cfg_path = self.tmp / "llm.toml"
        self.cfg_path.write_text(CONFIG_TOML, encoding="utf-8")
        llm._KEY_CACHE.clear()
        self.raw_dir = self.tmp / "raw-spill"

    def _base_env(self) -> dict[str, str]:
        return {
            "MYSELF_LLM_CONFIG": str(self.cfg_path),
            "MYSELF_LLM_RAW_DIR": str(self.raw_dir),
            "MYSELF_LLM_API_KEY": "",
            "MYSELF_LLM_BASE_URL": "",
            "MYSELF_LLM_MODEL": "",
        }

    def test_resolve_config_providers_aliases_limits_and_key_cmd(self):
        with patch.dict(os.environ, self._base_env(), clear=False):
            cfg = llm.resolve_config()
            self.assertEqual((cfg.provider_id, cfg.model), ("cloud", "zai-org/glm-5.3-flash"))
            self.assertEqual(cfg.api_key, "SECRET-NEW-1234567890")
            self.assertNotIn("SECRET-NEW-1234567890", repr(cfg))
            self.assertEqual((cfg.context_tokens, cfg.max_output_tokens), (1000000, 32768))
            self.assertEqual(cfg.reasoning_efforts, ("low", "high", "max"))

            cfg_alias = llm.resolve_config(model="DeepSeek")
            self.assertEqual(cfg_alias.model, "deepseek-ai/deepseek-v4.1-flash-1017")
            self.assertEqual(cfg_alias.reasoning_efforts, ())

            cfg_future = llm.resolve_config(model="vendor/new-model")
            self.assertEqual((cfg_future.provider_id, cfg_future.model), ("cloud", "vendor/new-model"))
            self.assertEqual(cfg_future.context_tokens, 1000000)

            local = llm.resolve_config(model="qwen")
            self.assertEqual((local.provider_id, local.model, local.api_key), ("local", "qwen3:8b", ""))
            self.assertEqual((local.context_tokens, local.max_output_tokens, local.timeout), (8192, 2048, 600))
            self.assertEqual(llm.resolve_config(provider_id="local").model, "qwen3:8b")

            with self.assertRaises(llm.LlmError):
                llm.resolve_config(provider_id="missing")

    def test_env_only_mode_and_missing_config_message(self):
        env = {**self._base_env(), "MYSELF_LLM_CONFIG": str(self.tmp / "absent.toml")}
        with patch.dict(os.environ, env, clear=False):
            self.assertFalse(llm.is_configured())
            with self.assertRaises(llm.LlmError) as ctx:
                llm.resolve_config()
            self.assertIn("[providers.local]", str(ctx.exception))
        env.update({"MYSELF_LLM_BASE_URL": "http://localhost:8080/v1/", "MYSELF_LLM_MODEL": "local-gguf"})
        with patch.dict(os.environ, env, clear=False):
            self.assertTrue(llm.is_configured())
            cfg = llm.resolve_config()
            self.assertEqual((cfg.provider_id, cfg.base_url, cfg.model, cfg.api_key), ("env", "http://localhost:8080/v1", "local-gguf", ""))

    def test_api_key_cmd_failure_does_not_echo_output(self):
        self.cfg_path.write_text(
            '[providers.p]\nbase_url = "http://x/v1"\ndefault_model = "m"\n'
            'api_key_cmd = "echo LEAKED-SECRET; exit 3"\n',
            encoding="utf-8",
        )
        with patch.dict(os.environ, self._base_env(), clear=False):
            with self.assertRaises(llm.LlmError) as ctx:
                llm.resolve_config()
        self.assertIn("exit 3", str(ctx.exception))
        self.assertNotIn("LEAKED-SECRET", str(ctx.exception))

    def test_chunk_budget_follows_model_context(self):
        big = llm.LlmConfig(api_key="", base_url="u", model="m", provider_id="p", context_tokens=1_000_000, max_output_tokens=32768)
        self.assertEqual(llm.chunk_bytes_for(big, 16384), llm.MAX_CHUNK_BYTES)
        small = llm.LlmConfig(api_key="", base_url="u", model="m", provider_id="p", context_tokens=8192, max_output_tokens=2048)
        self.assertEqual(llm.chunk_bytes_for(small, 16384), (8192 - 2048 - llm.PROMPT_OVERHEAD_TOKENS) * llm.BYTES_PER_TOKEN)
        tiny = llm.LlmConfig(api_key="", base_url="u", model="m", provider_id="p", context_tokens=4096, max_output_tokens=4096)
        with self.assertRaises(llm.LlmError):
            llm.chunk_bytes_for(tiny, 4096)

    def test_local_openai_compatible_server_without_key_and_small_context(self):
        _OllamaLikeHandler.requests = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _OllamaLikeHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.cfg_path.write_text(
            f'default_provider = "local"\n[providers.local]\nbase_url = "http://127.0.0.1:{server.server_port}/v1"\n'
            'default_model = "qwen"\n[providers.local.models.qwen]\nid = "qwen3:8b"\n'
            'context_tokens = 8192\nmax_output_tokens = 2048\nreasoning_efforts = ["low", "medium", "high"]\n',
            encoding="utf-8",
        )
        doc = self.tmp / "big.log"
        doc.write_text("".join(f"row {i:05d} " + "x" * 60 + "\n" for i in range(600)), encoding="utf-8")
        out = io.StringIO()
        with patch.dict(os.environ, self._base_env(), clear=False), redirect_stdout(out):
            self.assertEqual(llm.main(["models", "--json"]), 0)
            models = json.loads(out.getvalue())
            self.assertEqual(models["live_models"], ["qwen3:8b"])
            self.assertEqual(llm.main(["ask", "-p", "ringkas", "-f", str(doc)]), 0)
        chats = [r for r in _OllamaLikeHandler.requests if r["path"] == "/v1/chat/completions"]
        self.assertTrue(all(r["auth"] is None for r in _OllamaLikeHandler.requests))
        # 600 rows x ~72 B exceed the 8192-token context budget, so ask must map-reduce; "max" maps to "high".
        self.assertGreater(len(chats), 2)
        budget = (8192 - 2048 - llm.PROMPT_OVERHEAD_TOKENS) * llm.BYTES_PER_TOKEN
        for req in chats[:-1]:
            self.assertLessEqual(len(req["body"]["messages"][-1]["content"].encode("utf-8")), budget + 1024)
            self.assertLessEqual(req["body"]["max_tokens"], 2048)
            self.assertEqual(req["body"]["reasoning_effort"], "high")

    def _http_error(self, url: str, code: int, msg: str, body: bytes) -> urllib.error.HTTPError:
        err = urllib.error.HTTPError(url, code, msg, None, io.BytesIO(body))
        self.addCleanup(err.close)
        return err

    def test_http_error_never_leaks_api_key(self):
        secret = "SUPER-SECRET-TOKEN-999"
        err = self._http_error(
            "https://api.example.test/v1/chat/completions",
            401,
            "Unauthorized",
            f"invalid bearer {secret}".encode("utf-8"),
        )
        with patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(llm.LlmError) as ctx:
                llm._http_json("https://api.example.test/v1/models", api_key=secret)
        self.assertNotIn(secret, str(ctx.exception))
        self.assertIn("<REDACTED>", str(ctx.exception))

    def test_pipe_below_threshold_is_zero_call_passthrough(self):
        small_input = "\n".join(f"line {i}" for i in range(1, 21)) + "\n"
        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("sys.stdin", io.StringIO(small_input)),
            patch("urllib.request.urlopen") as mock_open,
            redirect_stdout(out),
        ):
            rc = llm.main(["pipe", "-q", "cek error"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), small_input)
        mock_open.assert_not_called()
        self.assertFalse(self.raw_dir.exists())

    def test_pipe_above_threshold_saves_0600_raw_and_digests(self):
        big_lines = [f"ok line {i}" for i in range(1, 241)]
        big_lines[141] = "ERROR_SENTINEL: foo.cc:99 failed"
        big_input = "\n".join(big_lines) + "\n"
        captured_payloads = []

        def fake_urlopen(req, timeout=90):
            captured_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse(
                {
                    "model": "zai-org/glm-5.3-flash",
                    "choices": [{"message": {"content": "- L142: ERROR_SENTINEL: foo.cc:99 failed"}, "finish_reason": "stop"}],
                }
            )

        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("sys.stdin", io.StringIO(big_input)),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            redirect_stdout(out),
        ):
            rc = llm.main(["pipe", "-q", "cari error"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("L142: ERROR_SENTINEL", text)
        raw_files = list(self.raw_dir.glob("llm-*.raw.txt"))
        self.assertEqual(len(raw_files), 1)
        self.assertEqual(stat.S_IMODE(raw_files[0].stat().st_mode), 0o600)
        self.assertEqual(raw_files[0].read_text(encoding="utf-8"), big_input)
        self.assertIn(str(raw_files[0]), text)
        self.assertIn("L142: ERROR_SENTINEL: foo.cc:99 failed", captured_payloads[0]["messages"][-1]["content"])
        self.assertEqual(captured_payloads[0].get("reasoning_effort"), "low")
        self.assertEqual(captured_payloads[0].get("max_tokens"), 8192)

    def test_pipe_without_query_spills_and_previews_without_llm_call(self):
        lines = [f"step {i} ok" for i in range(1, 301)]
        lines[120] = "pkg/foo.go:42: undefined: Bar (compile error)"
        lines[121] = "pkg/foo.go:42: undefined: Bar (compile error)"
        lines[150] = "CUSTOM_MARK reached"
        big_input = "\n".join(lines) + "\n"
        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("sys.stdin", io.StringIO(big_input)),
            patch("urllib.request.urlopen") as mock_open,
            redirect_stdout(out),
        ):
            rc = llm.main(["pipe", "-g", "CUSTOM_MARK"])
        self.assertEqual(rc, 0)
        mock_open.assert_not_called()
        text = out.getvalue()
        raw_files = list(self.raw_dir.glob("llm-*.raw.txt"))
        self.assertEqual(len(raw_files), 1)
        self.assertEqual(raw_files[0].read_text(encoding="utf-8"), big_input)
        self.assertIn(str(raw_files[0]), text)
        self.assertIn("L1: step 1 ok", text)
        self.assertEqual(text.count("undefined: Bar"), 1)
        self.assertIn("L121: pkg/foo.go:42", text)
        self.assertIn("L151: CUSTOM_MARK reached", text)
        self.assertIn("L300: step 300 ok", text)
        self.assertNotIn("L200: step 200 ok", text)

        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("sys.stdin", io.StringIO(big_input)),
            patch("urllib.request.urlopen") as mock_open,
            redirect_stdout(out),
        ):
            llm.main(["pipe", "--json"])
        data = json.loads(out.getvalue())
        self.assertEqual(data["mode"], "spilled")
        self.assertEqual(data["matches"], ["L121: pkg/foo.go:42: undefined: Bar (compile error)"])
        self.assertEqual(len(data["tail"]), llm.PIPE_TAIL_LINES)

    def test_ask_appends_sources_rule_and_flags_out_of_span_citations(self):
        doc = self.tmp / "guide.md"
        doc.write_text("\n".join(f"baris {i}" for i in range(1, 101)), encoding="utf-8")
        payloads = []

        def fake_urlopen(req, timeout=90):
            payloads.append(json.loads(req.data.decode("utf-8")))
            content = f"Jawab.\nSources: {doc}:L12-L20, guide.md:L50-L140, other.md:L900-L901"
            return _FakeHttpResponse({"model": "m", "choices": [{"message": {"content": content}, "finish_reason": "stop"}]})

        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            redirect_stdout(out),
        ):
            rc = llm.main(["ask", "-p", "apa isinya", "-f", f"{doc}:1-60"])
        self.assertEqual(rc, 0)
        self.assertIn("Sources:", payloads[0]["messages"][-1]["content"])
        check = out.getvalue().splitlines()[-1]
        self.assertIn("citation check: guide.md:L50-L140 (sent L1-L60)", check)
        self.assertNotIn("L12-L20", check)
        self.assertNotIn("other.md", check)

    def test_search_returns_verified_ranges_from_files_and_rg_prefilter(self):
        src = self.tmp / "src"
        src.mkdir()
        auth = src / "auth.py"
        auth.write_text("\n".join(["import os"] + [f"x{i} = {i}" for i in range(2, 40)] + ["def refresh_token():", "    return 1"]), encoding="utf-8")
        (src / "other.py").write_text("print('nothing here')\n", encoding="utf-8")
        payloads = []
        reply = {"locations": [
            {"path": str(auth), "start": 40, "end": 99, "why": "refresh logic"},
            {"path": str(auth), "start": 500, "end": 510, "why": "past EOF"},
            {"path": "/nope/ghost.py", "start": 1, "end": 2, "why": "not an input"},
            {"path": f"{auth} (lines 1..41 of 41)", "start": 1, "end": 1, "why": "header copied"},
        ]}

        def fake_urlopen(req, timeout=90):
            payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse({"model": "m", "choices": [{"message": {"content": json.dumps(reply)}, "finish_reason": "stop"}]})

        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            redirect_stdout(out),
        ):
            rc = llm.main(["search", "-q", "where is the token refreshed", str(auth)])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn(f"{auth}:L40-L41  refresh logic", text)
        self.assertIn(f"{auth}:L1-L1  header copied", text)
        self.assertIn("dropped invalid", text)
        self.assertNotIn(f"{auth}:L500", text.split("]", 1)[1])
        self.assertEqual(payloads[0]["response_format"]["json_schema"]["schema"]["properties"]["locations"]["type"], "array")
        self.assertEqual(payloads[0].get("reasoning_effort"), "max")

        if not shutil.which("rg"):
            self.skipTest("rg not installed")
        payloads.clear()
        reply["locations"] = [{"path": str(auth), "start": 40, "end": 41, "why": "def"}]
        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            redirect_stdout(out),
        ):
            rc = llm.main(["search", "-q", "token refresh", "-k", "REFRESH_token", "--json", str(src)])
        self.assertEqual(rc, 0)
        sent = payloads[0]["messages"][-1]["content"]
        self.assertIn(f"=== FILE: {auth} ===", sent)
        self.assertIn("L40: def refresh_token():", sent)
        self.assertNotIn("other.py", sent)
        self.assertEqual(json.loads(out.getvalue())["locations"][0]["end"], 41)

        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen") as mock_open,
            redirect_stdout(out),
        ):
            self.assertEqual(llm.main(["search", "-q", "x", "-k", "absent_term_zz", str(src)]), 1)
        mock_open.assert_not_called()
        with patch.dict(os.environ, self._base_env(), clear=False), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(llm.main(["search", "-q", "x", str(src)]), 1)
        self.assertIn("need -k", err.getvalue())

    def test_pipe_api_failure_falls_back_without_losing_data(self):
        big_input = "\n".join(f"log row {i}" for i in range(1, 260)) + "\n"
        err = self._http_error("https://api.example.test/v1/chat/completions", 500, "Server Error", b"boom")
        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("sys.stdin", io.StringIO(big_input)),
            patch("urllib.request.urlopen", side_effect=err),
            patch("time.sleep"),
            redirect_stdout(out),
        ):
            rc = llm.main(["pipe", "-q", "cari error"])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("FALLBACK", text)
        self.assertIn("L259: log row 259", text)
        raw_files = list(self.raw_dir.glob("llm-*.raw.txt"))
        self.assertEqual(len(raw_files), 1)
        self.assertEqual(raw_files[0].read_text(encoding="utf-8"), big_input)

    def test_ask_file_slice_auto_chunking_and_json_empty_retries(self):
        sample = self.tmp / "sample.log"
        sample.write_text("\n".join(f"row-{i:04d} " + ("x" * 60) for i in range(1, 81)), encoding="utf-8")

        sliced = llm.read_file_spec(f"{sample}:10-15")
        self.assertIn("lines 10..15 of 80", sliced)
        self.assertIn("L10: row-0010", sliced)
        self.assertNotIn("L9:", sliced)

        # Auto-chunking on small chunk_bytes triggers parallel chunk extraction + reduce pass.
        calls = []

        def fake_chunk_api(req, timeout=90):
            payload = json.loads(req.data.decode("utf-8"))
            calls.append(payload)
            return _FakeHttpResponse(
                {
                    "model": "zai-org/glm-5.3-flash",
                    "choices": [{"message": {"content": "chunk finding"}, "finish_reason": "stop"}],
                }
            )

        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_chunk_api),
            redirect_stdout(out),
        ):
            rc = llm.main(["ask", "-p", "ringkas", "-f", str(sample), "--chunk-bytes", "2000", "--concurrency", "2"])
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(calls), 3)  # >=2 chunks + 1 reduce pass
        chunk_msgs = [c["messages"][1]["content"] for c in calls[:-1]]
        # Every continuation chunk still names its file so citations can be `path:Lx-Ly`.
        for msg in chunk_msgs:
            self.assertIn(f"=== FILE: {sample}", msg)
        self.assertTrue(any("(continued)" in msg for msg in chunk_msgs[1:]))
        self.assertIn("<path>:L<start>-L<end>", calls[0]["messages"][0]["content"])
        self.assertEqual(calls[0].get("reasoning_effort"), "max")
        self.assertEqual(calls[0].get("max_tokens"), 8192)
        self.assertEqual(calls[-1].get("max_tokens"), 16384)

        # JSON repair retry on malformed output.
        cfg = llm.LlmConfig(
            api_key="k", base_url="https://api.example.test/v1", model="zai-org/glm-5.3-flash", provider_id="env",
            max_output_tokens=32768, reasoning_efforts=("low", "high", "max"),
        )
        json_replies = iter(
            [
                _FakeHttpResponse({"choices": [{"message": {"content": "not json"}, "finish_reason": "stop"}]}),
                _FakeHttpResponse({"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}),
            ]
        )
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: next(json_replies)):
            res = llm.call_chat(cfg, [{"role": "user", "content": "cek"}], json_mode=True, retry_delay=0)
        self.assertEqual(res["parsed"], {"ok": True})

        # Empty content retry with bumped max_tokens and lowered reasoning_effort on finish_reason="length".
        seen_payloads = []
        empty_replies = iter(
            [
                _FakeHttpResponse({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]}),
                _FakeHttpResponse({"choices": [{"message": {"content": "recovered"}, "finish_reason": "stop"}]}),
            ]
        )

        def fake_empty_api(req, timeout=90):
            seen_payloads.append(json.loads(req.data.decode("utf-8")))
            return next(empty_replies)

        with patch("urllib.request.urlopen", side_effect=fake_empty_api):
            res2 = llm.call_chat(
                cfg,
                [{"role": "user", "content": "cek"}],
                max_tokens=512,
                retry_delay=0,
                reasoning_effort="high",
            )
        self.assertEqual(res2["content"], "recovered")
        self.assertEqual(seen_payloads[0]["max_tokens"], 512)
        self.assertEqual(seen_payloads[0]["reasoning_effort"], "high")
        self.assertGreaterEqual(seen_payloads[1]["max_tokens"], 16384)
        self.assertEqual(seen_payloads[1]["reasoning_effort"], "low")

        # Partial content cut by the token limit is retried, then flagged instead of passed off as complete.
        cut_replies = iter(
            [
                _FakeHttpResponse({"choices": [{"message": {"content": "## Jawaban\n- poin satu"}, "finish_reason": "length"}]}),
                _FakeHttpResponse({"choices": [{"message": {"content": "## Jawaban\n- poin satu\n- poin du"}, "finish_reason": "length"}]}),
            ]
        )
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: next(cut_replies)):
            res3 = llm.call_chat(cfg, [{"role": "user", "content": "cek"}], max_tokens=4096, retry_delay=0)
        self.assertTrue(res3["content"].startswith("## Jawaban\n- poin satu\n- poin du"))
        self.assertTrue(res3["content"].endswith(llm.TRUNCATED_MARKER))

    def test_map_preserves_order_and_isolates_item_failure(self):
        spec = self.tmp / "jobs.jsonl"
        spec.write_text(
            "\n".join(
                [
                    json.dumps({"id": "s1", "input": "alpha"}),
                    json.dumps({"id": "s2", "input": "FAIL_ITEM"}),
                    json.dumps({"id": "s3", "input": "gamma"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        def fake_map_api(req, timeout=90):
            body = json.loads(req.data.decode("utf-8"))
            user_txt = body["messages"][-1]["content"]
            if "FAIL_ITEM" in user_txt:
                raise self._http_error("https://api.example.test/v1/chat/completions", 400, "Bad", b"bad item")
            if "alpha" in user_txt:
                return _FakeHttpResponse({"choices": [{"message": {"content": '{"tag": "a"}'}, "finish_reason": "stop"}]})
            return _FakeHttpResponse({"choices": [{"message": {"content": '{"tag": "g"}'}, "finish_reason": "stop"}]})

        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_map_api),
            redirect_stdout(out),
        ):
            rc = llm.main(["map", "--spec", str(spec), "-p", "klasifikasi JSON", "--json", "--concurrency", "3"])
        self.assertEqual(rc, 1)  # 1 item failed
        data = json.loads(out.getvalue())
        self.assertEqual(data["total"], 3)
        self.assertEqual(data["succeeded"], 2)
        self.assertEqual(data["failed"], 1)
        self.assertEqual([r["id"] for r in data["results"]], ["s1", "s2", "s3"])
        self.assertTrue(data["results"][0]["ok"])
        self.assertEqual(data["results"][0]["result"], {"tag": "a"})
        self.assertFalse(data["results"][1]["ok"])
        self.assertTrue(data["results"][2]["ok"])
        self.assertEqual(data["results"][2]["result"], {"tag": "g"})

    def test_reasoning_effort_400_fallback_and_map_defaults(self):
        cfg = llm.LlmConfig(
            api_key="k",
            base_url="https://api.example.com/v1",
            model="custom-model",
            provider_id="custom",
        )
        seen = []

        def fake_400_then_ok(req, timeout=90):
            body = json.loads(req.data.decode("utf-8"))
            seen.append(body)
            if "reasoning_effort" in body:
                raise self._http_error(
                    req.full_url,
                    400,
                    "Bad Request",
                    b'{"error":"Unknown parameter: reasoning_effort"}',
                )
            return _FakeHttpResponse({"choices": [{"message": {"content": "ok-fallback"}, "finish_reason": "stop"}]})

        with patch("urllib.request.urlopen", side_effect=fake_400_then_ok):
            res = llm.call_chat(cfg, [{"role": "user", "content": "cek"}], reasoning_effort="high", retry_delay=0)
        self.assertEqual(res["content"], "ok-fallback")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].get("reasoning_effort"), "high")
        self.assertNotIn("reasoning_effort", seen[1])

        spec = self.tmp / "effort.jsonl"
        spec.write_text(
            "\n".join(
                [
                    json.dumps({"id": "j1", "input": "one"}),
                    json.dumps({"id": "j2", "input": "two", "reasoning_effort": "low"}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        map_payloads = []

        def fake_map_effort(req, timeout=90):
            body = json.loads(req.data.decode("utf-8"))
            map_payloads.append(body)
            return _FakeHttpResponse({"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]})

        out = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_map_effort),
            redirect_stdout(out),
        ):
            rc = llm.main(["map", "--spec", str(spec), "-p", "ringkas", "--concurrency", "1"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(map_payloads), 2)
        self.assertEqual(map_payloads[0].get("reasoning_effort"), "high")
        self.assertEqual(map_payloads[0].get("max_tokens"), 8192)
        self.assertEqual(map_payloads[1].get("reasoning_effort"), "low")

        # Multi-file `-f A B` works without repeating `-f`.
        f1 = self.tmp / "a.md"
        f2 = self.tmp / "b.md"
        f1.write_text("alpha-body\n", encoding="utf-8")
        f2.write_text("beta-body\n", encoding="utf-8")
        ask_payloads = []

        def fake_multi_ask(req, timeout=90):
            ask_payloads.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse({"choices": [{"message": {"content": "merged"}, "finish_reason": "stop"}]})

        out2 = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_multi_ask),
            redirect_stdout(out2),
        ):
            rc2 = llm.main(["ask", "-p", "bandingkan", "-f", str(f1), str(f2)])
        self.assertEqual(rc2, 0)
        user_content = ask_payloads[0]["messages"][-1]["content"]
        self.assertIn("alpha-body", user_content)
        self.assertIn("beta-body", user_content)
        self.assertIn(f"=== END FILE: {f1} ===", user_content)

    def test_reasoning_effort_normalization_from_configured_levels(self):
        glm = ("low", "high", "max")
        self.assertEqual(llm.normalize_reasoning_effort(glm, "none"), "low")
        self.assertEqual(llm.normalize_reasoning_effort(glm, "medium"), "high")
        self.assertEqual(llm.normalize_reasoning_effort(glm, "max"), "max")
        self.assertEqual(llm.normalize_reasoning_effort(glm, None, default="high"), "high")
        self.assertEqual(llm.normalize_reasoning_effort((), "none"), "none")
        self.assertEqual(llm.normalize_reasoning_effort((), "medium"), "medium")
        self.assertEqual(llm._step_down_effort(glm, "max"), "high")
        self.assertEqual(llm._step_down_effort(glm, "high"), "low")
        self.assertEqual(llm._step_down_effort((), "high"), "medium")
        self.assertEqual(llm._step_down_effort((), "low"), "low")

    def test_length_recovery_preserves_effort_and_truncated_json_error(self):
        cfg = llm.LlmConfig(
            api_key="k",
            base_url="https://api.example.test/v1",
            model="zai-org/glm-5.3-flash",
            provider_id="env",
            max_output_tokens=32768,
            reasoning_efforts=("low", "high", "max"),
        )
        seen = []
        replies = iter(
            [
                _FakeHttpResponse(
                    {
                        "choices": [{"message": {"content": "jawaban parsial"}, "finish_reason": "length"}],
                        "usage": {
                            "prompt_tokens": 500,
                            "completion_tokens": 8192,
                            "completion_tokens_details": {"reasoning_tokens": 2000},
                        },
                    }
                ),
                _FakeHttpResponse(
                    {
                        "choices": [{"message": {"content": "jawaban lengkap"}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 500,
                            "completion_tokens": 9000,
                            "completion_tokens_details": {"reasoning_tokens": 2100},
                        },
                    }
                ),
            ]
        )

        def fake_api(req, timeout=90):
            seen.append(json.loads(req.data.decode("utf-8")))
            return next(replies)

        with patch("urllib.request.urlopen", side_effect=fake_api):
            res = llm.call_chat(
                cfg,
                [{"role": "user", "content": "analisis"}],
                max_tokens=8192,
                reasoning_effort="max",
                retry_delay=0,
            )
        self.assertEqual(res["content"], "jawaban lengkap")
        self.assertEqual(seen[0]["max_tokens"], 8192)
        self.assertEqual(seen[1]["max_tokens"], 32768)
        self.assertEqual(seen[1]["reasoning_effort"], "max")

        trunc_json = iter(
            [
                _FakeHttpResponse({"choices": [{"message": {"content": '{"a": 1'}, "finish_reason": "length"}]}),
                _FakeHttpResponse({"choices": [{"message": {"content": '{"a": 1, "b":'}, "finish_reason": "length"}]}),
            ]
        )
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: next(trunc_json)):
            with self.assertRaises(llm.LlmError) as ctx:
                llm.call_chat(cfg, [{"role": "user", "content": "cek"}], max_tokens=4096, json_mode=True, retry_delay=0)
        self.assertIn("JSON output truncated", str(ctx.exception))

    def test_transport_retry_separate_from_json_quality_retry(self):
        cfg = llm.LlmConfig(
            api_key="k",
            base_url="https://api.example.test/v1",
            model="zai-org/glm-5.3-flash",
            provider_id="env",
        )
        seq = iter(
            [
                self._http_error("https://api.example.test/v1/chat/completions", 503, "Unavailable", b"busy"),
                _FakeHttpResponse({"choices": [{"message": {"content": "bukan json"}, "finish_reason": "stop"}]}),
                _FakeHttpResponse({"choices": [{"message": {"content": '{"ok": 1}'}, "finish_reason": "stop"}]}),
            ]
        )

        def fake_seq(req, timeout=90):
            nxt = next(seq)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        with patch("urllib.request.urlopen", side_effect=fake_seq):
            res = llm.call_chat(cfg, [{"role": "user", "content": "cek"}], json_mode=True, retry_delay=0)
        self.assertEqual(res["parsed"], {"ok": 1})

    def test_json_schema_strict_and_embedded_fence_parse(self):
        self.assertEqual(llm._parse_json_object('Hasil:\n```json\n{"x": 42}\n```'), {"x": 42})
        captured = []

        def fake_schema_api(req, timeout=90):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse(
                {
                    "model": "zai-org/glm-5.3-flash",
                    "choices": [{"message": {"content": '{"n": 7}'}, "finish_reason": "stop"}],
                }
            )

        out = io.StringIO()
        schema_str = '{"type":"object","properties":{"n":{"type":"integer"}},"required":["n"]}'
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("sys.stdin", io.StringIO("")),
            patch("urllib.request.urlopen", side_effect=fake_schema_api),
            redirect_stdout(out),
        ):
            rc = llm.main(["ask", "-p", "berapa", "--json-schema", schema_str])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue()), {"n": 7})
        rf = captured[0]["response_format"]
        self.assertEqual(rf["type"], "json_schema")
        self.assertTrue(rf["json_schema"]["strict"])
        self.assertIs(rf["json_schema"]["schema"]["additionalProperties"], False)
        self.assertEqual(captured[0]["temperature"], 0.0)

    def test_multimodal_image_input_and_binary_file_rejection(self):
        png_path = self.tmp / "pixel.png"
        png_path.write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        )
        captured = []

        def fake_img_api(req, timeout=90):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeHttpResponse(
                {
                    "model": "deepseek-ai/deepseek-v4.1-flash-1017",
                    "choices": [{"message": {"content": "1x1 image"}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 120,
                        "completion_tokens": 10,
                        "prompt_tokens_details": {"image_tokens": 85},
                    },
                }
            )

        out = io.StringIO()
        err = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_img_api),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = llm.main(["ask", "-m", "ds", "-p", "deskripsi", "-f", str(png_path), "--stats"])
        self.assertEqual(rc, 0)
        user_content = captured[0]["messages"][-1]["content"]
        self.assertIsInstance(user_content, list)
        self.assertEqual(user_content[1]["type"], "image_url")
        self.assertTrue(user_content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        self.assertIn("img=85", err.getvalue())

        bin_path = self.tmp / "doc.pdf"
        bin_path.write_bytes(b"%PDF-1.7\n\x00\x01\x02binary")
        with self.assertRaises(llm.LlmError) as ctx:
            llm.read_file_spec(str(bin_path))
        self.assertIn("myself.py doc read", str(ctx.exception))

    def test_usage_aggregation_across_chunks_and_map_overrides(self):
        sample = self.tmp / "big.txt"
        sample.write_text("\n".join(f"row-{i:04d} " + ("z" * 60) for i in range(1, 81)), encoding="utf-8")

        def fake_usage_api(req, timeout=90):
            body = json.loads(req.data.decode("utf-8"))
            is_json = isinstance(body.get("response_format"), dict)
            content = '{"summary": "ok"}' if is_json else "chunk notes"
            return _FakeHttpResponse(
                {
                    "model": body["model"],
                    "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 20,
                        "prompt_tokens_details": {"cached_tokens": 40},
                        "completion_tokens_details": {"reasoning_tokens": 10},
                    },
                }
            )

        out = io.StringIO()
        err = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_usage_api),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = llm.main(["ask", "-p", "ekstrak", "-f", str(sample), "--chunk-bytes", "2000", "--json", "--stats"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue()), {"summary": "ok"})
        # At least 2 map chunks + 1 reduce => prompt >= 300, cached >= 120.
        self.assertIn("[llm stats]", err.getvalue())
        self.assertIn("cached=", err.getvalue())

        spec = self.tmp / "override.jsonl"
        spec.write_text(
            json.dumps(
                {
                    "id": "m1",
                    "input": "hello",
                    "model": "ds",
                    "json_schema": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        out2 = io.StringIO()
        with (
            patch.dict(os.environ, self._base_env(), clear=False),
            patch("urllib.request.urlopen", side_effect=fake_usage_api),
            redirect_stdout(out2),
        ):
            rc2 = llm.main(["map", "--spec", str(spec), "-p", "ringkas"])
        self.assertEqual(rc2, 0)
        summary = json.loads(out2.getvalue())
        self.assertEqual(summary["results"][0]["model"], "deepseek-ai/deepseek-v4.1-flash-1017")
        self.assertEqual(summary["results"][0]["result"], {"summary": "ok"})
        self.assertEqual(summary["total_usage"]["cached_tokens"], 40)
        self.assertEqual(summary["total_usage"]["reasoning_tokens"], 10)


if __name__ == "__main__":
    unittest.main()
