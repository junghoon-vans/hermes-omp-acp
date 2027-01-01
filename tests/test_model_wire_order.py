import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from acp.connection import StreamDirection

from hermes_omp_acp._session import ACPRuntime, _RequestContext, _SessionCallbacks
from hermes_omp_acp.errors import ACPCancelledError, ACPError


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
        self.callbacks.observe(frame(StreamDirection.OUTGOING, method=method, id=request_id))

    def reply(self, request_id, **payload):
        self.callbacks.observe(frame(StreamDirection.INCOMING, id=request_id, **payload))

    def select(self):
        self.outgoing("session/set_config_option", 1)
        self.reply(1, result={})

    def test_only_correlated_success_enables_tracking_in_wire_order(self):
        self.outgoing("session/set_config_option", 1)
        self.callbacks.observe(update("old"))
        self.reply(99, result={})
        self.callbacks.observe(update("old"))
        self.assertIsNone(self.callbacks.replacement_model)
        self.reply(1, result={})
        self.callbacks.observe(update("other-session", "other"))
        self.assertIsNone(self.callbacks.replacement_model)
        self.callbacks.observe(update("replacement"))
        self.assertEqual(self.callbacks.replacement_model, "replacement")

    def test_early_selection_frames_are_replayed_after_outgoing_observation(self):
        self.callbacks.observe(update("old"))
        self.reply(1, result={})
        self.callbacks.observe(update("replacement"))
        self.outgoing("session/set_config_option", 1)
        self.assertEqual(self.callbacks.replacement_model, "replacement")

    def test_error_reply_does_not_enable_tracking(self):
        self.outgoing("session/set_config_option", 1)
        self.reply(1, error={"code": -1})
        self.callbacks.observe(update("replacement"))
        self.assertIsNone(self.callbacks.replacement_model)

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
                self.assertEqual(self.callbacks.replacement_model, "replacement" if before else None)

    def test_prompt_reply_before_outgoing_observation_keeps_wire_order(self):
        self.select()
        self.callbacks.wire_method = "session/prompt"
        self.callbacks.wire_id = None
        self.reply(2, result={})
        self.callbacks.observe(update("replacement"))
        self.outgoing("session/prompt", 2)
        self.assertIsNone(self.callbacks.replacement_model)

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
