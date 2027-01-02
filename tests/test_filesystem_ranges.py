"""ACP filesystem range and redaction regressions."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from acp.exceptions import RequestError
from agent.redact import redact_sensitive_text
from hermes_omp_acp._session import ACPRuntime, _RequestContext, _SessionCallbacks, _regular_file_stat


class FilesystemRangeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = patch.dict(os.environ, {"HERMES_HOME": str(self.root / "home")})
        environment.start()
        self.addCleanup(environment.stop)
        self.path = self.root / "fixture.txt"
        self.callbacks = _SessionCallbacks(
            str(self.root), allow_file_requests=True, request_context=_RequestContext(),
        )

    def read(self, **params):
        return asyncio.run(self.callbacks.read_text_file(
            path=str(self.path), session_id="fixture", **params,
        )).content

    def test_limit_applies_with_omitted_first_and_later_start(self):
        self.path.write_text("one\ntwo\nthree\nfour\nfive\n", encoding="utf-8")
        for params, expected in (
            ({"limit": 2}, "one\ntwo\n"),
            ({"line": 1, "limit": 2}, "one\ntwo\n"),
            ({"line": 2, "limit": 2}, "two\nthree\n"),
            ({"line": 5, "limit": 2}, "five\n"),
            ({"line": 6, "limit": 2}, ""),
            ({"line": 2}, "two\nthree\nfour\nfive\n"),
            ({"line": 0, "limit": 1}, "one\n"),
            ({"line": -1, "limit": 1}, "one\n"),
            ({"line": 2, "limit": 0}, "two\nthree\nfour\nfive\n"),
            ({"line": 2, "limit": -1}, "two\nthree\nfour\nfive\n"),
            ({}, "one\ntwo\nthree\nfour\nfive\n"),
            ({"line": 10**30, "limit": 2}, ""),
            ({"line": 2, "limit": 10**30}, "two\nthree\nfour\nfive\n"),
        ):
            with self.subTest(params=params):
                self.assertEqual(self.read(**params), expected)

    def test_bom_unicode_newlines_and_unterminated_eof(self):
        self.path.write_bytes("\ufeff한글\r\nsecond\rthird\nfourth\vlast".encode("utf-8"))
        self.assertEqual(self.read(limit=2), "한글\nsecond\n")
        self.assertEqual(self.read(line=3, limit=2), "third\nfourth\v")
        self.assertEqual(self.read(line=5, limit=2), "last")
        self.assertEqual(self.read(), "한글\nsecond\nthird\nfourth\vlast")
        self.path.write_bytes(b"")
        self.assertEqual(self.read(limit=2), "")
        self.path.unlink()
        self.assertEqual(self.read(limit=2), "")

    def test_bounded_range_does_not_decode_large_unrequested_tail(self):
        with self.path.open("wb") as stream:
            stream.write(b"one\ntwo\nthree\n")
            stream.write(b"unused\n" * 1_000_000)
            stream.write(b"\xff")
        self.assertEqual(self.read(limit=2), "one\ntwo\n")
        self.assertEqual(self.read(line=2, limit=2), "two\nthree\n")
        with self.assertRaises(RequestError):
            self.read()

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires named pipes")
    def test_named_pipes_are_rejected_without_waiting_for_a_peer(self):
        os.mkfifo(self.path)

        async def exercise():
            for operation in (
                lambda: self.callbacks.read_text_file(path=str(self.path), session_id="fixture"),
                lambda: self.callbacks.read_text_file(path=str(self.path), session_id="fixture", limit=1),
                lambda: self.callbacks.write_text_file(content="x", path=str(self.path), session_id="fixture"),
            ):
                with self.assertRaises(RequestError):
                    await operation()

        # A blocking open would hang; opening both ends releases it so the test fails instead.
        watchdog = threading.Timer(5, lambda: os.close(os.open(self.path, os.O_RDWR | os.O_NONBLOCK)))
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        asyncio.run(exercise())
        self.assertTrue(watchdog.is_alive(), "The file bridge waited on a named pipe")

    def test_file_work_leaves_the_event_loop_running(self):
        for name, request in (
            ("_fs_read_text_file", lambda: self.callbacks.read_text_file(
                path=str(self.path), session_id="fixture")),
            ("_fs_write_text_file", lambda: self.callbacks.write_text_file(
                content="x", path=str(self.path), session_id="fixture")),
        ):
            with self.subTest(name=name):
                loop_ran = threading.Event()
                observed = []

                def slow_file_work(params, cwd, *, begin_mutation=None, stopped):
                    if begin_mutation is not None:
                        begin_mutation()
                    observed.append(loop_ran.wait(timeout=5))
                    return {"content": ""}

                async def exercise():
                    asyncio.get_running_loop().call_later(0.05, loop_ran.set)
                    await request()

                with patch(f"hermes_omp_acp._session.{name}", slow_file_work):
                    asyncio.run(exercise())
                self.assertEqual(observed, [True])

    def test_stop_during_write_path_validation_does_not_truncate_target(self):
        self.path.write_text("original", encoding="utf-8")
        validating = threading.Event()
        release = threading.Event()

        def resolve(*args, **kwargs):
            validating.set()
            if not release.wait(5):
                raise RuntimeError("path validation was not released")
            return self.path

        async def exercise():
            request = asyncio.create_task(self.callbacks.write_text_file(
                content="replacement", path=str(self.path), session_id="fixture",
            ))
            try:
                self.assertTrue(await asyncio.to_thread(validating.wait, 2))
                self.assertFalse(await asyncio.wait_for(self.callbacks.drain_file_workers(), 2))
                with self.assertRaisesRegex(RequestError, "file writes have stopped"):
                    await request
            finally:
                release.set()
                await asyncio.gather(request, return_exceptions=True)

        with patch("hermes_omp_acp._session._ensure_path_within_cwd", side_effect=resolve):
            asyncio.run(exercise())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "original")

    def test_concurrent_sessions_cannot_interleave_writes_through_hard_links(self):
        self.path.write_text("original", encoding="utf-8")
        alias = self.root / "alias.txt"
        os.link(self.path, alias)
        first_opened = threading.Event()
        second_opened = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()
        second = _SessionCallbacks(str(self.root), allow_file_requests=True, request_context=_RequestContext())

        truncate = os.ftruncate

        def delayed_truncate(fd, length):
            truncate(fd, length)
            opened, release = (
                (second_opened, release_second) if first_opened.is_set() else (first_opened, release_first)
            )
            opened.set()
            if not release.wait(5):
                raise TimeoutError("write truncation was not released")

        async def exercise():
            first = asyncio.create_task(self.callbacks.write_text_file(
                content="long payload", path=str(self.path), session_id="first",
            ))
            other = None
            try:
                self.assertTrue(await asyncio.to_thread(first_opened.wait, 2))
                other = asyncio.create_task(second.write_text_file(
                    content="short", path=str(alias), session_id="second",
                ))
                await asyncio.to_thread(second_opened.wait, 0.2)
                release_first.set()
                await first
                release_second.set()
                await other
            finally:
                release_first.set()
                release_second.set()
                await asyncio.gather(*(task for task in (first, other) if task is not None), return_exceptions=True)

        with patch("hermes_omp_acp._session.os.ftruncate", side_effect=delayed_truncate):
            asyncio.run(exercise())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "short")

    def test_stalled_write_does_not_block_creation_of_an_unrelated_file(self):
        self.path.write_text("original", encoding="utf-8")
        first_inode = self.path.stat().st_ino
        independent_path = self.root / "unrelated.txt"
        blocked = threading.Event()
        release = threading.Event()
        other_session = _SessionCallbacks(str(self.root), allow_file_requests=True, request_context=_RequestContext())
        truncate = os.ftruncate

        def delayed_truncate(fd, length):
            if os.fstat(fd).st_ino == first_inode:
                blocked.set()
                if not release.wait(5):
                    raise TimeoutError("stalled write was not released")
            truncate(fd, length)

        async def exercise():
            first = asyncio.create_task(self.callbacks.write_text_file(
                content="first", path=str(self.path), session_id="first",
            ))
            other = None
            try:
                self.assertTrue(await asyncio.to_thread(blocked.wait, 2))
                other = asyncio.create_task(other_session.write_text_file(
                    content="independent", path=str(independent_path), session_id="second",
                ))
                await asyncio.wait_for(other, 2)
                self.assertEqual(independent_path.read_text(encoding="utf-8"), "independent")
            finally:
                release.set()
                await asyncio.gather(*(task for task in (first, other) if task is not None), return_exceptions=True)

        # Force the same legacy stripe without changing the inodes on disk.
        with (
            patch("hermes_omp_acp._session.hash", return_value=0, create=True),
            patch("hermes_omp_acp._session.os.ftruncate", side_effect=delayed_truncate),
        ):
            asyncio.run(exercise())

    def test_cancelled_creation_race_loser_cannot_overwrite_winner(self):
        winner_writing = threading.Event()
        loser_opened = threading.Event()
        release = threading.Event()
        other_session = _SessionCallbacks(str(self.root), allow_file_requests=True, request_context=_RequestContext())
        open_file = os.open
        truncate = os.ftruncate
        simulate_old_lookup = True
        target = self.path.resolve()

        def raced_open(path, flags, *args, **kwargs):
            nonlocal simulate_old_lookup
            if path == target and winner_writing.is_set() and not flags & os.O_CREAT and simulate_old_lookup:
                simulate_old_lookup = False
                raise FileNotFoundError(path)
            return open_file(path, flags, *args, **kwargs)

        def signal_open(fd, path):
            if winner_writing.is_set():
                loser_opened.set()
            return _regular_file_stat(fd, path)

        def delayed_truncate(fd, length):
            winner_writing.set()
            if not release.wait(5):
                raise TimeoutError("winning write was not released")
            truncate(fd, length)

        async def exercise():
            first = asyncio.create_task(self.callbacks.write_text_file(
                content="winner", path=str(self.path), session_id="first",
            ))
            other = None
            try:
                self.assertTrue(await asyncio.to_thread(winner_writing.wait, 2))
                other = asyncio.create_task(other_session.write_text_file(
                    content="overwritten", path=str(self.path), session_id="second",
                ))
                self.assertTrue(await asyncio.to_thread(loser_opened.wait, 2))
                self.assertFalse(await asyncio.wait_for(other_session.drain_file_workers(), 2))
                with self.assertRaisesRegex(RequestError, "file writes have stopped"):
                    await other
                release.set()
                await first
            finally:
                release.set()
                await asyncio.gather(*(task for task in (first, other) if task is not None), return_exceptions=True)

        with (
            patch("hermes_omp_acp._session.os.open", side_effect=raced_open),
            patch("hermes_omp_acp._session._regular_file_stat", side_effect=signal_open),
            patch("hermes_omp_acp._session.os.ftruncate", side_effect=delayed_truncate),
        ):
            asyncio.run(exercise())
        self.assertFalse(simulate_old_lookup)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "winner")

    def test_file_replaced_after_open_is_not_reported_as_written(self):
        self.path.write_text("original", encoding="utf-8")
        original = self.root / "original.txt"
        os.link(self.path, original)
        replacement = self.root / "replacement.txt"
        replacement.write_text("editor save", encoding="utf-8")
        opened = threading.Event()
        release = threading.Event()

        def delayed_stat(fd, path):
            info = _regular_file_stat(fd, path)
            opened.set()
            if not release.wait(5):
                raise TimeoutError("opened file was not released")
            return info

        async def exercise():
            request = asyncio.create_task(self.callbacks.write_text_file(
                content="acp overwrite", path=str(self.path), session_id="fixture",
            ))
            try:
                self.assertTrue(await asyncio.to_thread(opened.wait, 2))
                replacement.replace(self.path)
                release.set()
                with self.assertRaisesRegex(RequestError, "changed while waiting to write"):
                    await request
            finally:
                release.set()
                await asyncio.gather(request, return_exceptions=True)

        with patch("hermes_omp_acp._session._regular_file_stat", side_effect=delayed_stat):
            asyncio.run(exercise())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "editor save")
        self.assertEqual(original.read_text(encoding="utf-8"), "original")

    def test_cancelled_write_is_drained_and_queued_write_cannot_mutate(self):
        async def exercise():
            started = threading.Event()
            release = threading.Event()
            writes = []

            def delayed_write(params, cwd, *, begin_mutation, stopped):
                begin_mutation()
                started.set()
                if not release.wait(5):
                    raise RuntimeError("write was not released")
                writes.append(params["content"])

            with patch("hermes_omp_acp._session._fs_write_text_file", side_effect=delayed_write):
                first = asyncio.create_task(self.callbacks.write_text_file(
                    content="first", path=str(self.path), session_id="fixture",
                ))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 5))
                    queued = asyncio.create_task(self.callbacks.write_text_file(
                        content="second", path=str(self.path), session_id="fixture",
                    ))
                    await asyncio.sleep(0)
                    first.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(first.done())
                    drain = asyncio.create_task(self.callbacks.drain_file_workers())
                    await asyncio.sleep(0)
                    self.assertFalse(drain.done())
                    self.assertFalse(queued.done())
                    release.set()
                    await drain
                    with self.assertRaises(asyncio.CancelledError):
                        await first
                    with self.assertRaisesRegex(RequestError, "file writes have stopped"):
                        await queued
                    self.assertEqual(writes, ["first"])
                finally:
                    release.set()

        asyncio.run(exercise())

    def test_close_off_event_loop_returns_without_waiting_for_active_write(self):
        async def exercise():
            started = threading.Event()
            release = threading.Event()
            writes = []
            context = self.callbacks.request_context
            runtime = ACPRuntime(mcp_enabled=False)
            owner, _ = runtime._begin_session(context)

            def delayed_write(params, cwd, *, begin_mutation, stopped):
                begin_mutation()
                started.set()
                if not release.wait(5):
                    raise RuntimeError("write was not released")
                writes.append(params["content"])

            with (
                patch("hermes_omp_acp._session._fs_write_text_file", side_effect=delayed_write),
                patch.object(runtime, "_schedule_cancellation"),
            ):
                first = asyncio.create_task(self.callbacks.write_text_file(
                    content="first", path=str(self.path), session_id="fixture",
                ))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 5))
                    queued = asyncio.create_task(self.callbacks.write_text_file(
                        content="second", path=str(self.path), session_id="fixture",
                    ))
                    await asyncio.sleep(0)
                    async with asyncio.timeout(2):
                        await asyncio.to_thread(runtime.close)
                    self.assertFalse(first.done())
                    release.set()
                    await first
                    with self.assertRaisesRegex(RequestError, "file writes have stopped"):
                        await queued
                    self.assertEqual(writes, ["first"])
                finally:
                    release.set()
                    runtime._finish_session(owner, None)

        asyncio.run(exercise())

    def test_shutdown_hooks_on_event_loop_do_not_wait_for_write(self):
        async def exercise(hook):
            started = threading.Event()
            release = threading.Event()
            finished = threading.Event()
            runtime = ACPRuntime(mcp_enabled=False)
            owner, _ = runtime._begin_session(self.callbacks.request_context)

            def delayed_write(params, cwd, *, begin_mutation, stopped):
                begin_mutation()
                started.set()
                release.wait(2)
                finished.set()

            with (
                patch("hermes_omp_acp._session._fs_write_text_file", side_effect=delayed_write),
                patch.object(runtime, "_schedule_cancellation"),
            ):
                write = asyncio.create_task(self.callbacks.write_text_file(
                    content="first", path=str(self.path), session_id="fixture",
                ))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 2))
                    getattr(runtime, hook)()
                    self.assertFalse(finished.is_set(), f"{hook} waited on the event-loop thread")
                finally:
                    release.set()
                    await write
                    runtime._finish_session(owner, None)

        for hook in ("cancel", "close"):
            with self.subTest(hook=hook):
                self.callbacks = _SessionCallbacks(
                    str(self.root), allow_file_requests=True, request_context=_RequestContext(),
                )
                asyncio.run(exercise(hook))

    def test_timeout_stops_queued_write_before_notifying_peer(self):
        async def exercise():
            started = threading.Event()
            release = threading.Event()
            cancel_started = asyncio.Event()
            finish_cancel = asyncio.Event()
            writes = []

            def delayed_write(params, cwd, *, begin_mutation, stopped):
                begin_mutation()
                writes.append(params["content"])
                if params["content"] == "first":
                    started.set()
                    if not release.wait(5):
                        raise RuntimeError("write was not released")

            async def stall():
                await asyncio.Event().wait()

            async def notify(_context):
                cancel_started.set()
                await finish_cancel.wait()

            runtime = ACPRuntime(mcp_enabled=False)
            context = self.callbacks.request_context
            state = SimpleNamespace(
                request_context=context, callbacks=self.callbacks, process=SimpleNamespace(wait=stall),
                stdout=SimpleNamespace(failure=None, failure_ready=asyncio.Event()),
            )

            async def prompt(deadline):
                async with deadline:
                    await runtime._request(state, "session/prompt", stall())

            with (
                patch("hermes_omp_acp._session._fs_write_text_file", side_effect=delayed_write),
                patch.object(runtime, "_notify_prompt_cancel", side_effect=notify),
            ):
                deadline = asyncio.timeout(None)
                first = asyncio.create_task(self.callbacks.write_text_file(
                    content="first", path=str(self.path), session_id="fixture",
                ))
                request = asyncio.create_task(prompt(deadline))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 5))
                    queued = asyncio.create_task(self.callbacks.write_text_file(
                        content="queued", path=str(self.path), session_id="fixture",
                    ))
                    await asyncio.sleep(0)
                    deadline.reschedule(asyncio.get_running_loop().time())
                    async with asyncio.timeout(5):
                        await cancel_started.wait()
                        release.set()
                        await first
                        with self.assertRaisesRegex(RequestError, "file writes have stopped"):
                            await queued
                    self.assertEqual(writes, ["first"])
                finally:
                    release.set()
                    finish_cancel.set()
                    with self.assertRaises(TimeoutError):
                        await request

        asyncio.run(exercise())

    def test_queued_read_is_rejected_after_cancellation_stops_file_requests(self):
        async def exercise():
            started = threading.Event()
            release = threading.Event()
            reads = []

            def delayed_read(params, cwd, *, stopped):
                reads.append(params["line"])
                if params["line"] == 1:
                    started.set()
                    if not release.wait(5):
                        raise RuntimeError("read was not released")
                return {"content": "result"}

            with patch("hermes_omp_acp._session._fs_read_text_file", side_effect=delayed_read):
                first = asyncio.create_task(self.callbacks.read_text_file(
                    path=str(self.path), session_id="fixture", line=1,
                ))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 5))
                    queued = asyncio.create_task(self.callbacks.read_text_file(
                        path=str(self.path), session_id="fixture", line=2,
                    ))
                    await asyncio.sleep(0)
                    self.callbacks.request_context.file_requests_stopped.set()
                    release.set()
                    self.assertEqual((await first).content, "result")
                    with self.assertRaisesRegex(RequestError, "file reads have stopped"):
                        await queued
                    self.assertEqual(reads, [1])
                finally:
                    release.set()

        asyncio.run(exercise())

    def test_stopped_read_rejects_without_submitting_executor_work(self):
        async def exercise():
            self.callbacks.request_context.file_requests_stopped.set()
            with patch("hermes_omp_acp._session.asyncio.to_thread") as submit:
                with self.assertRaisesRegex(RequestError, "file reads have stopped"):
                    await self.callbacks.read_text_file(path=str(self.path), session_id="fixture")
                submit.assert_not_awaited()

        asyncio.run(exercise())

    def test_drain_does_not_wait_for_executor_queued_write(self):
        async def exercise():
            loop = asyncio.get_running_loop()
            busy = asyncio.Event()
            queued = asyncio.Event()
            release = threading.Event()
            executor = ThreadPoolExecutor(max_workers=1)
            loop.set_default_executor(executor)

            def occupy_worker():
                loop.call_soon_threadsafe(busy.set)
                release.wait(5)

            occupying = loop.run_in_executor(None, occupy_worker)
            submit = executor.submit

            def submit_write(*args, **kwargs):
                result = submit(*args, **kwargs)
                queued.set()
                return result

            try:
                async with asyncio.timeout(2):
                    await busy.wait()
                    with (
                        patch.object(executor, "submit", side_effect=submit_write),
                        patch("hermes_omp_acp._session._fs_write_text_file") as write_file,
                    ):
                        request = asyncio.create_task(self.callbacks.write_text_file(
                            content="queued", path=str(self.path), session_id="fixture",
                        ))
                        await queued.wait()
                        self.assertFalse(await self.callbacks.drain_file_workers())
                        self.assertFalse(occupying.done())
                        with self.assertRaisesRegex(RequestError, "file writes have stopped"):
                            await request
                        release.set()
                        await occupying
                        write_file.assert_not_called()
            finally:
                release.set()
                await occupying

        asyncio.run(exercise())

    def test_cancelled_write_preserves_cancellation_when_worker_fails(self):
        async def exercise():
            started = threading.Event()
            release = threading.Event()

            def failing_write(params, cwd, *, begin_mutation, stopped):
                begin_mutation()
                started.set()
                if not release.wait(5):
                    raise RuntimeError("write was not released")
                raise OSError("write failed")

            with patch("hermes_omp_acp._session._fs_write_text_file", side_effect=failing_write):
                request = asyncio.create_task(self.callbacks.write_text_file(
                    content="first", path=str(self.path), session_id="fixture",
                ))
                try:
                    self.assertTrue(await asyncio.to_thread(started.wait, 5))
                    request.cancel()
                    await asyncio.sleep(0)
                    release.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await request
                finally:
                    release.set()

        asyncio.run(exercise())

    def test_cancelled_inode_waiters_retire_before_active_writer_finishes(self):
        self.path.write_text("original", encoding="utf-8")
        alias = self.root.resolve() / "alias.txt"
        os.link(self.path, alias)
        writing = threading.Event()
        release = threading.Event()
        opened = threading.Event()
        truncate = os.ftruncate
        original_stat = _regular_file_stat

        def delayed_truncate(fd, length):
            truncate(fd, length)
            writing.set()
            if not release.wait(5):
                raise TimeoutError("writer was not released")

        def signal_stat(fd, path):
            info = original_stat(fd, path)
            if Path(path) == alias:
                opened.set()
            return info

        def run_waiter(read):
            callbacks = _SessionCallbacks(str(self.root), allow_file_requests=True, request_context=_RequestContext())

            async def exercise():
                if read:
                    request = asyncio.create_task(callbacks.read_text_file(path=str(alias), session_id="reader"))
                else:
                    request = asyncio.create_task(callbacks.write_text_file(
                        content="loser", path=str(alias), session_id="writer",
                    ))
                self.assertTrue(await asyncio.to_thread(opened.wait, 2))
                request.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await request

            asyncio.run(exercise())

        async def exercise():
            writer = asyncio.create_task(self.callbacks.write_text_file(
                content="complete", path=str(self.path), session_id="writer",
            ))
            try:
                self.assertTrue(await asyncio.to_thread(writing.wait, 2))
                for read in (False, True):
                    opened.clear()
                    await asyncio.wait_for(asyncio.to_thread(run_waiter, read), 2)
                    self.assertFalse(writer.done())
            finally:
                release.set()
                await writer

        with (
            patch("hermes_omp_acp._session.os.ftruncate", side_effect=delayed_truncate),
            patch("hermes_omp_acp._session._regular_file_stat", side_effect=signal_stat),
        ):
            asyncio.run(exercise())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "complete")

    def test_stop_after_mkdir_does_not_create_target(self):
        self.path = self.root / "new" / "target.txt"
        made_directory = threading.Event()
        release = threading.Event()
        mkdir = Path.mkdir
        parent = self.path.parent.resolve()

        def delayed_mkdir(path, *args, **kwargs):
            mkdir(path, *args, **kwargs)
            if path == parent:
                made_directory.set()
                if not release.wait(5):
                    raise TimeoutError("mkdir was not released")

        async def exercise():
            request = asyncio.create_task(self.callbacks.write_text_file(
                content="not created", path=str(self.path), session_id="fixture",
            ))
            try:
                self.assertTrue(await asyncio.to_thread(made_directory.wait, 2))
                request.cancel()
                await asyncio.sleep(0)
                self.assertFalse(request.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await request

        with patch.object(Path, "mkdir", delayed_mkdir):
            asyncio.run(exercise())
        self.assertFalse(self.path.exists())

    def test_cancel_after_exclusive_create_finishes_the_file(self):
        created = threading.Event()
        release = threading.Event()
        open_file = os.open
        target = self.path.resolve()

        def delayed_create(path, flags, *args, **kwargs):
            descriptor = open_file(path, flags, *args, **kwargs)
            if Path(path) == target and flags & os.O_EXCL:
                created.set()
                if not release.wait(5):
                    os.close(descriptor)
                    raise TimeoutError("create was not released")
            return descriptor

        async def exercise():
            request = asyncio.create_task(self.callbacks.write_text_file(
                content="complete", path=str(self.path), session_id="fixture",
            ))
            try:
                self.assertTrue(await asyncio.to_thread(created.wait, 2))
                request.cancel()
                await asyncio.sleep(0)
                self.assertFalse(request.done())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await request

        with patch("hermes_omp_acp._session.os.open", side_effect=delayed_create):
            asyncio.run(exercise())
        self.assertEqual(self.path.read_text(encoding="utf-8"), "complete")

    def test_read_waits_for_new_file_to_be_written_after_exclusive_open(self):
        created = threading.Event()
        read_opened = threading.Event()
        release = threading.Event()
        open_file = os.open
        target = self.path.resolve()
        reader = _SessionCallbacks(str(self.root), allow_file_requests=True, request_context=_RequestContext())

        def delay_after_create(path, flags, *args, **kwargs):
            descriptor = open_file(path, flags, *args, **kwargs)
            if Path(path) == target:
                if flags & os.O_EXCL:
                    created.set()
                    if not release.wait(5):
                        os.close(descriptor)
                        raise TimeoutError("creation was not released")
                elif flags & os.O_ACCMODE == os.O_RDONLY:
                    read_opened.set()
            return descriptor

        async def exercise():
            writer = asyncio.create_task(self.callbacks.write_text_file(
                content="initial contents", path=str(self.path), session_id="writer",
            ))
            read = None
            try:
                self.assertTrue(await asyncio.to_thread(created.wait, 2))
                read = asyncio.create_task(reader.read_text_file(path=str(self.path), session_id="reader"))
                self.assertFalse(await asyncio.to_thread(read_opened.wait, 0.2))
                release.set()
                await writer
                self.assertEqual((await read).content, "initial contents")
            finally:
                release.set()
                await asyncio.gather(*(task for task in (writer, read) if task is not None), return_exceptions=True)

        with patch("hermes_omp_acp._session.os.open", side_effect=delay_after_create):
            asyncio.run(exercise())

    def test_read_through_hard_link_waits_for_truncated_writer(self):
        self.path.write_text("old", encoding="utf-8")
        alias = self.root.resolve() / "alias.txt"
        os.link(self.path, alias)
        writing = threading.Event()
        read_opened = threading.Event()
        release = threading.Event()
        truncate = os.ftruncate

        def delayed_truncate(fd, length):
            truncate(fd, length)
            writing.set()
            if not release.wait(5):
                raise TimeoutError("writer was not released")

        def signal_stat(fd, path):
            info = _regular_file_stat(fd, path)
            if Path(path) == alias:
                read_opened.set()
            return info

        async def exercise():
            reader = _SessionCallbacks(str(self.root), allow_file_requests=True, request_context=_RequestContext())
            writer = asyncio.create_task(self.callbacks.write_text_file(
                content="complete replacement", path=str(self.path), session_id="writer",
            ))
            read = None
            try:
                self.assertTrue(await asyncio.to_thread(writing.wait, 2))
                read = asyncio.create_task(reader.read_text_file(path=str(alias), session_id="reader"))
                self.assertTrue(await asyncio.to_thread(read_opened.wait, 2))
                self.assertFalse(read.done())
                release.set()
                await writer
                self.assertEqual((await read).content, "complete replacement")
            finally:
                release.set()
                await asyncio.gather(*(task for task in (writer, read) if task), return_exceptions=True)

        with (
            patch("hermes_omp_acp._session.os.ftruncate", side_effect=delayed_truncate),
            patch("hermes_omp_acp._session._regular_file_stat", side_effect=signal_stat),
        ):
            asyncio.run(exercise())

    def test_redaction_keeps_multiline_context_and_is_forced(self):
        # Synthetic credentials only. Redact once after joining the range, not
        # separately per line: control-split tokens need the complete context.
        sensitive = "API_KEY=" + "fixture-secret-value-123456789\n sk-abc\nmnopqrstuvwxyz123456\n"
        self.path.write_text("safe\n" + sensitive + "outside\n", encoding="utf-8")
        with patch("agent.redact._REDACT_ENABLED", False):
            expected = redact_sensitive_text(sensitive, force=True)
            self.assertNotIn("fixture-secret-value-123456789", expected)
            self.assertNotIn("mnopqrstuvwxyz123456", expected)
            self.assertEqual(self.read(line=2, limit=3), expected)
            first = self.read(limit=2)
            self.assertNotIn("fixture-secret-value-123456789", first)
            self.assertTrue(first.startswith("safe\n"))
            self.assertNotIn("outside", first)


if __name__ == "__main__":
    unittest.main()
