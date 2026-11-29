"""The copy of CONFIG_DB into zebra-rs's `sonic` subtree."""
import json
from unittest.mock import patch

from . import swsscommon_test  # noqa: F401
import bgpcfgd.config_db_mirror as mirror_module
from bgpcfgd.config_db_mirror import ConfigDbMirror, document, flatten


CONFIG = {
    "PORT": {"Ethernet0": {"lanes": "1,2,3,4", "mtu": "9100"}},
    "VLAN_MEMBER": {("Vlan100", "Ethernet0"): {"tagging_mode": "untagged"}},
    "INTERFACE": {"Ethernet0": {}, ("Ethernet0", "10.0.0.0/31"): {}},
    "VLAN": {"Vlan100": {"vlanid": "100", "dhcp_servers": ["10.0.0.5", "10.0.0.6"]}},
}


class FakePubSub(object):
    """Answers get_message() from a script: True is a change, False is quiet."""

    def __init__(self, script):
        self.script = list(script)
        self.timeouts = []

    def get_message(self, timeout):
        self.timeouts.append(timeout)
        if not self.script:
            raise StopLoop()
        return {"type": "pmessage"} if self.script.pop(0) else {}


class StopLoop(BaseException):
    """Ends run() from the fake: not an Exception, which changed() takes
    for a lost connection and waits out."""


class Recorder(object):
    """Stands in for zebra-rs: records what it is given and answers."""

    def __init__(self, answers=None):
        self.documents = []
        self.answers = list(answers or [])

    def __call__(self, text):
        self.documents.append(json.loads(text))
        return self.answers.pop(0) if self.answers else (True, "")


def make(config=None, answers=None, script=()):
    state = {"config": config if config is not None else CONFIG}
    zebra = Recorder(answers)
    mirror = ConfigDbMirror(
        read=lambda: flatten(state["config"]),
        apply=zebra,
        pubsub=FakePubSub(script),
    )
    return mirror, zebra, state


def test_a_key_of_several_parts_is_joined():
    tables = flatten(CONFIG)
    assert sorted(tables["INTERFACE"]) == ["Ethernet0", "Ethernet0|10.0.0.0/31"]
    assert tables["VLAN_MEMBER"] == {"Vlan100|Ethernet0": {"tagging_mode": "untagged"}}
    # A leaf-list stays a list: zebra-rs reads either form.
    assert tables["VLAN"]["Vlan100"]["dhcp_servers"] == ["10.0.0.5", "10.0.0.6"]


def test_the_document_is_wrapped_and_stable():
    text = document(flatten(CONFIG))
    assert list(json.loads(text)) == ["CONFIG_DB"]
    assert json.loads(text)["CONFIG_DB"]["PORT"]["Ethernet0"]["mtu"] == "9100"
    reordered = {table: CONFIG[table] for table in reversed(list(CONFIG))}
    assert document(flatten(reordered)) == text


def test_copy_sends_all_of_config_db():
    mirror, zebra, _ = make()
    assert mirror.copy()
    assert zebra.documents == [{"CONFIG_DB": flatten(CONFIG)}]


def test_what_was_sent_is_not_sent_again():
    mirror, zebra, state = make()
    assert mirror.copy()
    assert mirror.copy()
    assert len(zebra.documents) == 1
    state["config"] = dict(CONFIG, VRF={"Vrf-red": {}})
    assert mirror.copy()
    assert len(zebra.documents) == 2
    assert "VRF" in zebra.documents[1]["CONFIG_DB"]


def test_a_refused_copy_is_tried_again():
    mirror, zebra, _ = make(answers=[(False, "rc=3 out='' err='no daemon'"), (True, "")])
    assert not mirror.copy()
    assert not mirror.unsupported
    assert mirror.copy()
    assert len(zebra.documents) == 2


def test_no_sonic_subtree_ends_the_mirror():
    why = "error reply: CONFIG_DB: no SONiC models are loaded (start with `--feature sonic`)"
    mirror, zebra, _ = make(answers=[(False, why)])
    assert not mirror.copy()
    assert mirror.unsupported
    # run() does not try again, and does not wait for changes.
    mirror.run()
    assert len(zebra.documents) == 1
    assert mirror.pubsub.timeouts == []


def test_a_burst_of_changes_is_one_copy():
    # Quiet, then five changes close together, then quiet.
    mirror, zebra, state = make(script=[False, True, True, True, True, True, False])
    with patch.object(mirror_module.time, "sleep"):
        try:
            mirror.run()
        except StopLoop:
            pass
    # One copy at start. The burst changed nothing here, so the second
    # copy found CONFIG_DB as it was sent and sent nothing.
    assert len(zebra.documents) == 1
    # It waited POLL for a change, then QUIET for each of the burst.
    assert mirror.pubsub.timeouts[:2] == [ConfigDbMirror.POLL, ConfigDbMirror.POLL]
    assert mirror.pubsub.timeouts[2:7] == [ConfigDbMirror.QUIET] * 5


def test_a_change_is_copied_once_it_is_quiet():
    mirror, zebra, state = make(script=[True, True, False])

    def change_after_first(text, sent=[]):
        sent.append(text)
        state["config"] = dict(CONFIG, VRF={"Vrf-red": {}})
        return True, ""

    mirror.apply = lambda text: (zebra(text), change_after_first(text))[0]
    try:
        mirror.run()
    except StopLoop:
        pass
    assert len(zebra.documents) == 2
    assert "VRF" not in zebra.documents[0]["CONFIG_DB"]
    assert "VRF" in zebra.documents[1]["CONFIG_DB"]


def test_changes_that_do_not_stop_are_copied_after_max_wait():
    now = [0.0]
    mirror, zebra, _ = make(script=[True] * 1000)
    mirror.clock = lambda: now[0]

    def get_message(timeout):
        now[0] += timeout
        return {"type": "pmessage"}

    mirror.pubsub.get_message = get_message
    mirror.settle()
    assert now[0] == ConfigDbMirror.MAX_WAIT


def test_apply_reads_a_refusal_from_the_output(tmp_path):
    made = []

    def mkstemp(**kwargs):
        path = tmp_path / ("doc%d.json" % len(made))
        made.append(path)
        return mirror_module.os.open(str(path), mirror_module.os.O_WRONLY | mirror_module.os.O_CREAT), str(path)

    refusal = "error reply: CONFIG_DB: no SONiC models are loaded"
    with patch.object(mirror_module.tempfile, "mkstemp", mkstemp), \
         patch.object(mirror_module, "g_debug", False):
        with patch.object(mirror_module, "run_command", return_value=(0, refusal, "")) as run:
            ok, why = mirror_module.apply('{"CONFIG_DB": {}}')
        assert not ok
        assert mirror_module.NO_MODELS in why
        assert run.call_args[0][0][:3] == ["vtyctl", "apply", "-f"]
        # The document is what vtyctl was given, and is kept when refused.
        assert made[0].read_text() == '{"CONFIG_DB": {}}'

        with patch.object(mirror_module, "run_command", return_value=(0, "", "")):
            assert mirror_module.apply("{}") == (True, "")
        assert not made[1].exists()

        with patch.object(mirror_module, "run_command", return_value=(3, "", "refused")):
            ok, why = mirror_module.apply("{}")
        assert not ok and "rc=3" in why
