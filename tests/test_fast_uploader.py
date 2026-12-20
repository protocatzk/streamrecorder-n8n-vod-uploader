import asyncio
import unittest

from tests.test_helpers import install_dependency_stubs

install_dependency_stubs()

from fast_uploader import ParallelTransferrer  # noqa: E402


class _DummySender:
    def __init__(self, task: asyncio.Task) -> None:
        self.previous = task
        self.disconnected = False

    async def disconnect(self) -> None:
        self.disconnected = True


class FastUploaderTests(unittest.IsolatedAsyncioTestCase):
    async def test_finish_upload_propagates_chunk_error_and_disconnects_all_senders(self) -> None:
        transferrer = object.__new__(ParallelTransferrer)

        async def ok_chunk() -> str:
            return "ok"

        async def fail_chunk() -> None:
            raise RuntimeError("MTProto chunk failed")

        s1 = _DummySender(asyncio.create_task(ok_chunk()))
        s2 = _DummySender(asyncio.create_task(fail_chunk()))
        transferrer.senders = [s1, s2]

        with self.assertRaisesRegex(RuntimeError, "MTProto chunk failed"):
            await transferrer.finish_upload()

        self.assertTrue(s1.disconnected)
        self.assertTrue(s2.disconnected)
        self.assertEqual(transferrer.senders, [])

    async def test_finish_upload_succeeds_and_disconnects_all_senders(self) -> None:
        transferrer = object.__new__(ParallelTransferrer)

        async def ok_chunk() -> str:
            return "ok"

        s1 = _DummySender(asyncio.create_task(ok_chunk()))
        s2 = _DummySender(asyncio.create_task(ok_chunk()))
        transferrer.senders = [s1, s2]

        await transferrer.finish_upload()

        self.assertTrue(s1.disconnected)
        self.assertTrue(s2.disconnected)
        self.assertEqual(transferrer.senders, [])


if __name__ == "__main__":
    unittest.main()
