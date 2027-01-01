"""Each Lambda builds its real parts from environment variables. Building them calls no AWS API,
so this catches a wrong name or missing setting without an account."""

import pytest

from gmap.entrypoints.agent import agent_run
from gmap.entrypoints.api import cancel_run, chats, files, memory, model_key, start_run
from gmap.entrypoints.queue import clean_up_run

MODULES = (agent_run, cancel_run, chats, clean_up_run, files, memory, model_key, start_run)
ENVIRONMENT = {
    "AWS_DEFAULT_REGION": "ap-southeast-2",
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "TABLE_NAME": "gmap-test",
    "KMS_KEY_ID": "key-id",
    "AGENT_FUNCTION": "gmap-test-agent",
    "DEEPSEEK_MODEL": "deepseek-flash",
    "FILES_BUCKET": "gmap-test-files",
}


@pytest.fixture
def aws_settings(monkeypatch):
    for name, value in ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    for module in MODULES:
        module.deps.cache_clear()
    yield
    for module in MODULES:
        module.deps.cache_clear()


def test_every_function_builds_from_the_settings_terraform_gives_it(aws_settings):
    assert agent_run.deps().policy.compact_at == 600_000
    assert agent_run.deps().model_for("u1") is not None
    toolbox = agent_run.deps().toolbox
    assert toolbox is not None
    assert [spec["name"] for spec in toolbox.specs] == [
        "get_current_time",
        "create_excel",
        "list_files",
        "read_excel",
        "edit_excel",
    ]
    assert toolbox.store is agent_run.deps().chats
    assert chats.deps().chats is not None
    assert memory.deps().chats is not None
    assert cancel_run.deps().chats is not None
    assert clean_up_run.deps().chats is not None
    assert files.deps().files is not None
    assert model_key.deps().vault is not None
    assert start_run.deps().has_key is not None
    assert start_run.deps().launch is not None


def test_a_missing_setting_fails_at_start_up_naming_it(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-southeast-2")
    monkeypatch.delenv("TABLE_NAME", raising=False)
    chats.deps.cache_clear()
    with pytest.raises(KeyError, match="TABLE_NAME"):
        chats.deps()
    chats.deps.cache_clear()


def test_the_model_for_a_user_does_not_hold_a_key_until_it_is_used(aws_settings):
    model = agent_run.deps().model_for("u1")
    assert "key" not in vars(model).get("_model", "")  # only the loader and the model name
    assert set(vars(model)) == {"_load_key", "_model"}
