import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from acp import connect_to_agent
from acp.connection import StreamDirection
from acp.schema import TextContentBlock

from hermes_omp_acp._session import ACPRuntime, _RequestContext, _SessionCallbacks, _SessionWriter
from hermes_omp_acp.errors import ACPCancelledError, ACPError, ACPTimeoutError


def frame(direction, **message):
    return SimpleNamespace(direction=direction, message=message)


def update(model, session="fixture"):
    return frame(StreamDirection.INCOMING, method="session/update", params={
        "sessionId": session, "update": {"sessionUpdate": "config_option_update", "configOptions": [
            {"id": "model", "category": "model", "currentValue": model},
        ]},
    })


class ModelWireOrderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.context = _RequestContext(session_id="fixture")
        self.callbacks = _SessionCallbacks(".", allow_file_requests=False, request_context=self.context)
        self.callbacks.initializing = False
        self.callbacks.expected_model = "fixture/model"
        self.callbacks.wire_method = "session/set_config_option"

    def outgoing(self, method, request_id):
        writer = _SessionWriter(SimpleNamespace(write=lambda _: None), self.callbacks)
        writer.write(json.dumps({"method": method, "id": request_id}).encode())

    def reply(self, request_id, **payload):
        self.callbacks.observe(frame(StreamDirection.INCOMING, id=request_id, **payload))

    def select(self):
        self.outgoing("session/set_config_option", 1)
        self.reply(1, result={})

    async def test_bootstrap_barrier_precedes_selection_only_for_affected_omp(self):
        for affected in (True, False):
            with self.subTest(affected=affected):
                runtime = ACPRuntime(command="unused", args=[])
                started = asyncio.Event()
                methods = []
                callbacks = None

                @asynccontextmanager
                async def session(*, request_context):
                    nonlocal callbacks
                    callbacks = _SessionCallbacks(".", allow_file_requests=False, request_context=request_context)
                    callbacks.needs_omp_bootstrap = affected
                    request_context.session_id = "fixture"

                    async def select(**_):
                        return {}

                    async def prompt(**_):
                        return {"stopReason": "end_turn"}

                    yield SimpleNamespace(
                        callbacks=callbacks, request_context=request_context,
                        connection=SimpleNamespace(set_session_model=select, prompt=prompt),
                        session={"sessionId": "fixture"},
                    )

                async def request(_state, method, awaitable):
                    methods.append(method)
                    if method == "session/bootstrap":
                        started.set()
                    return await awaitable

                with patch.object(runtime, "_session", side_effect=session), patch.object(runtime, "_request", side_effect=request):
                    task = asyncio.create_task(runtime.run("hello", "fixture/model", 30))
                    try:
                        if affected:
                            await asyncio.wait_for(started.wait(), 2)
                            self.assertEqual(methods, ["session/bootstrap"])
                            callbacks.observe(frame(StreamDirection.INCOMING, method="session/update", params={
                                "sessionId": "other", "update": {"sessionUpdate": "available_commands_update"},
                            }))
                            self.assertFalse(callbacks.bootstrap_ready.is_set())
                            callbacks.observe(frame(StreamDirection.INCOMING, method="session/update", params={
                                "sessionId": "fixture", "update": {"sessionUpdate": "available_commands_update"},
                            }))
                        await task
                    finally:
                        if not task.done():
                            task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                self.assertEqual(methods, (["session/bootstrap"] if affected else []) + [
                    "session/set_model", "session/prompt",
                ])

    def test_bootstrap_update_before_session_response_is_retained(self):
        self.context.session_id = None
        self.callbacks.observe(frame(StreamDirection.INCOMING, method="session/update", params={
            "sessionId": "fixture", "update": {"sessionUpdate": "available_commands_update"},
        }))
        self.assertEqual(self.callbacks.bootstrap_session_id, "fixture")
        self.assertFalse(self.callbacks.bootstrap_ready.is_set())

    def test_only_correlated_success_enables_tracking_in_wire_order(self):
        self.outgoing("session/set_config_option", 1)
        self.callbacks.observe(update("old"))
        self.reply(99, result={})
        self.callbacks.observe(update("old"))
        self.assertIsNone(self.context.model_mismatch)
        self.reply(1, result={})
        self.callbacks.observe(update("other-session", "other"))
        self.assertIsNone(self.context.model_mismatch)
        self.callbacks.observe(update("replacement"))
        self.assertIn("'replacement'", str(self.context.model_mismatch))

    def test_selection_frames_before_the_request_write_are_ignored(self):
        self.reply(1, result={})
        self.callbacks.observe(update("old"))
        self.outgoing("session/set_config_option", 1)
        self.assertIsNone(self.context.model_mismatch)
        self.reply(1, result={})
        self.callbacks.observe(update("replacement"))
        self.assertIn("'replacement'", str(self.context.model_mismatch))

    def test_error_reply_does_not_enable_tracking(self):
        self.outgoing("session/set_config_option", 1)
        self.reply(1, error={"code": -1})
        self.callbacks.observe(update("replacement"))
        self.assertIsNone(self.context.model_mismatch)

    def test_terminal_prompt_reply_cuts_off_only_subsequent_updates(self):
        for before in (True, False):
            with self.subTest(before=before):
                self.setUp()
                self.select()
                self.callbacks.wire_method = "session/prompt"
                self.callbacks.wire_id = None
                self.outgoing("session/prompt", 2)
                self.reply(99, result={})
                if before:
                    self.callbacks.observe(update("replacement"))
                self.reply(2, result={})
                if not before:
                    self.callbacks.observe(update("replacement"))
                if before:
                    self.assertIn("'replacement'", str(self.context.model_mismatch))
                else:
                    self.assertIsNone(self.context.model_mismatch)

    def test_prompt_reply_before_drain_keeps_wire_order(self):
        self.select()
        self.callbacks.wire_method = "session/prompt"
        self.callbacks.wire_id = None
        self.outgoing("session/prompt", 2)
        self.reply(2, result={})
        self.callbacks.observe(update("replacement"))
        self.assertIsNone(self.context.model_mismatch)

    async def test_switch_between_scheduling_and_dispatch_never_sends_prompt(self):
        self.select()
        sent = False

        async def prompt():
            nonlocal sent
            sent = True

        async def wait_forever():
            await asyncio.Event().wait()

        state = SimpleNamespace(
            callbacks=self.callbacks, request_context=self.context,
            process=SimpleNamespace(wait=wait_forever),
            stdout=SimpleNamespace(failure=None, failure_ready=asyncio.Event()),
        )
        runtime = ACPRuntime(command="unused", args=[])
        original = asyncio.create_task
        scheduled = False

        def create_task(coro, *args, **kwargs):
            nonlocal scheduled
            if not scheduled:
                scheduled = True
                asyncio.get_running_loop().call_soon(self.callbacks.observe, update("replacement"))
            return original(coro, *args, **kwargs)

        with patch("hermes_omp_acp._session.asyncio.create_task", side_effect=create_task):
            with self.assertRaises(ACPError) as raised:
                await runtime._request(state, "session/prompt", prompt())
        self.assertFalse(sent)
        self.assertIs(raised.exception.prompt_dispatched, False)
        self.assertIn("before the prompt", str(raised.exception))

    async def test_switch_during_model_selection_wait_reports_before_prompt(self):
        async def select():
            self.select()
            self.callbacks.observe(update("replacement"))
            return {}

        async def wait_forever():
            await asyncio.Event().wait()

        state = SimpleNamespace(
            callbacks=self.callbacks, request_context=self.context,
            process=SimpleNamespace(wait=wait_forever),
            stdout=SimpleNamespace(failure=None, failure_ready=asyncio.Event()),
        )
        runtime = ACPRuntime(command="unused", args=[])
        with self.assertRaisesRegex(ACPError, "before the prompt") as raised:
            await runtime._request(state, "session/set_config_option", select())
        self.assertIs(raised.exception.prompt_dispatched, False)

    async def test_queued_sdk_prompt_is_never_written_after_switch(self):
        self.select()
        self.callbacks.wire_method = "session/prompt"
        self.context.prompt_dispatched = None
        draining = asyncio.Event()
        release = asyncio.Event()
        methods = []

        def write(data):
            methods.append(json.loads(data)["method"])

        async def drain():
            draining.set()
            await release.wait()

        async def stall():
            await asyncio.Event().wait()

        writer = _SessionWriter(SimpleNamespace(write=write, drain=drain), self.callbacks)
        connection = connect_to_agent(self.callbacks, writer, asyncio.StreamReader())
        self.context.connection = connection
        runtime = ACPRuntime(command="unused", args=[])
        state = SimpleNamespace(
            callbacks=self.callbacks, request_context=self.context,
            process=SimpleNamespace(wait=stall),
            stdout=SimpleNamespace(failure=None, failure_ready=asyncio.Event()),
        )
        notification = asyncio.create_task(connection.cancel("fixture"))
        try:
            async with asyncio.timeout(2):
                await draining.wait()
                queued = asyncio.Event()

                async def prompt():
                    queued.set()
                    return await connection.prompt(
                        session_id="fixture", prompt=[TextContentBlock(type="text", text="hello")],
                    )

                request = asyncio.create_task(runtime._request(state, "session/prompt", prompt()))
                await queued.wait()
                self.reply(1, result={})  # A duplicate selection reply must not mask the next update.
                self.callbacks.observe(update("replacement"))
                release.set()
                await notification
                with self.assertRaisesRegex(ACPError, "before the prompt") as raised:
                    await request
            self.assertIs(raised.exception.prompt_dispatched, False)
        finally:
            release.set()
            await connection.close()
        self.assertEqual(methods, ["session/cancel"])

    async def test_caller_cancel_during_replacement_stop_is_preserved(self):
        self.select()
        stopping = asyncio.Event()

        async def cancel(_session_id):
            stopping.set()
            await asyncio.Event().wait()

        async def prompt():
            self.context.prompt_dispatched = True
            self.callbacks.observe(update("replacement"))
            await asyncio.Event().wait()

        async def wait_forever():
            await asyncio.Event().wait()

        self.context.connection = SimpleNamespace(cancel=cancel)
        state = SimpleNamespace(
            callbacks=self.callbacks, request_context=self.context,
            process=SimpleNamespace(wait=wait_forever),
            stdout=SimpleNamespace(failure=None, failure_ready=asyncio.Event()),
        )
        runtime = ACPRuntime(command="unused", args=[])
        task = asyncio.create_task(runtime._request(state, "session/prompt", prompt()))
        await stopping.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_deadline_during_replacement_stop_preserves_known_mismatch(self):
        await self._assert_deadline_preserves_mismatch("peer-stop")

    async def test_deadline_before_waiter_resumes_preserves_latched_mismatch(self):
        await self._assert_deadline_preserves_mismatch("before-waiter")

    async def test_deadline_during_request_cleanup_preserves_latched_mismatch(self):
        await self._assert_deadline_preserves_mismatch("cleanup")

    async def test_deadline_during_successful_selection_cleanup_preserves_later_switch(self):
        await self._assert_deadline_preserves_mismatch("selection-cleanup")

    async def test_deadline_while_selection_write_drains_preserves_later_switch(self):
        await self._assert_deadline_preserves_mismatch("selection-drain")

    async def test_switch_after_deadline_before_timeout_callback_is_ignored(self):
        self.select()
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(None) as deadline:
                self.context.deadline = deadline
                deadline.reschedule(asyncio.get_running_loop().time())
                self.assertFalse(deadline.expired())
                self.callbacks.observe(update("replacement"))
                self.assertIsNone(self.context.model_mismatch)
                await asyncio.Event().wait()

    async def test_switch_after_deadline_callback_before_cleanup_is_ignored(self):
        self.select()
        with self.assertRaises(TimeoutError):
            async with asyncio.timeout(None) as deadline:
                self.context.deadline = deadline
                deadline.reschedule(asyncio.get_running_loop().time())
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    self.assertTrue(deadline.expired())
                    self.callbacks.observe(update("replacement"))
                    self.assertIsNone(self.context.model_mismatch)
                    raise

    async def test_switch_during_deadline_cancellation_remains_timeout(self):
        await self._assert_deadline_preserves_mismatch("after-deadline")

    async def test_switch_during_deadline_cleanup_remains_timeout(self):
        await self._assert_deadline_preserves_mismatch("after-cleanup")

    async def _assert_deadline_preserves_mismatch(self, phase):
        runtime = ACPRuntime(command="unused", args=[])
        stopping = asyncio.Event()
        deadline = asyncio.timeout(None)
        gather = asyncio.gather
        active_callbacks = None
        selecting = phase in ("selection-cleanup", "selection-drain")

        async def stall():
            await asyncio.Event().wait()

        async def cleanup(*tasks, **kwargs):
            if phase in ("cleanup", "selection-cleanup", "after-cleanup"):
                if phase == "selection-cleanup":
                    active_callbacks.observe(update("replacement"))
                stopping.set()
                try:
                    await stall()
                finally:
                    if phase == "after-cleanup":
                        active_callbacks.observe(update("replacement"))
                    await gather(*tasks, **kwargs)
            return await gather(*tasks, **kwargs)

        @asynccontextmanager
        async def session(*, request_context):
            nonlocal active_callbacks
            callbacks = _SessionCallbacks(".", allow_file_requests=False, request_context=request_context)
            active_callbacks = callbacks
            callbacks.expected_model = "fixture/model"
            callbacks.selection_accepted = not selecting
            request_context.session_id = "fixture"

            async def prompt(**_):
                request_context.prompt_dispatched = True
                if phase not in ("after-deadline", "after-cleanup"):
                    callbacks.observe(update("replacement"))
                elif phase == "after-deadline":
                    stopping.set()
                if phase == "before-waiter":
                    deadline.reschedule(asyncio.get_running_loop().time())
                if phase not in ("cleanup", "after-cleanup"):
                    await stall()

            async def cancel(_session_id):
                if phase == "after-deadline":
                    callbacks.observe(update("replacement"))
                stopping.set()
                if phase == "peer-stop":
                    await stall()

            async def drain():
                callbacks.observe(frame(StreamDirection.INCOMING, id=1, result={}))
                if phase == "selection-drain":
                    callbacks.observe(update("replacement"))
                    deadline.reschedule(asyncio.get_running_loop().time())
                    stopping.set()
                    await stall()

            async def set_model(**_):
                writer = _SessionWriter(SimpleNamespace(write=lambda _: None, drain=drain), callbacks)
                writer.write(b'{"method":"session/set_model","id":1}')
                await writer.drain()
                return {}

            request_context.connection = SimpleNamespace(
                prompt=prompt, cancel=cancel, set_session_model=set_model,
            )
            yield SimpleNamespace(
                callbacks=callbacks, request_context=request_context,
                process=SimpleNamespace(wait=stall),
                stdout=SimpleNamespace(failure=None, failure_ready=asyncio.Event()),
                connection=request_context.connection, session={"sessionId": "fixture"},
            )

        with (
            patch.object(runtime, "_session", side_effect=session),
            patch("hermes_omp_acp._session.asyncio.timeout", return_value=deadline),
            patch("hermes_omp_acp._session.asyncio.gather", side_effect=cleanup),
        ):
            model = "fixture/model" if selecting else None
            run = asyncio.create_task(runtime.run("hello", model, 30))
            try:
                await asyncio.wait_for(stopping.wait(), 2)
                if phase in ("before-waiter", "selection-drain"):
                    self.assertTrue(deadline.expired())
                else:
                    deadline.reschedule(asyncio.get_running_loop().time())
                if phase in ("after-deadline", "after-cleanup"):
                    with self.assertRaises(ACPTimeoutError):
                        await run
                else:
                    with self.assertRaisesRegex(ACPError, "switched to 'replacement'.*'fixture/model'"):
                        await run
            finally:
                if not run.done():
                    run.cancel()
                    await gather(run, return_exceptions=True)

    async def test_explicit_cancel_during_replacement_stop_keeps_cancel_handoff(self):
        self.select()
        stopping = asyncio.Event()
        release = asyncio.Event()

        async def cancel(_session_id):
            stopping.set()
            await release.wait()

        async def prompt():
            self.context.prompt_dispatched = True
            self.callbacks.observe(update("replacement"))
            await release.wait()

        async def wait_forever():
            await asyncio.Event().wait()

        self.context.connection = SimpleNamespace(cancel=cancel)
        state = SimpleNamespace(
            callbacks=self.callbacks, request_context=self.context,
            process=SimpleNamespace(wait=wait_forever),
            stdout=SimpleNamespace(failure=None, failure_ready=asyncio.Event()),
        )
        runtime = ACPRuntime(command="unused", args=[])
        task = asyncio.create_task(runtime._request(state, "session/prompt", prompt()))
        await stopping.wait()
        self.context.cancel_requested = True
        release.set()
        with self.assertRaises(ACPCancelledError):
            await task
