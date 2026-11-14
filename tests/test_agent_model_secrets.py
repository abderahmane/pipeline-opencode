"""Filtrage des secrets de modele pour les commandes de depot non fiables."""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from opencode_pipeline import agent_server


@pytest.mark.parametrize("command", ["npm", "node", "npx", "mvn", "flutter", "dart", "trivy"])
def test_build_command_has_no_provider_secret(command):
    base = {"PATH": "/usr/bin:/bin", "HOME": "/home/node", "CI": "1",
            "OPENAI_API_KEY": "fake-openai", "ANTHROPIC_API_KEY": "fake-anthropic",
            "OMNIROUTE_API_KEY": "fake-omni", "HF_TOKEN": "fake-hf",
            "OPENCODE_CONFIG_CONTENT": "fake-config"}
    request = {"DEEPSEEK_API_KEY": "fake-deepseek", "NODE_AUTH_TOKEN": "fake-npm",
               "TASK_E2E_BASE_URL": "http://localhost:3000"}
    env = agent_server.child_environment(base, request, command)
    assert env["PATH"] == base["PATH"] and env["HOME"] == base["HOME"]
    assert env["CI"] == "1" and env["TASK_E2E_BASE_URL"] == "http://localhost:3000"
    assert not any("fake-" in value for value in env.values())
    assert not any(k.endswith("API_KEY") or k.endswith("TOKEN") for k in env)


def test_opencode_keeps_model_keys():
    env = agent_server.child_environment({"OPENAI_API_KEY": "fake-openai"},
                                         {"OMNIROUTE_API_KEY": "fake-omni"}, "opencode")
    assert env == {"OPENAI_API_KEY": "fake-openai", "OMNIROUTE_API_KEY": "fake-omni"}


def test_child_process_environment_contains_no_api_key(tmp_path):
    env = agent_server.child_environment({"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
                                          "OPENAI_API_KEY": "fake-openai"}, {}, "node")
    result = subprocess.run([sys.executable, "-c", "import os,json;print(json.dumps(dict(os.environ)))"],
                            env=env, capture_output=True, text=True, check=True)
    assert "OPENAI_API_KEY" not in json.loads(result.stdout)


def test_agent_refuses_without_proc_protection(monkeypatch):
    monkeypatch.setattr(agent_server, "deny_proc_inspection", lambda: False)
    with pytest.raises(SystemExit, match="protection /proc"):
        agent_server.main({"AGENT_RUNNER_TOKEN": "x" * 40})
