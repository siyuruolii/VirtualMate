"""纯内存权限策略矩阵单测：覆盖元数据、6 能力域、intent 剥离、循环熔断、D11 底线与污点 URL 升级。"""

import unittest
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.agent import (
    Tool,
    ToolMetadata,
    local_time_tool,
    memory_tools,
    workspace_tools,
)
from virtualmate.agent.memory import (
    HistorySearchItem,
    MemorySaveResult,
    MemorySearchItem,
)
from virtualmate.agent.permission import (
    Allow,
    Deny,
    RequireApproval,
    RunPermissionPolicy,
    RunSecurityState,
    default_permission_policy,
    evaluate_decision,
    extract_user_urls,
    is_in_trusted_write_zone,
    normalize_url,
    resolve_fs_path,
)
from virtualmate.agent.permission.evaluator import (
    MAX_CONSECUTIVE_TOOL_FAILURES,
    SPAWN_EXPOSURE_DOMAINS,
    check_core_invariants,
    is_spawn_permitted,
    should_trip_consecutive_failures,
    spawn_grants_host_command,
)
from virtualmate.agent.tool import with_intent_schema
from virtualmate.agent.tools import (
    SPAWN_TOOL,
    SubagentOutcome,
    delete_file_tool,
    edit_file_tool,
    glob_tool,
    grep_tool,
    list_dir_tool,
    read_file_tool,
    spawn_tool,
    web_fetch_tool,
    web_search_tool,
    workspace_read_tools,
    workspace_write_tools,
    write_file_tool,
)
from virtualmate.messages import ToolResult


class _DummyMemoryStore:
    """仅用于装配记忆工具以校验元数据的最小桩对象。"""

    def save(self, **_kwargs: object) -> MemorySaveResult:
        raise NotImplementedError

    def archive(self, memory_id: str) -> str:
        raise NotImplementedError

    def search(self, *_args: object, **_kwargs: object) -> list[MemorySearchItem]:
        raise NotImplementedError


class _DummyHistoryReader:
    """仅用于装配历史检索工具以校验元数据的最小桩对象。"""

    def search_history(
        self, *_args: object, **_kwargs: object
    ) -> tuple[HistorySearchItem, ...]:
        raise NotImplementedError


async def _noop_exec(
    _args: dict[str, JsonValue], _report: object, _stop: object
) -> ToolResult:
    return ToolResult.from_text("ok")


def _stub_tool(
    name: str, metadata: ToolMetadata, workspace: Path | None = None
) -> Tool:
    return Tool(
        definition=ToolDefinition(
            name=name,
            description=f"stub {name}",
            parameters={"type": "object", "properties": {}},
        ),
        execute=_noop_exec,
        metadata=metadata,
        workspace=workspace,
    )


def _all_14_tool_registry(workspace: Path) -> dict[str, Tool]:
    builtin_9 = (
        local_time_tool(),
        *memory_tools(_DummyMemoryStore(), _DummyHistoryReader()),  # type: ignore[arg-type]
        *workspace_tools(workspace.parent.parent),
    )
    registry = {tool.definition.name: tool for tool in builtin_9}
    registry["list_dir"] = list_dir_tool(workspace)
    registry["glob"] = glob_tool(workspace)
    registry["grep"] = grep_tool(workspace)
    registry["delete_file"] = delete_file_tool(workspace)
    registry["web_search"] = web_search_tool()
    registry["web_fetch"] = web_fetch_tool()
    return registry


class PermissionPolicyMatrixTest(unittest.TestCase):
    """验证纯同步策略内核的所有 6 个能力域与 D11 不可绕过安全底线。"""

    def test_existing_nine_builtin_tools_have_accurate_metadata(self) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / ".virtualmate" / "workspace").mkdir(parents=True)
            tools = {
                tool.definition.name: tool
                for tool in (
                    local_time_tool(),
                    *memory_tools(_DummyMemoryStore(), _DummyHistoryReader()),  # type: ignore[arg-type]
                    *workspace_tools(project),
                )
            }
        self.assertEqual(
            set(tools),
            {
                "get_local_time",
                "save_memory",
                "archive_memory",
                "search_memories",
                "search_history",
                "read_file",
                "write_file",
                "edit_file",
                "bash",
            },
        )
        expected = {
            "get_local_time": ("core", "L0", False, "trusted", False),
            "search_memories": ("memory", "L0", False, "trusted", False),
            "search_history": ("memory", "L0", False, "trusted", False),
            "save_memory": ("memory", "L1", False, "trusted", False),
            "archive_memory": ("memory", "L1", False, "trusted", False),
            "read_file": ("workspace_read", "L0", False, "workspace", False),
            "write_file": ("workspace_write", "L2", False, "trusted", True),
            "edit_file": ("workspace_write", "L2", False, "trusted", True),
            "bash": ("host_command", "L3", True, "workspace", True),
        }
        for name, spec in expected.items():
            meta = tools[name].metadata
            self.assertEqual(
                (
                    meta.domain,
                    meta.risk_level,
                    meta.requires_approval_always,
                    meta.content_trust,
                    meta.mutates_workspace,
                ),
                spec,
                msg=name,
            )
            self.assertEqual(meta.source, "builtin")
            self.assertTrue(meta.always_on)
            self.assertEqual(meta.search_hint, ())

    def test_domain_external_unknown_and_workspace_gates(self) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            tools = _all_14_tool_registry(ws)
            tools["mcp_tool"] = _stub_tool(
                "mcp_tool",
                ToolMetadata(
                    domain="core",
                    risk_level="L2",
                    source="external",
                    requires_approval_always=True,
                    content_trust="external",
                ),
            )

            minimal_policy = RunPermissionPolicy(
                enabled_domains=frozenset({"core", "memory"}),
                workspace_root=None,
                allow_external_tools=False,
            )
            d_unknown, _ = evaluate_decision("missing", "c1", {}, tools, minimal_policy)
            self.assertIsInstance(d_unknown, Deny)
            assert isinstance(d_unknown, Deny)
            self.assertEqual(d_unknown.code, "unknown_tool")

            d_ext, _ = evaluate_decision("mcp_tool", "c2", {}, tools, minimal_policy)
            self.assertIsInstance(d_ext, Deny)
            assert isinstance(d_ext, Deny)
            self.assertEqual(d_ext.code, "external_disabled")

            cases: tuple[tuple[str, dict[str, JsonValue]], ...] = (
                ("read_file", {"path": "a.txt"}),
                ("write_file", {"path": "a.txt", "content": "hi"}),
                ("web_fetch", {"url": "https://example.com"}),
                ("bash", {"cwd": ".", "command": "echo hi", "timeout": 5}),
            )
            for name, args in cases:
                d_dom, _ = evaluate_decision(name, "c3", args, tools, minimal_policy)
                self.assertIsInstance(d_dom, Deny)
                assert isinstance(d_dom, Deny)
                self.assertEqual(d_dom.code, "domain_disabled")

            no_ws_policy = RunPermissionPolicy(
                enabled_domains=frozenset(
                    {"core", "workspace_read", "workspace_write", "host_command"}
                ),
                workspace_root=None,
            )
            ws_cases: tuple[tuple[str, dict[str, JsonValue]], ...] = (
                ("read_file", {"path": "a.txt"}),
                ("delete_file", {"path": "a.txt"}),
                ("bash", {"cwd": ".", "command": "echo hi", "timeout": 5}),
            )
            for name, args in ws_cases:
                d_ws, _ = evaluate_decision(name, "c4", args, tools, no_ws_policy)
                self.assertIsInstance(d_ws, Deny, msg=name)
                assert isinstance(d_ws, Deny)
                self.assertEqual(d_ws.code, "workspace_unconfigured")

            # Absolute paths still work without workspace_root (read_file allowed, write_file requires approval)
            abs_read, _ = evaluate_decision(
                "read_file",
                "c4-abs-r",
                {"path": str(ws / "a.txt")},
                tools,
                no_ws_policy,
            )
            self.assertIsInstance(abs_read, Allow)
            abs_write, _ = evaluate_decision(
                "write_file",
                "c4-abs-w",
                {"path": str(ws / "a.txt"), "content": "hi"},
                tools,
                no_ws_policy,
            )
            self.assertIsInstance(abs_write, RequireApproval)
            self.assertTrue(is_spawn_permitted(no_ws_policy))

            ext_policy = RunPermissionPolicy(
                enabled_domains=frozenset({"core"}),
                allow_external_tools=True,
            )
            d_ext_req, _ = evaluate_decision("mcp_tool", "c5", {}, tools, ext_policy)
            self.assertIsInstance(d_ext_req, RequireApproval)

    def test_six_domains_allow_and_intent_extraction_redaction_and_strict_schema(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            tools = _all_14_tool_registry(ws)
            policy = RunPermissionPolicy(
                enabled_domains=frozenset(
                    {
                        "core",
                        "memory",
                        "workspace_read",
                        "workspace_write",
                        "web",
                        "host_command",
                    }
                ),
                workspace_root=ws,
            )

            # intent is scrubbed, truncated to 60 chars, and stripped from normalized_args
            long_intent = "读取配置文件 sk-ant-secret1234567890 " + ("甲" * 60)
            d_read, _ = evaluate_decision(
                "read_file",
                "c1",
                {"path": "notes.txt", "intent": long_intent},
                tools,
                policy,
            )
            self.assertIsInstance(d_read, Allow)
            assert isinstance(d_read, Allow)
            self.assertEqual(d_read.normalized_args, {"path": "notes.txt"})
            assert d_read.intent is not None
            self.assertNotIn("secret1234567890", d_read.intent)
            self.assertLessEqual(len(d_read.intent), 60)

            # Non-string intent fails strict schema stage as invalid_args
            d_bad_intent, _ = evaluate_decision(
                "get_local_time", "c2", {"intent": 123}, tools, policy
            )
            self.assertIsInstance(d_bad_intent, Deny)
            assert isinstance(d_bad_intent, Deny)
            self.assertEqual(d_bad_intent.error_type, "invalid_args")

            # Strict schema rejects extra keys and non-strict types without advancing loop guard
            state = RunSecurityState()
            d_extra, state_after_bad = evaluate_decision(
                "read_file", "c3", {"path": "a.txt", "extra": 1}, tools, policy, state
            )
            self.assertIsInstance(d_extra, Deny)
            assert isinstance(d_extra, Deny)
            self.assertEqual(d_extra.error_type, "invalid_args")
            self.assertEqual(state_after_bad.consecutive_repeats, 0)

            d_bad_type, _ = evaluate_decision(
                "read_file", "c4", {"path": "a.txt", "offset": "1"}, tools, policy
            )
            self.assertIsInstance(d_bad_type, Deny)
            assert isinstance(d_bad_type, Deny)
            self.assertEqual(d_bad_type.error_type, "invalid_args")

            # All 6 domains covered: core, memory, workspace_read, workspace_write, web, host_command
            for name, args in (
                ("get_local_time", {}),
                ("save_memory", {"text": "偏好热茶", "category": "preference"}),
                ("list_dir", {"path": "."}),
                ("glob", {"path": "."}),
                ("grep", {"query": "TODO"}),
                ("write_file", {"path": "a.txt", "content": "hi"}),
                ("web_fetch", {"url": "https://example.com/page"}),
            ):
                dec, _ = evaluate_decision(name, f"ok-{name}", args, tools, policy)
                self.assertIsInstance(dec, Allow, msg=name)

            d_del, _ = evaluate_decision(
                "delete_file", "del-1", {"path": "old.txt"}, tools, policy
            )
            self.assertIsInstance(d_del, RequireApproval)

            d_bash, _ = evaluate_decision(
                "bash",
                "bash-1",
                {"cwd": ".", "command": "echo hi", "timeout": 5},
                tools,
                policy,
            )
            self.assertIsInstance(d_bash, RequireApproval)

    def test_tool_loop_guard_ignores_intent_and_escalates_on_third_and_fourth(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            tools = _all_14_tool_registry(ws)
            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"workspace_read"}),
                workspace_root=ws,
            )
            sec = RunSecurityState()
            for attempt in range(1, 5):
                dec, sec = evaluate_decision(
                    "read_file",
                    f"c-{attempt}",
                    {"path": "notes.txt", "intent": f"尝试第 {attempt} 次"},
                    tools,
                    policy,
                    sec,
                )
                if attempt <= 2:
                    self.assertIsInstance(dec, Allow)
                elif attempt == 3:
                    self.assertIsInstance(dec, Deny)
                    assert isinstance(dec, Deny)
                    self.assertEqual(dec.code, "loop_guard")
                    self.assertEqual(dec.error_type, "denied")
                    self.assertFalse(dec.finalize_turn)
                else:
                    self.assertIsInstance(dec, Deny)
                    assert isinstance(dec, Deny)
                    self.assertEqual(dec.code, "loop_guard")
                    self.assertTrue(dec.finalize_turn)

            # Different arguments reset repeat count
            dec_other, sec = evaluate_decision(
                "read_file", "c-5", {"path": "other.txt"}, tools, policy, sec
            )
            self.assertIsInstance(dec_other, Allow)
            self.assertEqual(sec.consecutive_repeats, 1)

    def test_d11_sensitive_paths_and_trash_dir_blocked_across_case_and_slashes(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            tools = _all_14_tool_registry(ws)
            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"workspace_read", "workspace_write"}),
                workspace_root=ws,
            )
            shared_blocked_paths = [
                ".env",
                ".ENV",
                ".env.local",
                ".envrc",
                r"config\.Env.Production",
                "certs/server.PEM",
                r"keys\private.KEY",
                "store.p12",
                "cert.PFX",
                "keystore.jks",
                "id_rsa",
                "id_ed25519_work",
                "id_ecdsa",
                ".ssh/config",
                r".SSH\id_rsa",
                ".aws/credentials",
                ".gnupg/secring.gpg",
                ".npmrc",
                ".pypirc",
                ".netrc",
                ".git/config",
                r"sub\.GIT\Config",
                "credentials.json",
                "service-account-prod.json",
                ".virtualmate_trash",
                ".virtualmate_trash/item.txt",
                r".VirtualMate_Trash\nested\a.txt",
                "notes.txt:stream",
                "CON",
                "trailing.",
                "trailing ",
            ]
            for tool_name, extra in (
                ("read_file", {}),
                ("write_file", {"content": "x"}),
                ("delete_file", {}),
                ("list_dir", {}),
                ("glob", {}),
                ("grep", {"query": "SECRET"}),
            ):
                for raw_path in shared_blocked_paths:
                    with self.subTest(tool=tool_name, path=raw_path):
                        dec, _ = evaluate_decision(
                            tool_name,
                            "c-sens",
                            {"path": raw_path, **extra},
                            tools,
                            policy,
                        )
                        self.assertIsInstance(dec, Deny)
                        assert isinstance(dec, Deny)
                        self.assertEqual(dec.code, "sensitive_path")
                        self.assertEqual(dec.error_type, "denied")

            # delete_file remains strictly workspace-only (rejects .. and absolute paths)
            for ws_only_bad in (
                "../outside.txt",
                str(project / "outside.txt"),
                "~/outside.txt",
            ):
                with self.subTest(ws_only_bad=ws_only_bad):
                    dec, _ = evaluate_decision(
                        "delete_file",
                        "c-del-out",
                        {"path": ws_only_bad},
                        tools,
                        policy,
                    )
                    self.assertIsInstance(dec, Deny)
                    assert isinstance(dec, Deny)
                    self.assertEqual(dec.code, "sensitive_path")

    def test_dual_zone_read_allowlist_outside_approval_and_symlink_dual_check(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            project = base / "proj"
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            allowed_dir = base / "trusted-notes"
            allowed_dir.mkdir()
            outside_dir = base / "outside"
            outside_dir.mkdir()
            outside_file = outside_dir / "ext.txt"
            outside_file.write_text("external", encoding="utf-8")

            tools = _all_14_tool_registry(ws)
            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"workspace_read", "workspace_write"}),
                workspace_root=ws,
                allowed_directories=(allowed_dir,),
            )

            # Read tools allowed beyond workspace & in ~
            for read_path in (str(outside_file), "../outside.txt", "~/notes.txt"):
                dec, _ = evaluate_decision(
                    "read_file", "r-out", {"path": read_path}, tools, policy
                )
                self.assertIsInstance(dec, Allow, msg=read_path)

            # Write/edit inside workspace or allowed_directories auto-allowed
            for trusted_target in (
                "local.txt",
                str(allowed_dir / "sub" / "doc.md"),
            ):
                dec_w, _ = evaluate_decision(
                    "write_file",
                    "w-ok",
                    {"path": trusted_target, "content": "ok"},
                    tools,
                    policy,
                )
                self.assertIsInstance(dec_w, Allow, msg=trusted_target)
                dec_e, _ = evaluate_decision(
                    "edit_file",
                    "e-ok",
                    {
                        "path": trusted_target,
                        "edits": [{"oldText": "a", "newText": "b"}],
                    },
                    tools,
                    policy,
                )
                self.assertIsInstance(dec_e, Allow, msg=trusted_target)

            # Write/edit outside trusted write zone requires approval with target path + taint warning
            tainted = RunSecurityState(tainted=True, taint_sources=("read_file",))
            dec_ext_w, _ = evaluate_decision(
                "write_file",
                "w-ext",
                {"path": str(outside_file), "content": "patch"},
                tools,
                policy,
                tainted,
            )
            self.assertIsInstance(dec_ext_w, RequireApproval)
            assert isinstance(dec_ext_w, RequireApproval)
            self.assertEqual(dec_ext_w.details.display, {"path": str(outside_file)})
            self.assertIn("写入工作区外文件", dec_ext_w.details.summary)
            self.assertTrue(dec_ext_w.details.tainted)
            self.assertIsNotNone(dec_ext_w.details.taint_warning)

            dec_ext_e, _ = evaluate_decision(
                "edit_file",
                "e-ext",
                {
                    "path": "~/outside.txt",
                    "edits": [{"oldText": "a", "newText": "b"}],
                },
                tools,
                policy,
            )
            self.assertIsInstance(dec_ext_e, RequireApproval)
            assert isinstance(dec_ext_e, RequireApproval)
            expected_home = str(
                (Path("~").expanduser() / "outside.txt").resolve(strict=False)
            )
            self.assertEqual(dec_ext_e.details.display, {"path": expected_home})
            self.assertIn("编辑工作区外文件", dec_ext_e.details.summary)

            # Direct helper check for is_in_trusted_write_zone
            self.assertTrue(
                is_in_trusted_write_zone(allowed_dir / "new.txt", ws, (allowed_dir,))
            )
            self.assertFalse(is_in_trusted_write_zone(outside_file, ws, (allowed_dir,)))

            # Symlink dual-check: symlink to .env or symlinked .ssh ancestor (for non-existent target) blocked
            real_env = outside_dir / ".env"
            real_env.write_text("SECRET=1", encoding="utf-8")
            real_ssh = outside_dir / ".ssh"
            real_ssh.mkdir()
            sym_env = ws / "harmless.txt"
            sym_ssh_dir = ws / "public_dir"
            sym_outside_dir = ws / "escape_dir"
            try:
                sym_env.symlink_to(real_env)
                sym_ssh_dir.symlink_to(real_ssh, target_is_directory=True)
                sym_outside_dir.symlink_to(outside_dir, target_is_directory=True)
            except OSError:
                pass
            else:
                resolved_env, env_err = resolve_fs_path("harmless.txt", ws)
                self.assertIsNone(resolved_env)
                self.assertIsNotNone(env_err)

                dec_sym_new, _ = evaluate_decision(
                    "write_file",
                    "w-sym-ssh",
                    {"path": "public_dir/new_key", "content": "x"},
                    tools,
                    policy,
                )
                self.assertIsInstance(dec_sym_new, Deny)
                assert isinstance(dec_sym_new, Deny)
                self.assertEqual(dec_sym_new.code, "sensitive_path")

                # Symlink inside workspace pointing outside must NOT bypass trusted write zone approval
                dec_sym_escape, _ = evaluate_decision(
                    "write_file",
                    "w-sym-esc",
                    {"path": "escape_dir/ext.txt", "content": "overwrite"},
                    tools,
                    policy,
                )
                self.assertIsInstance(dec_sym_escape, RequireApproval)
                assert isinstance(dec_sym_escape, RequireApproval)
                self.assertEqual(
                    dec_sym_escape.details.display, {"path": str(outside_file)}
                )

    def test_d11_cwd_and_shell_guard_catastrophic_and_interactive_commands(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            ws = project / ".virtualmate" / "workspace"
            sub = ws / "sub"
            sub.mkdir(parents=True)
            sample_file = ws / "file.txt"
            sample_file.write_text("hi", encoding="utf-8")
            tools = _all_14_tool_registry(ws)
            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"host_command"}),
                workspace_root=ws,
            )

            # Valid cwd normalized into normalized_args and display
            dec_ok, _ = evaluate_decision(
                "bash",
                "b-ok",
                {"cwd": "sub", "command": "echo hello", "timeout": 5},
                tools,
                policy,
            )
            self.assertIsInstance(dec_ok, RequireApproval)
            assert isinstance(dec_ok, RequireApproval)
            self.assertEqual(dec_ok.normalized_args["cwd"], str(sub.resolve()))
            self.assertEqual(dec_ok.details.display["cwd"], str(sub.resolve()))
            self.assertEqual(dec_ok.details.display["command"], "echo hello")

            # Invalid cwd rejected with invalid_cwd before approval
            for bad_cwd in ("../", "missing_dir", "file.txt", str(project), "a\0b"):
                dec_cwd, _ = evaluate_decision(
                    "bash",
                    "b-cwd",
                    {"cwd": bad_cwd, "command": "echo hi", "timeout": 5},
                    tools,
                    policy,
                )
                self.assertIsInstance(dec_cwd, Deny, msg=bad_cwd)
                assert isinstance(dec_cwd, Deny)
                self.assertEqual(dec_cwd.code, "invalid_cwd")

            # Catastrophic commands including multi-segment & recursive subshell unpacking
            ps_encoded = b64encode(
                "Remove-Item -Recurse -Force C:\\".encode("utf-16-le")
            ).decode("ascii")
            catastrophic_cmds = [
                "rm -rf /",
                "rm -rf /*",
                "rm -rf ~",
                "rm -rf $HOME",
                "rm -rf .",
                "rm -rf ./",
                f"rm -rf {ws}",
                f"rm -rf {str(ws).replace(chr(92), '/')}",
                "rm -rf C:\\",
                "mkfs.ext4 /dev/sda1",
                "dd if=/dev/zero of=/dev/sda",
                "echo boom > /dev/nvme0n1",
                r"echo boom > \\.\PhysicalDrive0",
                "format C:",
                "echo ok && rm -rf /",
                'sh -c "rm -rf /"',
                'bash -lc "rm -rf ~"',
                'zsh -c "dd if=/dev/zero of=/dev/sda"',
                r'cmd /c "rmdir /s /q C:\"',
                'powershell -Command "Remove-Item -Recurse -Force C:\\"',
                f"powershell -EncodedCommand {ps_encoded}",
                "echo $(rm -rf /)",
                'echo "don\'t $(rm -rf /)"',
                "FOO=1 rm -rf /",
                "(rm -rf /)",
                "{ rm -rf / ; }",
                "env -u PATH rm -rf /",
                "nice -n 10 rm -rf /",
                "rm -rf /etc/",
                "rm -rf //",
                "rm -rf $HOME/*",
                "Remove-Item / -Recurse",
                "echo x 2>/dev/sda",
                ":(){ :|:& };:",
            ]
            for cmd in catastrophic_cmds:
                with self.subTest(cmd=cmd):
                    dec_cat, _ = evaluate_decision(
                        "bash",
                        "b-cat",
                        {"cwd": ".", "command": cmd, "timeout": 5},
                        tools,
                        policy,
                    )
                    self.assertIsInstance(dec_cat, Deny)
                    assert isinstance(dec_cat, Deny)
                    self.assertEqual(dec_cat.code, "catastrophic_command")

            # Interactive hanging commands rejected with self-healing hints
            interactive_cmds = [
                "vim notes.txt",
                "nano notes.txt",
                "less README.md",
                "top",
                "htop",
                "crontab -e",
                "sudo apt-get update",
                "apt install -q curl",
                "pacman -S git",
                "pip uninstall requests",
                "npm init",
                "python",
                "python3 -i",
                "node",
                "sqlite3 data.db",
                "git rebase -i HEAD~2",
                'sh -c "vim foo.txt"',
                "LANG=C sudo vim a.txt",
            ]
            for cmd in interactive_cmds:
                with self.subTest(cmd=cmd):
                    dec_int, _ = evaluate_decision(
                        "bash",
                        "b-int",
                        {"cwd": ".", "command": cmd, "timeout": 5},
                        tools,
                        policy,
                    )
                    self.assertIsInstance(dec_int, Deny)
                    assert isinstance(dec_int, Deny)
                    self.assertEqual(dec_int.code, "interactive_command")
                    self.assertTrue(len(dec_int.reason) > 10)

            # Non-interactive counterparts pass shell_guard into Stage 1C RequireApproval
            for safe_cmd in (
                "sudo -n ls",
                "apt-get install -y curl",
                "pacman -S --noconfirm git",
                'python -c "print(1)"',
                "node -e 'console.log(1)'",
                'sqlite3 data.db "SELECT 1;"',
                "rm -rf ./build",
            ):
                with self.subTest(safe_cmd=safe_cmd):
                    dec_safe, _ = evaluate_decision(
                        "bash",
                        "b-safe",
                        {"cwd": ".", "command": safe_cmd, "timeout": 5},
                        tools,
                        policy,
                    )
                    self.assertIsInstance(dec_safe, RequireApproval)

    def test_web_fetch_ssrf_precheck_and_taint_exact_url_matching(self) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            tools = _all_14_tool_registry(ws)

            user_urls = extract_user_urls(
                "请帮我总结 https://Example.COM:443/docs?page=2#intro 和 http://example.org:80/a，谢谢！"
            )
            self.assertEqual(
                user_urls,
                frozenset(
                    {
                        "https://example.com/docs?page=2",
                        "http://example.org/a",
                    }
                ),
            )
            self.assertEqual(
                normalize_url("HTTPS://EXAMPLE.COM:443/docs?page=2#frag"),
                "https://example.com/docs?page=2",
            )

            policy = RunPermissionPolicy(
                enabled_domains=frozenset({"web", "host_command"}),
                workspace_root=ws,
                user_provided_urls=user_urls,
            )

            # SSRF blocked at 1B regardless of clean/tainted state
            for bad_url in (
                "file:///etc/passwd",
                "ftp://example.com/a",
                "https://user:pass@example.com/a",
                "http://127.0.0.1/admin",
                "http://localhost:8080/api",
                "http://169.254.169.254/latest/meta-data/",
                "http://10.0.0.1/",
                "http://172.16.0.5/",
                "http://192.168.1.1/",
                "http://100.64.0.1/",
                "http://[::1]/",
                "http://[::ffff:127.0.0.1]/",
                "http://metadata.google.internal/computeMetadata/v1/",
                "http://nas.local/",
            ):
                with self.subTest(url=bad_url):
                    dec, _ = evaluate_decision(
                        "web_fetch",
                        "w-ssrf",
                        {"url": bad_url},
                        tools,
                        policy,
                        RunSecurityState(tainted=True, taint_sources=("read_file",)),
                    )
                    self.assertIsInstance(dec, Deny)
                    assert isinstance(dec, Deny)
                    self.assertEqual(dec.code, "ssrf_blocked")

            # Clean turn: any public URL auto-allowed
            dec_clean, _ = evaluate_decision(
                "web_fetch",
                "w-clean",
                {"url": "https://other-public.example/guide"},
                tools,
                policy,
                RunSecurityState(tainted=False),
            )
            self.assertIsInstance(dec_clean, Allow)

            # Tainted turn: exact normalized match (ignoring #fragment) allowed without approval
            tainted = RunSecurityState(tainted=True, taint_sources=("read_file",))
            dec_match, _ = evaluate_decision(
                "web_fetch",
                "w-match",
                {"url": "https://example.com/docs?page=2#other-section"},
                tools,
                policy,
                tainted,
            )
            self.assertIsInstance(dec_match, Allow)

            # Tainted turn: same domain with extra query param (exfiltration) requires approval + taint_warning
            for exfil_url in (
                "https://example.com/docs?page=2&leak=secret",
                "https://example.com/docs",
                "https://attacker.example/collect",
            ):
                with self.subTest(url=exfil_url):
                    dec_esc, _ = evaluate_decision(
                        "web_fetch",
                        "w-esc",
                        {"url": exfil_url},
                        tools,
                        policy,
                        tainted,
                    )
                    self.assertIsInstance(dec_esc, RequireApproval)
                    assert isinstance(dec_esc, RequireApproval)
                    self.assertTrue(dec_esc.details.tainted)
                    assert dec_esc.details.taint_warning is not None
                    self.assertIn("read_file", dec_esc.details.taint_warning)
                    self.assertEqual(
                        dec_esc.details.display,
                        {"url": normalize_url(exfil_url)},
                    )

            # Tainted bash approval includes taint_warning and raw command display + claimed_intent
            dec_bash, _ = evaluate_decision(
                "bash",
                "b-taint",
                {"cwd": ".", "command": "echo hi", "timeout": 5, "intent": "打印问候"},
                tools,
                policy,
                tainted,
            )
            self.assertIsInstance(dec_bash, RequireApproval)
            assert isinstance(dec_bash, RequireApproval)
            self.assertTrue(dec_bash.details.tainted)
            assert dec_bash.details.taint_warning is not None
            self.assertIn("read_file", dec_bash.details.taint_warning)
            self.assertEqual(dec_bash.details.claimed_intent, "打印问候")
            self.assertEqual(dec_bash.details.display["command"], "echo hi")

    def test_with_intent_schema_projects_optional_intent_without_mutating_source(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            bash = next(
                tool for tool in workspace_tools(ws) if tool.definition.name == "bash"
            )
            raw_props = bash.definition.parameters["properties"]
            raw_required = bash.definition.parameters["required"]
            assert isinstance(raw_props, dict)
            assert isinstance(raw_required, list)
            original_props = dict(raw_props)
            original_required = list(raw_required)
            projected = with_intent_schema(bash.definition)

            self.assertNotIn("intent", original_props)
            current_props = bash.definition.parameters["properties"]
            assert isinstance(current_props, dict)
            self.assertEqual(list(current_props), list(original_props))
            self.assertEqual(projected.parameters["required"], original_required)
            projected_props = projected.parameters["properties"]
            assert isinstance(projected_props, dict)
            self.assertIn("intent", projected_props)

    def test_loop_guard_canonicalizes_defaults_paths_and_urls(self) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            ws = project / ".virtualmate" / "workspace"
            (ws / "dir").mkdir(parents=True)
            tools = _all_14_tool_registry(ws)
            policy = RunPermissionPolicy(
                enabled_domains=frozenset(
                    {"workspace_read", "workspace_write", "web", "host_command"}
                ),
                workspace_root=ws,
                user_provided_urls=frozenset({"https://example.com/docs"}),
            )

            # Equivalent paths with different slashes still trigger loop_guard
            sec = RunSecurityState()
            for idx, path_arg in enumerate(
                ("dir/a.txt", r"dir\a.txt", "dir/a.txt"), start=1
            ):
                dec, sec = evaluate_decision(
                    "read_file", f"r-{idx}", {"path": path_arg}, tools, policy, sec
                )
                self.assertEqual(sec.consecutive_repeats, idx)
                if idx == 3:
                    self.assertIsInstance(dec, Deny)
                    assert isinstance(dec, Deny)
                    self.assertEqual(dec.code, "loop_guard")

            # Omitted defaults vs explicit defaults on glob still trigger loop_guard
            sec_glob = RunSecurityState()
            glob_variants: tuple[dict[str, JsonValue], ...] = (
                {},
                {"path": "./"},
                {
                    "path": ".",
                    "pattern": "*",
                    "include_ignored": False,
                    "max_results": 200,
                },
            )
            for idx, args in enumerate(glob_variants, start=1):
                dec, sec_glob = evaluate_decision(
                    "glob", f"f-{idx}", args, tools, policy, sec_glob
                )
                self.assertEqual(sec_glob.consecutive_repeats, idx)
                if idx == 3:
                    self.assertIsInstance(dec, Deny)
                    assert isinstance(dec, Deny)
                    self.assertEqual(dec.code, "loop_guard")

            # Equivalent URLs on web_fetch still trigger loop_guard
            sec_web = RunSecurityState()
            web_variants: tuple[dict[str, JsonValue], ...] = (
                {"url": "https://Example.COM:443/docs#part1"},
                {"url": "https://example.com/docs", "max_chars": 20000},
                {"url": "https://example.com/docs#part2"},
            )
            for idx, args in enumerate(web_variants, start=1):
                dec, sec_web = evaluate_decision(
                    "web_fetch", f"w-{idx}", args, tools, policy, sec_web
                )
                self.assertEqual(sec_web.consecutive_repeats, idx)
                if idx == 3:
                    self.assertIsInstance(dec, Deny)
                    assert isinstance(dec, Deny)
                    self.assertEqual(dec.code, "loop_guard")

    def test_workspace_file_tool_factories_bind_workspace_root_for_default_policy(
        self,
    ) -> None:
        with TemporaryDirectory() as tmp:
            ws = Path(tmp)
            file_tools = (
                read_file_tool(ws),
                write_file_tool(ws),
                edit_file_tool(ws),
                list_dir_tool(ws),
                glob_tool(ws),
                grep_tool(ws),
                delete_file_tool(ws),
            )
            for tool in file_tools:
                self.assertEqual(tool.workspace, ws, msg=tool.definition.name)
            policy = default_permission_policy(file_tools)
            self.assertEqual(policy.workspace_root, ws)
            self.assertIn("workspace_read", policy.enabled_domains)
            self.assertIn("workspace_write", policy.enabled_domains)

            no_ws_read = workspace_read_tools(None)
            no_ws_write = workspace_write_tools(None)
            self.assertEqual(
                [t.definition.name for t in no_ws_read],
                ["list_dir", "glob", "read_file", "grep"],
            )
            self.assertEqual(
                [t.definition.name for t in no_ws_write],
                ["write_file", "edit_file"],
            )
            no_ws_policy = default_permission_policy((*no_ws_read, *no_ws_write))
            self.assertIsNone(no_ws_policy.workspace_root)
            self.assertIn("workspace_read", no_ws_policy.enabled_domains)
            self.assertIn("workspace_write", no_ws_policy.enabled_domains)

    def test_record_tool_outcome_tracks_consecutive_failures_and_ignores_interrupted(
        self,
    ) -> None:
        self.assertEqual(MAX_CONSECUTIVE_TOOL_FAILURES, 4)
        state = RunSecurityState()
        self.assertEqual(state.consecutive_failures, 0)
        # Success when already 0 returns self unchanged
        self.assertIs(state.record_tool_outcome(is_error=False, error_type=None), state)

        # Increment across error types, ignoring interrupted
        s1 = state.record_tool_outcome(is_error=True, error_type="invalid_args")
        self.assertEqual(s1.consecutive_failures, 1)
        s_int = s1.record_tool_outcome(is_error=True, error_type="interrupted")
        self.assertIs(s_int, s1)
        self.assertEqual(s_int.consecutive_failures, 1)
        s2 = s_int.record_tool_outcome(is_error=True, error_type="tool_error")
        s3 = s2.record_tool_outcome(is_error=True, error_type=None)
        self.assertEqual(s3.consecutive_failures, 3)
        self.assertFalse(should_trip_consecutive_failures(s3))

        # Success resets counter to 0
        s_reset = s3.record_tool_outcome(is_error=False, error_type=None)
        self.assertEqual(s_reset.consecutive_failures, 0)

        # Reaching threshold trips helper
        s4 = s3.record_tool_outcome(is_error=True, error_type="denied")
        self.assertEqual(s4.consecutive_failures, 4)
        self.assertTrue(should_trip_consecutive_failures(s4))

    def test_web_search_and_pure_web_research_taint_split(self) -> None:
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            tools = _all_14_tool_registry(ws)
            user_urls = extract_user_urls("请核对 https://user-direct.example/page")
            policy = RunPermissionPolicy(
                enabled_domains=frozenset(
                    {"workspace_read", "workspace_write", "web", "host_command"}
                ),
                workspace_root=ws,
                user_provided_urls=user_urls,
            )

            # 1) Clean state: web_search allowed
            clean = RunSecurityState()
            dec_ws_clean, sec1 = evaluate_decision(
                "web_search", "ws-1", {"query": "python 3.13"}, tools, policy, clean
            )
            self.assertIsInstance(dec_ws_clean, Allow)

            # 2) Web taint (tainted=True, local_tainted=False) + search_result_urls:
            #    - web_search remains Allow
            #    - web_fetch(result_url) is Allow without approval
            #    - web_fetch(stranger_url) requires approval
            #    - bash still receives taint_warning
            web_only_state = sec1.mark_tainted(
                "web_search", local=False
            ).add_search_result_urls(["https://docs.python.org/3.13/"])
            self.assertTrue(web_only_state.tainted)
            self.assertFalse(web_only_state.local_tainted)

            dec_ws_after_web, _ = evaluate_decision(
                "web_search",
                "ws-2",
                {"query": "python 3.13 release notes"},
                tools,
                policy,
                web_only_state,
            )
            self.assertIsInstance(dec_ws_after_web, Allow)

            dec_fetch_result, _ = evaluate_decision(
                "web_fetch",
                "wf-result",
                {"url": "HTTPS://DOCS.PYTHON.ORG:443/3.13/#whatsnew"},
                tools,
                policy,
                web_only_state,
            )
            self.assertIsInstance(dec_fetch_result, Allow)

            dec_fetch_stranger, _ = evaluate_decision(
                "web_fetch",
                "wf-stranger",
                {"url": "https://stranger.example/unknown"},
                tools,
                policy,
                web_only_state,
            )
            self.assertIsInstance(dec_fetch_stranger, RequireApproval)
            assert isinstance(dec_fetch_stranger, RequireApproval)
            self.assertTrue(dec_fetch_stranger.details.tainted)
            self.assertIsNotNone(dec_fetch_stranger.details.taint_warning)

            dec_bash_web, _ = evaluate_decision(
                "bash",
                "b-web",
                {"cwd": ".", "command": "echo hi", "timeout": 5},
                tools,
                policy,
                web_only_state,
            )
            self.assertIsInstance(dec_bash_web, RequireApproval)
            assert isinstance(dec_bash_web, RequireApproval)
            self.assertTrue(dec_bash_web.details.tainted)
            assert dec_bash_web.details.taint_warning is not None
            self.assertIn("web_search", dec_bash_web.details.taint_warning)

            # 3) Local taint (local_tainted=True):
            #    - web_search escalates to RequireApproval with query highlighted
            #    - web_fetch(search_result_url) escalates to RequireApproval
            #    - web_fetch(user_provided_url) still Allow
            local_state = web_only_state.mark_tainted("read_file", local=True)
            self.assertTrue(local_state.tainted)
            self.assertTrue(local_state.local_tainted)

            dec_ws_local, _ = evaluate_decision(
                "web_search",
                "ws-local",
                {"query": "secret leak query"},
                tools,
                policy,
                local_state,
            )
            self.assertIsInstance(dec_ws_local, RequireApproval)
            assert isinstance(dec_ws_local, RequireApproval)
            self.assertEqual(
                dec_ws_local.details.display, {"query": "secret leak query"}
            )
            self.assertIn("联网搜索：secret leak query", dec_ws_local.details.summary)
            self.assertTrue(dec_ws_local.details.tainted)
            assert dec_ws_local.details.taint_warning is not None
            self.assertIn("read_file", dec_ws_local.details.taint_warning)

            dec_fetch_res_local, _ = evaluate_decision(
                "web_fetch",
                "wf-res-local",
                {"url": "https://docs.python.org/3.13/"},
                tools,
                policy,
                local_state,
            )
            self.assertIsInstance(dec_fetch_res_local, RequireApproval)
            assert isinstance(dec_fetch_res_local, RequireApproval)
            assert dec_fetch_res_local.details.taint_warning is not None
            self.assertIn("read_file", dec_fetch_res_local.details.taint_warning)

            dec_fetch_user_local, _ = evaluate_decision(
                "web_fetch",
                "wf-user-local",
                {"url": "https://user-direct.example/page"},
                tools,
                policy,
                local_state,
            )
            self.assertIsInstance(dec_fetch_user_local, Allow)

            # Direct construction with local_tainted=True implies tainted=True
            direct_local = RunSecurityState(local_tainted=True)
            self.assertTrue(direct_local.tainted)

    def test_spawn_exposure_preapproval_and_host_command_preapproved_kernel(
        self,
    ) -> None:
        async def _dummy_runner(**_kwargs: object) -> SubagentOutcome:
            return SubagentOutcome(
                text="ok", is_error=False, effective_content_trust="trusted"
            )

        with TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            ws = project / ".virtualmate" / "workspace"
            ws.mkdir(parents=True)
            tools = _all_14_tool_registry(ws)
            tools[SPAWN_TOOL] = spawn_tool(_dummy_runner)
            tools["ext_mcp"] = _stub_tool(
                "ext_mcp",
                ToolMetadata(
                    domain="core",
                    risk_level="L2",
                    source="external",
                    requires_approval_always=True,
                ),
            )

            self.assertEqual(
                SPAWN_EXPOSURE_DOMAINS,
                frozenset({"workspace_read", "workspace_write", "web", "host_command"}),
            )
            chat_only = RunPermissionPolicy(
                enabled_domains=frozenset({"core", "memory"}),
                workspace_root=None,
            )
            self.assertFalse(chat_only.host_command_preapproved)
            self.assertFalse(is_spawn_permitted(chat_only))
            for domain in SPAWN_EXPOSURE_DOMAINS:
                self.assertTrue(
                    is_spawn_permitted(
                        RunPermissionPolicy(
                            enabled_domains=frozenset({"core", domain}),
                            workspace_root=ws,
                        )
                    )
                )
            self.assertFalse(
                is_spawn_permitted(
                    RunPermissionPolicy(
                        enabled_domains=frozenset({"core", "memory", "host_command"}),
                        workspace_root=None,
                    )
                )
            )

            full_policy = RunPermissionPolicy(
                enabled_domains=frozenset(
                    {
                        "core",
                        "memory",
                        "workspace_read",
                        "workspace_write",
                        "web",
                        "host_command",
                    }
                ),
                workspace_root=ws,
            )
            no_ws_policy = RunPermissionPolicy(
                enabled_domains=full_policy.enabled_domains,
                workspace_root=None,
            )
            no_cmd_policy = RunPermissionPolicy(
                enabled_domains=frozenset(
                    {"core", "memory", "workspace_read", "workspace_write", "web"}
                ),
                workspace_root=ws,
            )
            self.assertFalse(spawn_grants_host_command("research", full_policy))
            self.assertTrue(spawn_grants_host_command("scripting", full_policy))
            self.assertTrue(spawn_grants_host_command("general", full_policy))
            self.assertFalse(spawn_grants_host_command("scripting", no_ws_policy))
            self.assertFalse(spawn_grants_host_command("general", no_ws_policy))
            self.assertFalse(spawn_grants_host_command("scripting", no_cmd_policy))
            self.assertFalse(spawn_grants_host_command("general", no_cmd_policy))

            # research & no-command scripting are auto-allowed
            dec_research, _ = evaluate_decision(
                SPAWN_TOOL, "sp-res", {"task": "盘点代码"}, tools, full_policy
            )
            self.assertIsInstance(dec_research, Allow)

            dec_script_nocmd, _ = evaluate_decision(
                SPAWN_TOOL,
                "sp-scr-nc",
                {"task": "批量整理文档", "profile": "scripting"},
                tools,
                no_cmd_policy,
            )
            self.assertIsInstance(dec_script_nocmd, Allow)

            # scripting with host_command triggers L3 host_command startup approval with rich display
            dec_script, _ = evaluate_decision(
                SPAWN_TOOL,
                "sp-scr",
                {
                    "task": "运行单测并修复格式",
                    "profile": "scripting",
                    "intent": "委派脚本子代理",
                },
                tools,
                full_policy,
            )
            self.assertIsInstance(dec_script, RequireApproval)
            assert isinstance(dec_script, RequireApproval)
            self.assertEqual(dec_script.details.domain, "host_command")
            self.assertEqual(dec_script.details.risk_level, "L3")
            self.assertEqual(dec_script.details.claimed_intent, "委派脚本子代理")
            self.assertFalse(dec_script.details.tainted)
            self.assertIsNone(dec_script.details.taint_warning)
            self.assertEqual(dec_script.details.display["profile"], "scripting")
            self.assertEqual(dec_script.details.display["mode"], "同步执行")
            self.assertEqual(dec_script.details.display["task"], "运行单测并修复格式")
            self.assertEqual(dec_script.details.display["workspace"], str(ws))
            self.assertIsNone(dec_script.details.display["timeout"])
            caps_script = dec_script.details.display["capabilities"]
            assert isinstance(caps_script, list)
            self.assertTrue(any("bash" in str(item) for item in caps_script))
            self.assertFalse(any("web_search" in str(item) for item in caps_script))

            # general combining command + web carries prominent taint_warning even on clean turn
            dec_general, _ = evaluate_decision(
                SPAWN_TOOL,
                "sp-gen",
                {
                    "task": "调研官方文档并运行本地脚本验证",
                    "profile": "general",
                    "timeout": 120.0,
                },
                tools,
                full_policy,
            )
            self.assertIsInstance(dec_general, RequireApproval)
            assert isinstance(dec_general, RequireApproval)
            self.assertEqual(dec_general.details.domain, "host_command")
            self.assertEqual(dec_general.details.risk_level, "L3")
            self.assertFalse(dec_general.details.tainted)
            assert dec_general.details.taint_warning is not None
            self.assertIn("general", dec_general.details.taint_warning)
            self.assertIn("bash", dec_general.details.taint_warning)
            self.assertIn("web", dec_general.details.taint_warning)
            self.assertEqual(dec_general.details.display["profile"], "general")
            self.assertEqual(dec_general.details.display["timeout"], 120.0)
            caps_general = dec_general.details.display["capabilities"]
            assert isinstance(caps_general, list)
            self.assertTrue(any("web_search" in str(item) for item in caps_general))

            # general on tainted turn preserves both combo warning and prior taint sources
            tainted_state = RunSecurityState(
                tainted=True, local_tainted=True, taint_sources=("read_file",)
            )
            dec_general_tainted, _ = evaluate_decision(
                SPAWN_TOOL,
                "sp-gen-t",
                {"task": "继续验证", "profile": "general"},
                tools,
                full_policy,
                tainted_state,
            )
            self.assertIsInstance(dec_general_tainted, RequireApproval)
            assert isinstance(dec_general_tainted, RequireApproval)
            self.assertTrue(dec_general_tainted.details.tainted)
            assert dec_general_tainted.details.taint_warning is not None
            self.assertIn("general", dec_general_tainted.details.taint_warning)
            self.assertIn("read_file", dec_general_tainted.details.taint_warning)

            # Preapproved child policy skips bash's requires_approval_always while preserving D11 & background ban
            preapproved_policy = RunPermissionPolicy(
                enabled_domains=full_policy.enabled_domains,
                workspace_root=ws,
                allow_external_tools=True,
                host_command_preapproved=True,
            )
            dec_bash_ok, _ = evaluate_decision(
                "bash",
                "b-pre-ok",
                {"cwd": ".", "command": "echo hello", "timeout": 10},
                tools,
                preapproved_policy,
            )
            self.assertIsInstance(dec_bash_ok, Allow)

            dec_bash_bg, _ = evaluate_decision(
                "bash",
                "b-pre-bg",
                {"cwd": ".", "command": "echo hello", "background": True},
                tools,
                preapproved_policy,
            )
            self.assertIsInstance(dec_bash_bg, Deny)
            assert isinstance(dec_bash_bg, Deny)
            self.assertEqual(dec_bash_bg.code, "invalid_args")

            _, inv_deny = check_core_invariants(
                "bash",
                {"cwd": ".", "command": "echo hi", "background": True},
                ws,
                host_command_preapproved=True,
            )
            self.assertIsNotNone(inv_deny)
            assert inv_deny is not None
            self.assertEqual(inv_deny.code, "invalid_args")

            d11_cases: tuple[tuple[dict[str, JsonValue], str], ...] = (
                ({"cwd": "..", "command": "echo hi", "timeout": 5}, "invalid_cwd"),
                (
                    {"cwd": ".", "command": "rm -rf /", "timeout": 5},
                    "catastrophic_command",
                ),
                (
                    {"cwd": ".", "command": "vim a.txt", "timeout": 5},
                    "interactive_command",
                ),
            )
            for bad_args, expected_code in d11_cases:
                dec_d11, _ = evaluate_decision(
                    "bash", "b-d11", bad_args, tools, preapproved_policy
                )
                self.assertIsInstance(dec_d11, Deny)
                assert isinstance(dec_d11, Deny)
                self.assertEqual(dec_d11.code, expected_code)

            # Non-bash requires_approval_always / external tools still require approval
            dec_del, _ = evaluate_decision(
                "delete_file", "del-pre", {"path": "a.txt"}, tools, preapproved_policy
            )
            self.assertIsInstance(dec_del, RequireApproval)
            dec_ext, _ = evaluate_decision(
                "ext_mcp", "ext-pre", {}, tools, preapproved_policy
            )
            self.assertIsInstance(dec_ext, RequireApproval)
