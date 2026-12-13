"""Offline host contract for the same turn rules used by the CLI."""
from pathlib import Path
import sys
import unittest
from unittest.mock import AsyncMock, Mock, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from corps_core import CorpsLoop, InvalidTurn, LlmResult, LlmToolCall


def batch(*ids, reason="tool_calls"):
    calls = tuple(LlmToolCall(key, "fixture", "{}") for key in ids)
    return LlmResult("", "local", "test", 0, reason, tool_calls=calls)


class CorpsCoreTest(unittest.IsolatedAsyncioTestCase):
    async def test_host_controls_tools_and_last_turn_is_answer_only(self):
        answer = LlmResult("finished", "local", "test", 0, "stop")
        first = batch("a", "b")
        complete = AsyncMock(side_effect=[first, answer])
        dispatch = AsyncMock()
        result = await CorpsLoop(max_turns=2).run(complete, dispatch, Mock())
        self.assertEqual(result, "finished")
        self.assertEqual(complete.await_args_list, [call(True), call(False)])
        self.assertEqual(dispatch.await_args_list, [call(item) for item in first.tool_calls])

    async def test_reject_entire_invalid_batch_including_reused_ids(self):
        for reply in (batch("ok", " "), batch("ok", "ok"), batch("ok", "past"),
                      batch("a", "b", "c"), batch("ok", reason="length"), batch(reason="stop")):
            with self.subTest(reply=reply):
                dispatch = AsyncMock()
                with self.assertRaises(InvalidTurn):
                    await CorpsLoop(max_turns=2, max_batch=2, previous_ids=["past"]).run(
                        AsyncMock(return_value=reply), dispatch, Mock())
                dispatch.assert_not_awaited()

    async def test_no_effect_when_resume_has_one_or_zero_turns_left(self):
        for remaining in (0, 1):
            complete, dispatch = AsyncMock(return_value=batch("a")), AsyncMock()
            with self.assertRaises(InvalidTurn):
                await CorpsLoop(max_turns=remaining).run(complete, dispatch, Mock())
            self.assertEqual(complete.await_count, remaining)
            dispatch.assert_not_awaited()

    async def test_stop_after_model_or_between_tools(self):
        for checks, expected in ((1, 0), (3, 1)):
            check = Mock(side_effect=[None] * checks + [InterruptedError()])
            dispatch = AsyncMock()
            with self.assertRaises(InterruptedError):
                await CorpsLoop(max_turns=3).run(AsyncMock(return_value=batch("a", "b")), dispatch, check)
            self.assertEqual(dispatch.await_count, expected)

    async def test_host_failure_never_retries_an_action_or_continues_the_batch(self):
        complete = AsyncMock(return_value=batch("a", "b"))
        dispatch = AsyncMock(side_effect=PermissionError())
        with self.assertRaises(PermissionError):
            await CorpsLoop(max_turns=3).run(complete, dispatch, Mock())
        complete.assert_awaited_once()
        dispatch.assert_awaited_once()

    async def test_refused_action_stops_siblings_before_model_reconsiders(self):
        first = batch("a", "b")
        complete = AsyncMock(side_effect=[first, LlmResult("declined", "local", "test", 0, "stop")])
        dispatch = AsyncMock(return_value=False)
        result = await CorpsLoop(max_turns=2).run(complete, dispatch, Mock())
        self.assertEqual(result, "declined")
        dispatch.assert_awaited_once_with(first.tool_calls[0])


if __name__ == "__main__":
    unittest.main()
