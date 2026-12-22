from itertools import permutations

import pytest
from anyio import create_task_group, fail_after
from anyio.lowlevel import checkpoint
from jumpstarter_protocol import jumpstarter_pb2

from jumpstarter.exporter.inputs import Assignment, InputBuffer, StopMode


def assigned(inputs: InputBuffer) -> Assignment:
    assert inputs.latest.assignment is not None
    return inputs.latest.assignment


def test_update_of_the_same_lease_keeps_its_key():
    inputs = InputBuffer()
    inputs.assign("A", uid="1", client_name="alice")
    before = assigned(inputs)
    inputs.assign("A", uid="1", client_name="bob")
    after = assigned(inputs)
    assert after.key == before.key
    assert after.client_name == "bob"


@pytest.mark.parametrize(
    "between", [lambda inputs: inputs.release(), lambda inputs: inputs.assign("B"), lambda inputs: None]
)
def test_name_that_is_assigned_again_is_another_lease(between):
    inputs = InputBuffer()
    inputs.assign("A", uid="1")
    first = assigned(inputs).key
    between(inputs)
    inputs.assign("A", uid="2")
    assert not inputs.latest.holds(first)


def test_name_that_is_assigned_again_is_another_lease_without_a_uid():
    inputs = InputBuffer()
    inputs.assign("A")
    first = assigned(inputs).key
    inputs.release()
    inputs.assign("A")
    assert not inputs.latest.holds(first)


@pytest.mark.parametrize("order", permutations((StopMode.DRAIN, StopMode.NOW, StopMode.FORCE), 2))
def test_a_stop_only_gets_more_urgent(order):
    inputs = InputBuffer()
    for mode in order:
        inputs.request_stop(mode)
    assert inputs.latest.stop is max(order)


@pytest.mark.anyio
async def test_waiter_sees_the_latest_of_several_updates():
    inputs = InputBuffer()
    seen = []

    async def wait():
        seen.append(await inputs.wait_until(lambda latest: latest.assignment is not None))

    with fail_after(5):
        async with create_task_group() as tg:
            tg.start_soon(wait)
            await checkpoint()
            for name in ("A", "B"):
                await inputs.send(jumpstarter_pb2.StatusResponse(leased=True, lease_name=name, context={"k": name}))
    [latest] = seen
    assert latest.assignment.key.name == "B"
    assert latest.assignment.context == {"k": "B"}
