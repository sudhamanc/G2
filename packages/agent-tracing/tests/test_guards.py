"""Task 2.5 tests: find_sync_runner_calls — the per-agent adoption guard."""

from galaxy_agent_tracing.testing import find_sync_runner_calls


def test_sync_runner_run_is_flagged() -> None:
    source = "def handle():\n    events = runner.run(user_id='u', session_id='s')\n"
    assert find_sync_runner_calls(source) == [2]


def test_run_async_is_not_flagged() -> None:
    source = (
        "async def handle():\n"
        "    async for e in runner.run_async(user_id='u', session_id='s'):\n"
        "        pass\n"
    )
    assert find_sync_runner_calls(source) == []


def test_attribute_chain_runner_is_flagged() -> None:
    source = "def handle():\n    return self.runner.run(user_id='u')\n"
    assert find_sync_runner_calls(source) == [2]


def test_case_insensitive_runner_names() -> None:
    source = (
        "def a():\n"
        "    Agent_Runner.run(user_id='u')\n"
        "def b():\n"
        "    my_runner.run(user_id='u')\n"
    )
    assert find_sync_runner_calls(source) == [2, 4]


def test_factory_call_runner_is_flagged() -> None:
    source = "def a():\n    get_runner().run(user_id='u')\n"
    assert find_sync_runner_calls(source) == [2]


def test_non_runner_receiver_not_flagged() -> None:
    source = "def a():\n    service.run(user_id='u')\ndef b():\n    run(user_id='u')\n"
    assert find_sync_runner_calls(source) == []


def test_multiple_hits_sorted() -> None:
    source = (
        "def a():\n"
        "    runner.run(user_id='u')\n"
        "def b():\n"
        "    self.runner.run(user_id='u')\n"
        "def c():\n"
        "    runner.run_async(user_id='u')\n"
    )
    assert find_sync_runner_calls(source) == [2, 4]


def test_empty_source() -> None:
    assert find_sync_runner_calls("") == []


def test_guard_rejects_hand_rolled_sync_runner() -> None:
    # The adoption-contract shape: a hand-rolled agent app that calls the sync
    # runner directly must fail the one-line guard test.
    hand_rolled = (
        "from google.adk.runners import Runner\n"
        "\n"
        "runner = Runner(agent=agent, app_name='app')\n"
        "\n"
        "def handle(msg):\n"
        "    for event in runner.run(user_id='u', session_id='s', new_message=msg):\n"
        "        yield event\n"
    )
    assert find_sync_runner_calls(hand_rolled) != []


def test_guard_passes_adopted_agent() -> None:
    # An agent that adopts the foundation (run_agent only) passes the guard.
    adopted = (
        "from galaxy_agent_tracing import run_agent\n"
        "\n"
        "async def handle(handle_, request, runner, msg):\n"
        "    async for event in run_agent(handle_, request, runner, msg):\n"
        "        yield event\n"
    )
    assert find_sync_runner_calls(adopted) == []
