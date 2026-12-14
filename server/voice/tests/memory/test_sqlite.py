import asyncio
import queue
import threading

import pytest

from voice_server.memory.sqlite import SQLiteMemoryProvider


async def test_recall_ranks_old_answer_before_recent_weak_matches_and_excludes_recent(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    await store.remember("a", "s", "user", "我喜欢的咖啡是拿铁，每次都选拿铁。")
    for index in range(8):
        await store.remember("a", "s", "user", f"第{index}次路过一家咖啡店。")
    context = await store.recall("a", "我喜欢的咖啡是什么", 2)
    assert "拿铁" in context.relevant_memories[0].content
    assert not ({m.id for m in context.relevant_memories} & {m.id for m in context.recent_messages})


class _InterleavingConnection:
    def __init__(self, connection, store):
        self._connection = connection
        self._store = store
        self._clearing = False

    def execute(self, sql, parameters=()):
        normalized = " ".join(sql.split()).upper()
        if normalized == "BEGIN IMMEDIATE":
            cursor = self._connection.execute(sql, parameters)
            self._store.write_transaction_started.set()
            return cursor
        if normalized.startswith("SELECT 1 FROM MEMORY_MESSAGES"):
            cursor = self._connection.execute(sql, parameters)
            self._store.ownership_checked.set()
            if not self._store.release_save.wait(5):
                raise TimeoutError("save was not released")
            return cursor
        if normalized.startswith("DELETE FROM MEMORY_MESSAGES"):
            self._clearing = True
            if self._store.write_transaction_started.is_set():
                self._store.clear_order.put("waiting")
                if not self._store.release_save.wait(5):
                    raise TimeoutError("clear was not released")
            return self._connection.execute(sql, parameters)
        return self._connection.execute(sql, parameters)

    def executescript(self, sql):
        return self._connection.executescript(sql)

    def __enter__(self):
        self._connection.__enter__()
        return self

    def __exit__(self, *args):
        result = self._connection.__exit__(*args)
        if self._clearing:
            self._store.clear_order.put("finished")
        return result

    def close(self):
        self._connection.close()

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()


class _InterleavingSQLiteMemoryProvider(SQLiteMemoryProvider):
    def __init__(self, path):
        super().__init__(path)
        self.write_transaction_started = threading.Event()
        self.ownership_checked = threading.Event()
        self.release_save = threading.Event()
        self.clear_order = queue.Queue()

    def _connect(self):
        return _InterleavingConnection(super()._connect(), self)


async def test_memory_is_device_isolated_and_persistent(tmp_path):
    path = tmp_path / "memory.db"
    first = SQLiteMemoryProvider(path)
    await first.initialize()
    await first.remember("device-a", "s1", "user", "A remembers red")
    await first.remember("device-b", "s2", "user", "B remembers blue")
    await first.close()

    second = SQLiteMemoryProvider(path)
    await second.initialize()
    a = await second.recall("device-a", "red", 10)
    b = await second.recall("device-b", "blue", 10)
    assert [message.content for message in a.recent_messages] == ["A remembers red"]
    assert [message.content for message in b.recent_messages] == ["B remembers blue"]


async def test_recall_returns_related_history_and_bounds_per_device_rows(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db", max_messages_per_device=3)
    await store.initialize()
    await store.remember("a", "s", "user", "我喜欢喝红茶")
    await store.remember("a", "s", "assistant", "记住了")
    await store.remember("a", "s", "user", "天气很好")
    await store.remember("a", "s", "assistant", "好的")

    context = await store.recall("a", "天气怎么样？", 10)
    assert context.relevant_memories == []  # Already present in recent_messages.
    assert [message.content for message in context.recent_messages] == ["记住了", "天气很好", "好的"]


async def test_clear_removes_only_target_device(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    await store.remember("a", "s", "user", "one")
    await store.remember("b", "s", "user", "two")
    await store.clear("a")
    assert not (await store.recall("a", "", 10)).recent_messages
    assert (await store.recall("b", "", 10)).recent_messages[0].content == "two"


async def test_summary_batch_starts_after_checkpoint(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    for index in range(3):
        await store.remember("a", "s", "user", f"m{index}")
    batch = await store.load_summary_batch("a", threshold=3)
    assert [message.content for message in batch.messages] == ["m0", "m1", "m2"]
    await store.save_summary("a", "summary-1", batch.through_message_id)
    assert await store.load_summary_batch("a", threshold=1) is None
    assert (await store.recall("a", "", 2)).summary == "summary-1"


async def test_summary_and_clear_are_device_isolated(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    await store.remember("a", "s", "user", "message-a")
    await store.remember("b", "s", "user", "message-b")
    a_batch = await store.load_summary_batch("a", threshold=1)
    b_batch = await store.load_summary_batch("b", threshold=1)
    await store.save_summary("a", "summary-a", a_batch.through_message_id)
    await store.save_summary("b", "summary-b", b_batch.through_message_id)
    await store.clear("a")
    assert (await store.recall("a", "", 10)).summary == ""
    assert (await store.recall("b", "", 10)).summary == "summary-b"
    assert (await store.recall("b", "", 10)).recent_messages[0].content == "message-b"


async def test_remember_rejects_invalid_fields_and_preserves_content(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    with pytest.raises(ValueError):
        await store.remember("", "session", "user", "content")
    with pytest.raises(ValueError):
        await store.remember("device", "", "user", "content")
    with pytest.raises(ValueError):
        await store.remember("device", "session", "user", "   ")
    with pytest.raises(ValueError):
        await store.remember("device", "session", "system", "content")
    await store.remember("device", "session", "user", "  preserved  ")
    assert (await store.recall("device", "", 1)).recent_messages[0].content == "  preserved  "


async def test_save_summary_rejects_checkpoint_regression(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    for index in range(3):
        await store.remember("a", "s", "user", f"m{index}")
    batch = await store.load_summary_batch("a", threshold=3)
    await store.save_summary("a", "newer", batch.through_message_id)

    with pytest.raises(ValueError):
        await store.save_summary("a", "stale", batch.messages[0].id)

    assert (await store.recall("a", "", 10)).summary == "newer"
    assert await store.load_summary_batch("a", threshold=1) is None


async def test_clear_cannot_commit_between_summary_ownership_check_and_upsert(tmp_path):
    store = _InterleavingSQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    await store.remember("a", "s", "user", "message")
    batch = await store.load_summary_batch("a", threshold=1)

    save_task = asyncio.create_task(
        store.save_summary("a", "must be cleared", batch.through_message_id)
    )
    assert await asyncio.to_thread(store.ownership_checked.wait, 2)
    clear_task = asyncio.create_task(store.clear("a"))
    await asyncio.to_thread(store.clear_order.get, True, 2)
    store.release_save.set()
    await asyncio.gather(save_task, clear_task)

    context = await store.recall("a", "", 10)
    assert context.summary == ""
    assert context.recent_messages == []


async def test_turn_context_keeps_first_question_before_sixth_reply(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    for index in range(11):
        await store.remember("a", "s", "user" if index % 2 == 0 else "assistant", f"m{index}")
    context = await store.recall_for_turn("a", "m10", 10)
    assert context.summary == ""
    assert [m.content for m in context.recent_messages] == [f"m{i}" for i in range(11)]
    assert len((await store.recall("a", "", 10)).recent_messages) == 10
    assert await store.load_summary_batch("a", 12) is None


async def test_summary_backlog_is_batched_and_turn_context_is_bounded(tmp_path):
    store = SQLiteMemoryProvider(tmp_path / "memory.db", context_limit=16)
    await store.initialize()
    for index in range(30):
        await store.remember("a", "s", "user", f"m{index}")
    batch = await store.load_summary_batch("a", 12)
    assert [m.content for m in batch.messages] == [f"m{i}" for i in range(12)]
    await store.save_summary("a", "first batch", batch.through_message_id)
    next_batch = await store.load_summary_batch("a", 12)
    assert [m.content for m in next_batch.messages] == [f"m{i}" for i in range(12, 24)]
    context = await store.recall_for_turn("a", "", 10)
    assert len(context.recent_messages) == 16
    await store.save_summary("a", "second batch", next_batch.through_message_id)
    context = await store.recall_for_turn("a", "", 10)
    assert context.summary == "second batch"
    assert [m.content for m in context.recent_messages] == [f"m{i}" for i in range(20, 30)]


@pytest.mark.parametrize("query", ["请你帮我回忆一下之前提过的乌龙茶", "乌龙茶是我之前讲过的哪一种饮料"])
async def test_long_query_uses_terms_from_both_ends_without_expanding_budget(tmp_path, query):
    from voice_server.memory.sqlite import _memory_terms

    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    target = await store.remember("d", "s", "user", "饮品选乌龙茶")
    await store.remember("d", "s", "user", "晚饭吃面条")
    last = await store.remember("d", "s", "user", "午后去散步")
    await store.save_summary("d", "", last)
    context = await store.recall_for_turn("d", query, 1)
    assert [m.id for m in context.relevant_memories] == [target]
    assert len(_memory_terms(query)) <= 8
    await store.close()
