"""Lot 21 : lecture de la sortie de `opencode debug config` par la sonde de permissions."""
from opencode_pipeline.agent_permissions import extract_json

COMPLETE = (
    '{\n  "$schema": "https://opencode.ai/config.json",\n  "agent": {\n    "build": {\n'
    '      "permission": {"bash": "allow"},\n      "tools": {"bash": true}\n    }\n  },\n'
    '  "permission": {"bash": {"*": "allow", "git push*": "deny"}},\n'
    '  "instructions": ["/app/opencode_pipeline/agent_rules.md"]\n}\n'
)
TRUNCATED = COMPLETE[: COMPLETE.index('  "permission": {"bash": {"*"')]


def test_config_complete_lue_au_premier_niveau():
    cfg = extract_json(COMPLETE)
    assert cfg is not None
    assert cfg["permission"]["bash"]["git push*"] == "deny"
    assert "agent_rules.md" in cfg["instructions"][0]


def test_sortie_tronquee_ne_renvoie_pas_un_agent_imbrique():
    assert extract_json(TRUNCATED) is None


def test_lignes_de_log_avant_la_config():
    cfg = extract_json("INFO loading\n" + COMPLETE)
    assert cfg is not None and cfg["permission"]["bash"]["*"] == "allow"


def test_json_en_ligne_toujours_accepte():
    assert extract_json('config: {"permission": {"bash": "deny"}}') == {"permission": {"bash": "deny"}}
