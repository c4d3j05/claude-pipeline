"""Several pipeline nodes on one Vikunja queue (openspec change pipeline-nodes)."""

from __future__ import annotations

import pytest

from dispatcher import config as cfgmod
from dispatcher import nodes

from .test_gaps import _cfg


def _c(cid, text, html=True):
    return {"id": cid, "comment": f"<p>{text}</p>" if html else text}


# --- helpers -----------------------------------------------------------------------------------
def test_node_of_reads_the_field_from_html_or_plain_text():
    assert nodes.node_of("<p>dispatched: node=vm2 session=pending pid=1</p>") == "vm2"
    assert nodes.node_of("release-owner: node=a-b.c") == "a-b.c"
    assert nodes.node_of(_c(1, "release-owner: node=vm1")) == "vm1"
    assert nodes.node_of("<p>dispatched: session=pending pid=1</p>") is None
    assert nodes.node_of("") is None


def test_earliest_is_the_lowest_id_with_the_prefix():
    cs = [_c(9, "dispatched: node=b"), _c(4, "just a note"), _c(5, "dispatched: node=a"),
          _c(7, "release-owner: node=c")]
    assert nodes.earliest(cs, nodes.DISPATCHED)["id"] == 5
    assert nodes.earliest(cs, nodes.OWNER)["id"] == 7
    assert nodes.earliest([_c(1, "hello")], nodes.DISPATCHED) is None


def test_win_and_lose():
    cs = [_c(8, "dispatched: node=b"), _c(3, "dispatched: node=a")]
    assert nodes.win(cs, nodes.DISPATCHED, "a")
    assert not nodes.win(cs, nodes.DISPATCHED, "b")
    assert not nodes.win([], nodes.DISPATCHED, "a")


def test_line_formats():
    assert nodes.claim_line("vm1", "task-7-x", 42) == (
        "dispatched: node=vm1 session=pending pid=42 workspace=task-7-x")
    assert nodes.owner_line("vm1") == "release-owner: node=vm1"


# --- config ------------------------------------------------------------------------------------
def test_config_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(cfgmod.socket, "gethostname", lambda: "box")
    cfg = _cfg(tmp_path)
    assert (cfg.pipeline_node, cfg.pipeline_role, cfg.dashboard_nodes) == ("box", "coordinator", ())


def test_config_node_role_and_dashboard_nodes(tmp_path):
    cfg = _cfg(tmp_path, PIPELINE_NODE="vm2", PIPELINE_ROLE="Worker",
               DASHBOARD_NODES="vm2=http://10.0.0.2:8090/, vm3 = http://h:1 ,bad,=x")
    assert cfg.pipeline_node == "vm2" and cfg.pipeline_role == "worker"
    assert cfg.dashboard_nodes == (("vm2", "http://10.0.0.2:8090"), ("vm3", "http://h:1"))


def test_config_rejects_an_unknown_role(tmp_path):
    with pytest.raises(cfgmod.ConfigError):
        _cfg(tmp_path, PIPELINE_ROLE="boss")


def test_node_settings_are_not_hot(tmp_path):
    cfg = _cfg(tmp_path, PIPELINE_NODE="vm1")
    (tmp_path / ".env").write_text((tmp_path / ".env").read_text() + "\nPIPELINE_NODE=other\n")
    assert cfgmod.hot_reload(cfg, str(tmp_path / ".env")).pipeline_node == "vm1"
