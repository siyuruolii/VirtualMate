import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from virtualmate.application import RoleMemoryLifecycle
from virtualmate.conversations import Conversations
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from virtualmate.role_memory import (
    ConsolidationArchiveOp,
    ConsolidationMergeOp,
    ConsolidationPlan,
    RoleMemories,
    RoleMemory,
    is_near_duplicate,
    resolve_note_expires_at,
    validate_consolidation_plan,
)
from virtualmate.roles import Roles
from virtualmate.storage import build_fts_query, connect, tokenize_for_fts


class _FakeRunGuard:
    """用于测试 RoleMemoryLifecycle 运行锁与清理隔离的轻量守卫替身。"""

    def __init__(self) -> None:
        self.active_roles: set[str] = set()

    def has_active_run(self, role_id: str) -> bool:
        return role_id in self.active_roles

    def clear_role_state(self, role_id: str) -> None:
        self.active_roles.discard(role_id)


class FtsTokenizationAndSearchTest(unittest.TestCase):
    def test_cjk_1_2_n_char_english_mixed_and_malicious_symbols(self) -> None:
        self.assertEqual(
            tokenize_for_fts("我喜欢无糖Python3咖啡 喝 饮品"),
            "我 喜 欢 无 糖 Python3 咖 啡 喝 饮 品",
        )
        self.assertEqual(
            build_fts_query('  *** "" () :- ', mode="search"), (None, None)
        )
        self.assertEqual(build_fts_query("的了呢吗", mode="recall"), (None, None))

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "fts.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            memories = RoleMemories(conn)
            role = roles.create("小岚", "温和")

            cat_mem = memories.add(role.id, "家里养了一只橘猫", category="profile")
            coffee_mem = memories.add(
                role.id,
                "每天早上喝无糖冰美式咖啡",
                category="preference",
                keywords=("喝", "饮品", "提神"),
            )
            api_mem = memories.add(
                role.id,
                "正在用 FastAPI 和 Python3 重构后端接口",
                category="project",
                keywords=("开发", "后端"),
            )
            decoy_mem = memories.add(
                role.id,
                "周末偶尔去咖喱店和绯闻无关",
                category="note",
            )

            # 1-char CJK
            self.assertEqual(
                [m.id for m in memories.search_for_role(role.id, "猫")],
                [cat_mem.id],
            )
            # 2-char CJK exact phrase (must not cross-match decoy)
            self.assertEqual(
                [m.id for m in memories.search_for_role(role.id, "咖啡")],
                [coffee_mem.id],
            )
            self.assertNotIn(
                decoy_mem.id,
                [m.id for m in memories.search_for_role(role.id, "咖啡")],
            )
            # 3-4 char CJK exact phrase
            self.assertEqual(
                [m.id for m in memories.search_for_role(role.id, "无糖冰")],
                [coffee_mem.id],
            )
            # >4 char continuous CJK sliding bigrams
            self.assertEqual(
                [m.id for m in memories.search_for_role(role.id, "无糖冰美式咖啡")],
                [coffee_mem.id],
            )
            # English prefix + mixed CJK/ASCII
            self.assertEqual(
                [m.id for m in memories.search_for_role(role.id, "Fast")],
                [api_mem.id],
            )
            self.assertEqual(
                [m.id for m in memories.search_for_role(role.id, "Python3 接口")],
                [api_mem.id],
            )
            # Keywords semantic shim via both search_for_role and recall_overflow
            self.assertEqual(
                [m.id for m in memories.search_for_role(role.id, "饮品")],
                [coffee_mem.id],
            )
            recalled = memories.recall_overflow(
                role.id,
                "我想喝点提神的东西",
                exclude_ids=(cat_mem.id,),
                now="2026-11-28T10:00:00+00:00",
            )
            self.assertEqual([m.id for m in recalled], [coffee_mem.id])
            self.assertEqual(recalled[0].last_recalled_at, "2026-11-28T10:00:00+00:00")
            # Recall must not mutate updated_at (protects KV-cache ordering)
            stored_after_recall = conn.execute(
                "SELECT updated_at, last_recalled_at FROM role_memories WHERE id = ?",
                (coffee_mem.id,),
            ).fetchone()
            self.assertEqual(stored_after_recall["updated_at"], coffee_mem.updated_at)
            self.assertEqual(
                stored_after_recall["last_recalled_at"], "2026-11-28T10:00:00+00:00"
            )

            # Empty query category browsing
            prefs = memories.search_for_role(role.id, None, category="preference")
            self.assertEqual([m.id for m in prefs], [coffee_mem.id])

            # Malicious FTS5 syntax inputs never raise OperationalError
            for bad_query in (
                'NOT "OR" * () :-',
                '"unclosed quote',
                "AND OR NEAR ^foo",
                "***",
                "((()))",
                "column:value",
            ):
                with self.subTest(bad_query=bad_query):
                    self.assertIsInstance(
                        memories.search_for_role(role.id, bad_query), list
                    )
                    self.assertIsInstance(
                        memories.recall_overflow(role.id, bad_query), list
                    )

    def test_exact_strict_prefix_relaxed_and_stopword_filtering(self) -> None:
        self.assertEqual(build_fts_query("Tom", mode="search"), ('"Tom"', None))
        self.assertEqual(build_fts_query("Fast", mode="search"), ('"Fast"', '"Fast"*'))
        strict_expr, relaxed_expr = build_fts_query("the Tom in charity", mode="search")
        self.assertEqual(
            strict_expr, '"the" AND "Tom" AND "in" AND "charity"*'.replace("*", "")
        )
        assert relaxed_expr is not None
        self.assertNotIn('"the"', relaxed_expr)
        self.assertNotIn('"in"', relaxed_expr)
        self.assertIn('"Tom"', relaxed_expr)
        self.assertNotIn('"Tom"*', relaxed_expr)
        self.assertIn('"charity"*', relaxed_expr)

        recall_expr, _ = build_fts_query("Tom met car", mode="recall")
        self.assertEqual(recall_expr, '"Tom" OR "met" OR "car"')

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "fts_exact.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            memories = RoleMemories(conn)
            role = roles.create("小岚", "温和")
            memories.add(role.id, "Planted tomatoes in the garden", category="note")
            self.assertEqual(memories.search_for_role(role.id, "Tom"), [])
            self.assertEqual(memories.recall_overflow(role.id, "Tom"), [])

            tom_mem = memories.add(
                role.id, "Met Tom at the charity event", category="note"
            )
            hits = memories.search_for_role(role.id, "Tom")
            self.assertEqual([m.id for m in hits], [tom_mem.id])


class CascadeIntegrityAndSourceEntryTest(unittest.TestCase):
    def test_cascade_delete_fts_integrity_check_and_source_entry_set_null(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "cascade.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            conversations = Conversations(conn)
            memories = RoleMemories(conn)

            target = roles.create("目标", "将被删除")
            survivor = roles.create("保留", "继续存在")

            target_conv = conversations.for_role(target.id)
            survivor_conv = conversations.for_role(survivor.id)

            t_entries = conversations.append_batch(
                target_conv.id,
                (
                    UserMessage(
                        message_id="tu-1",
                        content=(TextContent(text="我喜欢喝乌龙茶"),),
                    ),
                    AssistantMessage(
                        message_id="ta-1",
                        content=(TextContent(text="记下你喜欢乌龙茶"),),
                        finish_reason="stop",
                    ),
                ),
            )
            s_entries = conversations.append_batch(
                survivor_conv.id,
                (
                    UserMessage(
                        message_id="su-1",
                        content=(TextContent(text="明天去北京出差"),),
                    ),
                ),
            )
            memories.add(
                target.id,
                "喜欢乌龙茶",
                category="preference",
                source_entry_id=t_entries[0].entry_id,
            )
            survivor_mem = memories.add(
                survivor.id,
                "11月去北京出差",
                category="note",
                source_entry_id=s_entries[0].entry_id,
            )

            roles.delete(target.id)

            # Both FTS5 virtual tables pass integrity-check with zero orphans
            conn.execute(
                "INSERT INTO role_memories_fts(role_memories_fts) VALUES ('integrity-check')"
            )
            conn.execute(
                "INSERT INTO conversation_entries_fts(conversation_entries_fts) VALUES ('integrity-check')"
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM role_memory_maintenance WHERE role_id = ?",
                    (target.id,),
                ).fetchone()[0],
                0,
            )

            # Deleting referenced conversation entry sets source_entry_id to NULL
            with conn:
                conn.execute(
                    "DELETE FROM conversation_entries WHERE entry_id = ?",
                    (s_entries[0].entry_id,),
                )
            conn.execute(
                "INSERT INTO conversation_entries_fts(conversation_entries_fts) VALUES ('integrity-check')"
            )
            reloaded = memories.list_for_role(survivor.id)
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(reloaded[0].id, survivor_mem.id)
            self.assertIsNone(reloaded[0].source_entry_id)

            # VACUUM keeps seq-based content_rowid FTS5 consistent
            conn.commit()
            conn.execute("VACUUM")
            conn.execute(
                "INSERT INTO role_memories_fts(role_memories_fts) VALUES ('integrity-check')"
            )
            conn.execute(
                "INSERT INTO conversation_entries_fts(conversation_entries_fts) VALUES ('integrity-check')"
            )
            self.assertEqual(
                [m.id for m in memories.search_for_role(survivor.id, "出差")],
                [survivor_mem.id],
            )


class GovernanceRulesAndLifecycleTest(unittest.TestCase):
    def test_ttl_days_conversion_mutual_exclusion_and_category_guard(self) -> None:
        self.assertEqual(
            resolve_note_expires_at(
                category="note",
                expires_at=None,
                ttl_days=7,
                today_local="2026-11-28",
            ),
            "2026-12-05",
        )
        with self.assertRaises(ValueError):
            resolve_note_expires_at(
                category="note",
                expires_at="2026-12-05",
                ttl_days=7,
                today_local="2026-11-28",
            )
        with self.assertRaises(ValueError):
            resolve_note_expires_at(
                category="preference",
                expires_at=None,
                ttl_days=7,
                today_local="2026-11-28",
            )
        with self.assertRaises(ValueError):
            resolve_note_expires_at(
                category="preference",
                expires_at="2026-12-05",
                ttl_days=None,
                today_local="2026-11-28",
            )
        for bad_ttl in (0, 366, True):
            with self.assertRaises(ValueError):
                resolve_note_expires_at(
                    category="note",
                    expires_at=None,
                    ttl_days=bad_ttl,
                    today_local="2026-11-28",
                )
        with self.assertRaises(ValidationError):
            RoleMemory(
                id="m_12345678",
                role_id="r1",
                category="note",
                text="bad date",
                expires_at="2026-02-30",
                created_at="2026-11-28T00:00:00+00:00",
                updated_at="2026-11-28T00:00:00+00:00",
            )

    def test_redlines_never_echo_secrets_dedup_merge_and_pinned_inheritance(
        self,
    ) -> None:
        self.assertTrue(is_near_duplicate("喜欢无糖咖啡！", "喜欢 无糖咖啡"))
        self.assertFalse(is_near_duplicate("喜欢美式咖啡", "喜欢拿铁咖啡"))

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "gov.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            memories = RoleMemories(conn)
            role = roles.create("小岚", "温和")

            secret_inputs = (
                ("sk-supersecretapikey123456", "sk-supersecretapikey123456"),
                ("Bearer mysecrettokenvalue99", "mysecrettokenvalue99"),
                ("-----BEGIN RSA PRIVATE KEY-----\nabc", "BEGIN RSA PRIVATE KEY"),
                ("OPENAI_API_KEY=sk-test1234567890", "sk-test1234567890"),
                (
                    'Traceback (most recent call last):\n  File "a.py", line 1, in <module>',
                    "Traceback",
                ),
            )
            for bad_text, secret_fragment in secret_inputs:
                with self.assertRaises(ValueError) as ctx:
                    memories.save_governed(
                        role.id, text=bad_text, category="preference"
                    )
                self.assertNotIn(secret_fragment, str(ctx.exception))

            # Keyword redline check also refuses without echo
            with self.assertRaises(ValueError) as kw_ctx:
                memories.add(
                    role.id,
                    "正常文本",
                    keywords=("sk-secretkeyword123456",),
                )
            self.assertNotIn("sk-secretkeyword123456", str(kw_ctx.exception))

            # Short ID format m_<8hex> & dedup
            created = memories.save_governed(
                role.id,
                text="喜欢无糖冰美式",
                category="preference",
                keywords=("咖啡",),
                pinned=True,
                today_local="2026-11-28",
                now="2026-11-28T01:00:00+00:00",
            )
            self.assertEqual(created.action, "created")
            self.assertRegex(created.memory.id, r"^m_[0-9a-f]{8}$")

            deduped = memories.save_governed(
                role.id,
                text="喜欢无糖冰美式。",
                category="preference",
                keywords=("饮品", "咖啡"),
                today_local="2026-11-28",
                now="2026-11-28T02:00:00+00:00",
            )
            self.assertEqual(deduped.action, "deduplicated")
            self.assertEqual(deduped.memory.id, created.memory.id)
            self.assertEqual(deduped.memory.keywords, ("咖啡", "饮品"))

            # Merge inherits pinned=True and archives old IDs with superseded_by
            second = memories.save_governed(
                role.id,
                text="每天早上九点喝咖啡",
                category="preference",
                today_local="2026-11-28",
                now="2026-11-28T03:00:00+00:00",
            )
            merged = memories.save_governed(
                role.id,
                text="每天早上九点习惯喝无糖冰美式",
                category="preference",
                replaces_ids=(f"#{created.memory.id}", second.memory.id),
                pinned=False,
                today_local="2026-11-28",
                now="2026-11-28T04:00:00+00:00",
            )
            self.assertEqual(merged.action, "merged")
            self.assertTrue(merged.memory.pinned)
            self.assertEqual(
                set(merged.archived_ids), {created.memory.id, second.memory.id}
            )
            archived = memories.list_for_role(role.id, status="archived")
            self.assertEqual(len(archived), 2)
            self.assertTrue(
                all(item.superseded_by == merged.memory.id for item in archived)
            )

            # Updating note -> project clears expires_at
            note_mem = memories.add(
                role.id,
                "周三提交周报",
                category="note",
                ttl_days=3,
                today_local="2026-11-28",
            )
            self.assertEqual(note_mem.expires_at, "2026-12-01")
            promoted = memories.update(
                role.id,
                note_mem.id,
                "每周固定同步项目周报",
                category="project",
            )
            self.assertEqual(promoted.category, "project")
            self.assertIsNone(promoted.expires_at)

    def test_note_expiry_14_days_and_restore_clears_expired_date(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "notes.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            memories = RoleMemories(conn)
            role = roles.create("小岚", "温和")

            expired_by_date = memories.add(
                role.id,
                "取体检报告",
                category="note",
                expires_at="2026-11-20",
                now="2026-11-18T00:00:00+00:00",
            )
            stale_unpinned = memories.add(
                role.id,
                "临时提醒买电池",
                category="note",
                pinned=False,
                now="2026-11-01T00:00:00+00:00",
            )
            stale_pinned = memories.add(
                role.id,
                "长期置顶便签",
                category="note",
                pinned=True,
                now="2026-11-01T00:00:00+00:00",
            )
            fresh_unpinned = memories.add(
                role.id,
                "刚记录的待办",
                category="note",
                pinned=False,
                now="2026-11-25T00:00:00+00:00",
            )

            expired = memories.expire_stale_notes(
                role.id, now="2026-11-28T12:00:00+00:00"
            )
            self.assertEqual(set(expired), {expired_by_date.id, stale_unpinned.id})
            active_ids = {m.id for m in memories.list_for_role(role.id)}
            self.assertEqual(active_ids, {stale_pinned.id, fresh_unpinned.id})

            # Restoring expired note clears expires_at and refreshes updated_at
            restored = memories.restore(
                role.id,
                expired_by_date.id,
                today_utc="2026-11-28",
                now="2026-11-28T13:00:00+00:00",
            )
            self.assertEqual(restored.status, "active")
            self.assertIsNone(restored.expires_at)
            self.assertEqual(restored.updated_at, "2026-11-28T13:00:00+00:00")
            # Next expiry check does not immediately re-archive restored note
            self.assertEqual(
                memories.expire_stale_notes(role.id, now="2026-11-28T14:00:00+00:00"),
                (),
            )


class ConsolidationGuardrailsTest(unittest.TestCase):
    def test_four_hard_guardrails_and_atomic_transaction(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "consolidate.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            conversations = Conversations(conn)
            memories = RoleMemories(conn)
            role = roles.create("小岚", "温和")
            conv = conversations.for_role(role.id)
            entries = conversations.append_batch(
                conv.id,
                (
                    UserMessage(
                        message_id="u1",
                        content=(TextContent(text="早安"),),
                    ),
                ),
            )
            shared_entry_id = entries[0].entry_id

            m_pinned = memories.add(
                role.id,
                "对花生严重过敏",
                category="profile",
                pinned=True,
                source_entry_id=shared_entry_id,
            )
            m_frag1 = memories.add(
                role.id,
                "喜欢黑咖啡",
                category="preference",
                source_entry_id=shared_entry_id,
            )
            m_frag2 = memories.add(
                role.id,
                "喝咖啡不加糖",
                category="preference",
                source_entry_id=shared_entry_id,
            )
            m_old_note = memories.add(
                role.id,
                "昨天临时不想出门",
                category="note",
            )
            m_untouched = memories.add(
                role.id,
                "住在上海浦东",
                category="profile",
            )
            m_untouched2 = memories.add(
                role.id,
                "周末喜欢爬山",
                category="preference",
            )

            # Guardrail 1: duplicate reference in same plan rejected with zero writes
            dup_plan = ConsolidationPlan(
                merges=(
                    ConsolidationMergeOp(
                        replaces_ids=(m_frag1.id,),
                        text="喜欢黑咖啡",
                        category="preference",
                    ),
                ),
                archives=(ConsolidationArchiveOp(memory_id=m_frag1.id),),
            )
            self.assertTrue(
                validate_consolidation_plan(
                    memories.list_for_role(role.id),
                    dup_plan,
                    today_local="2026-11-28",
                )
            )
            with self.assertRaises(ValueError):
                memories.apply_consolidation_plan(
                    role.id, dup_plan, today_local="2026-11-28"
                )

            # Guardrail 3a: pinned cannot be archived standalone -> zero writes
            pinned_archive_plan = ConsolidationPlan(
                archives=(ConsolidationArchiveOp(memory_id=m_pinned.id),)
            )
            with self.assertRaises(ValueError):
                memories.apply_consolidation_plan(
                    role.id, pinned_archive_plan, today_local="2026-11-28"
                )
            self.assertEqual(len(memories.list_for_role(role.id)), 6)

            # Guardrail 4: >50% circuit breaker trips with zero DB writes
            breaker_plan = ConsolidationPlan(
                archives=(
                    ConsolidationArchiveOp(memory_id=m_frag1.id),
                    ConsolidationArchiveOp(memory_id=m_frag2.id),
                    ConsolidationArchiveOp(memory_id=m_old_note.id),
                    ConsolidationArchiveOp(memory_id=m_untouched.id),
                )
            )
            breaker_result = memories.apply_consolidation_plan(
                role.id, breaker_plan, today_local="2026-11-28"
            )
            self.assertTrue(breaker_result.circuit_breaker_tripped)
            self.assertIsNotNone(breaker_result.warning)
            self.assertEqual(len(memories.list_for_role(role.id)), 6)
            self.assertEqual(
                memories.maintenance_state(role.id).writes_since_consolidation, 6
            )

            # Valid incremental plan: merge pinned+frag1 -> inherits pinned & shared source;
            # archive old_note; untouched memories remain 100% untouched.
            valid_plan = ConsolidationPlan(
                merges=(
                    ConsolidationMergeOp(
                        replaces_ids=(m_pinned.id, m_frag1.id, m_frag2.id),
                        text="对花生严重过敏，平时喜欢喝无糖黑咖啡",
                        category="profile",
                        keywords=("过敏", "咖啡", "饮品"),
                        pinned=False,
                    ),
                ),
                archives=(ConsolidationArchiveOp(memory_id=m_old_note.id),),
            )
            res = memories.apply_consolidation_plan(
                role.id,
                valid_plan,
                today_local="2026-11-28",
                now="2026-11-28T15:00:00+00:00",
            )
            self.assertFalse(res.circuit_breaker_tripped)
            self.assertEqual(res.merged_source_count, 3)
            self.assertEqual(res.created_count, 1)
            self.assertEqual(res.archived_count, 4)

            active = {m.id: m for m in memories.list_for_role(role.id)}
            self.assertEqual(len(active), 3)
            self.assertIn(m_untouched.id, active)
            self.assertIn(m_untouched2.id, active)
            self.assertEqual(active[m_untouched.id], m_untouched)
            self.assertEqual(active[m_untouched2.id], m_untouched2)

            created_mem = active[res.created_ids[0]]
            self.assertTrue(created_mem.pinned)
            self.assertEqual(created_mem.source_entry_id, shared_entry_id)

            maint = memories.maintenance_state(role.id)
            self.assertEqual(maint.writes_since_consolidation, 0)
            self.assertEqual(maint.last_consolidated_at, "2026-11-28T15:00:00+00:00")
            self.assertFalse(maint.should_recommend_consolidation)


class HistorySearchAndLifecycleLockTest(unittest.TestCase):
    def test_search_history_for_role_context_window_and_tool_isolation(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "history.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            conversations = Conversations(conn)
            role = roles.create("小岚", "温和")
            conv = conversations.for_role(role.id)

            long_assistant = "这是邻近下文：" + ("很长的细节" * 120)
            conversations.append_batch(
                conv.id,
                (
                    UserMessage(
                        message_id="u1",
                        content=(TextContent(text="早安，今天天气不错"),),
                    ),
                    UserMessage(
                        message_id="u2",
                        content=(TextContent(text="我们确认把接口密钥前缀改成 v5"),),
                    ),
                    AssistantMessage(
                        message_id="a2-call",
                        content=(
                            ToolCallContent(
                                tool_call_id="tc1",
                                name="read_file",
                                arguments={"path": "x.py"},
                            ),
                        ),
                        finish_reason="tool_calls",
                    ),
                    ToolResultMessage(
                        message_id="t1",
                        tool_call_id="tc1",
                        name="read_file",
                        content=(TextContent(text="工具日志包含接口密钥无关噪声"),),
                        is_error=False,
                    ),
                    AssistantMessage(
                        message_id="a2",
                        content=(TextContent(text=long_assistant),),
                        finish_reason="stop",
                    ),
                    UserMessage(
                        message_id="u3",
                        content=(TextContent(text="后续又聊了别的"),),
                    ),
                ),
            )
            conversations.append_compaction(
                conv.id,
                summary="压缩摘要",
                first_kept_message_id="u3",
                compacted_message_count=5,
            )

            hits = conversations.search_history_for_role(
                role.id, "接口密钥", limit=5, context_window=1
            )
            # Only u2 matched; neighbors are u1 (before) and a2 (after, skipping tool call & tool result)
            self.assertEqual([h.position for h in hits], [1, 2, 5])
            self.assertEqual([h.matched for h in hits], [False, True, False])
            self.assertEqual([h.role for h in hits], ["user", "user", "assistant"])
            self.assertLessEqual(len(hits[2].excerpt), 400)
            self.assertTrue(hits[2].excerpt.endswith("..."))

            # ToolResultMessage text alone is not indexed into conversation_entries_fts
            self.assertEqual(
                conversations.search_history_for_role(role.id, "无关噪声"),
                [],
            )

    def test_search_history_before_position_bm25_block_ranking_and_centered_excerpt(
        self,
    ) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "hist_rank.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            conversations = Conversations(conn)
            role = roles.create("小岚", "温和")
            conv = conversations.for_role(role.id)

            filler = "General advice about jewelry craftsmanship. " * 28
            long_target = (
                f"{filler}"
                "Wait — 1. Jessica Poole (@jessica_poole_jewellery): UK-based bespoke gemstone ring designer. "
                f"{filler}"
            )
            entries = conversations.append_batch(
                conv.id,
                (
                    UserMessage(
                        message_id="u1",
                        content=(TextContent(text="I saw a generic ring today"),),
                    ),
                    AssistantMessage(
                        message_id="a1",
                        content=(TextContent(text="Nice! What style do you like?"),),
                        finish_reason="stop",
                    ),
                    UserMessage(
                        message_id="u_sep",
                        content=(TextContent(text="By the way, how is the weather?"),),
                    ),
                    AssistantMessage(
                        message_id="a_sep",
                        content=(TextContent(text="Sunny and mild today."),),
                        finish_reason="stop",
                    ),
                    UserMessage(
                        message_id="u2",
                        content=(
                            TextContent(
                                text="Tell me about UK designer engagement rings with unusual gemstones"
                            ),
                        ),
                    ),
                    AssistantMessage(
                        message_id="a2",
                        content=(TextContent(text=long_target),),
                        finish_reason="stop",
                    ),
                    UserMessage(
                        message_id="u_cur",
                        content=(
                            TextContent(
                                text="engagement ring designer Instagram UK unusual gemstones"
                            ),
                        ),
                    ),
                ),
            )
            current_pos = entries[-1].position

            hits = conversations.search_history_for_role(
                role.id,
                "engagement ring designer UK unusual gemstones",
                limit=5,
                context_window=1,
                before_position=current_pos,
            )
            # Current turn u_cur (pos 7) is excluded as both match and context neighbor.
            self.assertNotIn(current_pos, [h.position for h in hits])
            # Block containing pos 5/6 (exact/multi-term BM25 best) must rank BEFORE older block pos 1.
            positions = [h.position for h in hits]
            self.assertLess(positions.index(5), positions.index(1))
            hit_a2 = next(h for h in hits if h.position == 6)
            self.assertTrue(hit_a2.matched)
            self.assertLessEqual(len(hit_a2.excerpt), 600)
            self.assertIn("@jessica_poole_jewellery", hit_a2.excerpt)
            hit_a1 = next(h for h in hits if h.position == 2)
            self.assertFalse(hit_a1.matched)

    def test_role_memory_lifecycle_run_guard_and_lazy_expiry_skip(self) -> None:
        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "lifecycle.sqlite3")) as conn,
        ):
            roles = Roles(conn)
            memories = RoleMemories(conn)
            guard = _FakeRunGuard()
            lifecycle = RoleMemoryLifecycle(roles, memories, guard)

            role = roles.create("小岚", "温和")
            active_mem = memories.add(role.id, "常驻偏好")
            expired_note = memories.add(
                role.id,
                "已过期便签",
                category="note",
                expires_at="2000-01-01",
            )

            guard.active_roles.add(role.id)
            # Read-only queries allowed while running, and lazy expiry write is skipped
            listed_while_running = lifecycle.list(role.id)
            self.assertEqual(
                {m.id for m in listed_while_running},
                {active_mem.id, expired_note.id},
            )
            self.assertEqual(lifecycle.maintenance_state(role.id).active_count, 2)

            # Mutating operations blocked while active run exists
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.add(role.id, "新增")
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.update(role.id, active_mem.id, "改写")
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.set_pinned(role.id, active_mem.id, True)
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.archive(role.id, active_mem.id)
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.restore(role.id, active_mem.id)
            with self.assertRaisesRegex(ValueError, "当前角色正在处理任务"):
                lifecycle.delete(role.id, active_mem.id)

            # Once idle, list runs lazy expiry and mutations succeed
            guard.active_roles.remove(role.id)
            listed_idle = lifecycle.list(role.id)
            self.assertEqual([m.id for m in listed_idle], [active_mem.id])
            pinned = lifecycle.set_pinned(role.id, active_mem.id, True)
            self.assertTrue(pinned.pinned)
            archived = lifecycle.archive(role.id, active_mem.id)
            self.assertEqual(archived.status, "archived")
            restored = lifecycle.restore(role.id, expired_note.id)
            self.assertEqual(restored.status, "active")
            self.assertIsNone(restored.expires_at)
            lifecycle.delete(role.id, expired_note.id)
