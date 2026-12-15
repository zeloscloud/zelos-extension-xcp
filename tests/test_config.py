"""Config: the schema, its defaults and what auto_config returns."""

import json
import tomllib
from importlib.resources import files
from pathlib import Path

import jsonschema
import pytest
import zelos_sdk
from zelos_sdk.actions import ActionsRegistry
from zelos_sdk.extensions import load_config

from zelos_extension_xcp.actions import auto_config
from zelos_extension_xcp.cli.app import (
    ADVANCED_DEFAULTS,
    _create_connections,
    resolve_advanced,
    run_app_mode,
)
from zelos_extension_xcp.constants import CAN_INTERFACES, INTERFACES

SCHEMA = json.loads((Path(__file__).parent.parent / "config.schema.json").read_text())


def test_resolve_advanced():
    assert resolve_advanced({}) == ADVANCED_DEFAULTS
    assert resolve_advanced({"advanced": {"prefix": ""}})["prefix"] == ""
    assert resolve_advanced({"advanced": {"retries": 3}})["retries"] == 3


def test_schema_defaults_match_advanced_defaults():
    advanced = SCHEMA["properties"]["advanced"]["properties"]
    assert {k: v.get("default") for k, v in advanced.items()} == ADVANCED_DEFAULTS


def test_saved_settings_off_the_schema_stop_with_one_line(tmp_path, monkeypatch, caplog):
    saved = tmp_path / "config.json"
    saved.write_text(json.dumps({"ecus": [{"interface": "Demo"}], "advanced": {"retries": "x"}}))
    monkeypatch.setenv("ZELOS_CONFIG_PATH", str(saved))
    monkeypatch.chdir(Path(__file__).parent.parent)
    with pytest.raises(SystemExit) as exc:
        run_app_mode(demo=False, file=None)
    assert exc.value.code == 1
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [
        "Invalid configuration: advanced.retries: 'x' is not of type 'integer'"
    ]


def test_saved_socketcan_fields_the_form_omits_still_load(tmp_path, monkeypatch):
    """A SocketCAN ECU saved with Advanced Configuration and a CAN-FD data bitrate, which its
    form does not show, passes the agent's check as saved and keeps them in its bus settings."""
    ecu = {
        "interface": "SocketCAN",
        "channel": "can0",
        "fd_mode": True,
        "data_bitrate": 2000000,
        "config_json": '{"sjw": 1}',
        "a2l_file": "ecu.a2l",
        "measurements": [{"event": "default", "signals": ["nEngine"]}],
    }
    jsonschema.Draft7Validator(SCHEMA).validate({"ecus": [ecu]})
    saved = tmp_path / "config.json"
    saved.write_text(json.dumps({"ecus": [ecu]}))
    monkeypatch.setenv("ZELOS_CONFIG_PATH", str(saved))
    monkeypatch.chdir(Path(__file__).parent.parent)
    config = load_config()
    (connection,) = _create_connections(config, resolve_advanced(config))
    assert str(connection.interface) == "zelos-socketcan"
    kept = ("channel", "fd_mode", "data_bitrate", "config_json")
    assert {k: connection.link[k] for k in kept} == {k: ecu[k] for k in kept}


def test_auto_config_validates():
    jsonschema.Draft7Validator.check_schema(SCHEMA)
    result = auto_config()
    assert result["status"] == "success"
    jsonschema.validate(result["config"], SCHEMA)


def test_auto_config_fills_ecus_without_measurements():
    kept = {"interface": "Demo", "measurements": [{"event": "default", "signals": ["bms.soc"]}]}
    form = {"ecus": [{"interface": "Demo", "name": "d"}, kept], "advanced": {"max_bus_load": 10}}
    result = auto_config(form)
    filled, same = result["config"]["ecus"]
    assert same == kept
    (group,) = filled["measurements"]
    assert group["event"] == "default"
    assert group["signals"][:3] == ["inv.state", "inv.dc.flow", "inv.status_word"]  # 10ms first
    assert result["message"] == (
        "Added 14 measurements to ECU 'd' (Default group); 21 left out to stay under 10% bus "
        "load. Review, then Save."
    )
    jsonschema.validate(result["config"], SCHEMA)


def _branches(one_of):
    return {i: b["properties"] for b in one_of for i in b["properties"]["interface"]["enum"]}


def test_can_fields_match_zelos_can():
    shipped = files("zelos_can.bus").joinpath("interfaces.schema.json").read_text()
    theirs = _branches(json.loads(shipped))
    ecus = SCHEMA["properties"]["ecus"]["items"]
    ours = _branches(ecus["dependencies"]["interface"]["oneOf"])
    # Ours: the CAN extension may not be installed.
    pickers = (
        {"action": "XCP/list_interfaces"},
        {"action": "XCP/list_rp1210_adapters"},
        {"action": "XCP/list_j2534_devices"},
    )
    for label in (k for k, v in INTERFACES.items() if v in CAN_INTERFACES):
        # The fields XCP offers; zelos-can's CAN-node fields (e.g. J1939 claim) are not XCP's.
        for field in ours[label].keys() & theirs[label].keys():
            mine, spec = dict(ours[label][field]), dict(theirs[label][field])
            # Ours: XCP's auto-configure does not discover Vector devices.
            if "description" in spec:
                spec["description"] = spec["description"].split(" Auto-configure")[0]
            if mine.get("ui:options") in pickers:
                mine["ui:options"] = spec["ui:options"]
            assert mine == spec, f"{label}.{field} drifted"


def test_each_label_resolves_to_its_interface():
    from zelos_extension_xcp.cli.app import _interface

    expect = {
        "SocketCAN": "zelos-socketcan",
        "SocketCAN over SSH": "zelos-ssh-socketcan",
        "PCAN": "pcan",
        "Kvaser": "kvaser",
        "Vector": "vector",
        "slcan (serial)": "slcan",
        "Other (python-can)": "other",
        "XCP on UDP": "udp",
        "XCP on TCP": "tcp",
        "Demo": "demo",
    }
    assert {label: str(_interface("ecu", {"interface": label})) for label in expect} == expect


def test_every_interface_label_resolves():
    assert set(SCHEMA["properties"]["ecus"]["items"]["properties"]["interface"]["enum"]) == set(
        INTERFACES
    )


def test_list_interfaces_answers_the_picker(monkeypatch):
    from zelos_extension_xcp import actions

    monkeypatch.setattr(actions.discovery, "list_interfaces", lambda: [{"value": "can0"}])
    assert actions.list_interfaces() == {"status": "success", "choices": [{"value": "can0"}]}


OLDER_APP = {
    "status": "success",
    "choices": [],
    "message": "Update the Zelos App to list A2L names.",
}


def picker(name: str) -> dict:
    """An A2L picker called by name with no parameters, as an app without the form hand-off."""
    from zelos_extension_xcp import actions

    registry = ActionsRegistry()
    actions.register_actions(registry)
    return registry.execute(name, {}).value


def test_list_a2l_measurements_answers_the_signal_picker(tmp_path, monkeypatch):
    from zelos_extension_xcp import actions

    demo = {"ecus": [{"interface": "XCP on UDP"}, {"interface": "Demo", "a2l_file": "/ignored"}]}
    result = actions.list_a2l_measurements(demo, ["ecus", 1, "measurements", 0, "signals", 0])
    assert result["status"] == "success" and "message" not in result
    assert result["choices"][0] == {"value": "inv.state", "detail": "10ms"}

    # Older app (no config/path), no A2L set, unreadable A2L.
    assert picker("list_a2l_measurements") == OLDER_APP
    assert "A2L File" in actions.list_a2l_measurements(demo, ["ecus", 0])["message"]
    missing = {"ecus": [{"interface": "XCP on UDP", "a2l_file": str(tmp_path / "nope.a2l")}]}
    assert actions.list_a2l_measurements(missing, ["ecus", 0])["status"] == "error"

    monkeypatch.setattr(actions, "MAX_CHOICES", 2)
    capped = actions.list_a2l_measurements(demo, ["ecus", 1])
    assert len(capped["choices"]) == 2 and "first 2 of" in capped["message"]


def test_event_branches_validate():
    validate = jsonschema.Draft7Validator(SCHEMA).validate  # the app's draft: has `dependencies`
    ecu = {"interface": "Demo"}
    ok = [
        {"event": "default", "signals": ["a"]},
        {"event": "poll", "rate_ms": 20, "signals": ["a"]},
        {"event": "a2l", "a2l_event": "10ms", "signals": ["a"]},
    ]
    validate({"ecus": [{**ecu, "measurements": ok}]})
    for bad in ({"event": "a2l"}, {"event": "10ms"}):  # no A2L Event; an event name as the kind
        with pytest.raises(jsonschema.ValidationError):
            validate({"ecus": [{**ecu, "measurements": [bad]}]})


def test_list_a2l_events_answers_the_event_picker():
    from zelos_extension_xcp import actions

    demo = {"ecus": [{"interface": "XCP on UDP"}, {"interface": "Demo"}]}
    assert actions.list_a2l_events(demo, ["ecus", 1, "measurements", 0, "a2l_event"]) == {
        "status": "success",
        "choices": [{"value": "10ms", "detail": "10 ms"}, {"value": "100ms", "detail": "100 ms"}],
    }
    assert picker("list_a2l_events") == OLDER_APP
    assert "A2L File" in actions.list_a2l_events(demo, ["ecus", 0])["message"]


def test_actions_register_under_the_manifest_name(tmp_path, monkeypatch):
    names: list[str | None] = []

    def init(name: str | None = None, **_kwargs) -> None:
        names.append(name)
        raise SystemExit(0)

    monkeypatch.setattr(zelos_sdk, "init", init)
    monkeypatch.setattr(zelos_sdk, "init_global_source", lambda _name: None)
    monkeypatch.setattr(zelos_sdk, "actions_registry", ActionsRegistry())
    saved = tmp_path / "config.json"
    saved.write_text(json.dumps({"ecus": [{"interface": "Demo"}]}))
    monkeypatch.setenv("ZELOS_CONFIG_PATH", str(saved))
    monkeypatch.chdir(Path(__file__).parent.parent)
    with pytest.raises(SystemExit):
        run_app_mode(demo=False, file=None)
    manifest = tomllib.loads((Path(__file__).parent.parent / "extension.toml").read_text())
    assert names == [manifest["name"]]
