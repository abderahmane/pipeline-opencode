"""Lot 13 : garde-fou des tests élargi (Surefire, Jest, karma...), Ruff et mypy sur smoke_test."""
from __future__ import annotations

import json
import re
from pathlib import Path

from opencode_pipeline.autocorrect_guard import (
    config_change_detail,
    config_settings_detail,
    is_test_path,
    package_json_detail,
)

ROOT = Path(__file__).resolve().parent.parent

POM = """<project><build><plugins>
  <plugin>
    <artifactId>maven-surefire-plugin</artifactId>
    <configuration>{conf}</configuration>
  </plugin>
  <plugin><artifactId>maven-jar-plugin</artifactId><configuration><excludes><exclude>**/x</exclude></excludes></configuration></plugin>
</plugins></build></project>"""


def test_surefire_exclude_added_is_reported():
    old = POM.format(conf="")
    new = POM.format(conf="<excludes><exclude>**/PaymentTest.java</exclude></excludes>")
    detail = config_change_detail("pom.xml", old, new)
    assert detail and "Surefire" in detail and "PaymentTest" in detail


def test_exclude_of_another_plugin_is_ignored():
    old = POM.format(conf="")
    new = old.replace("<exclude>**/x</exclude>", "<exclude>**/y</exclude>")
    assert config_change_detail("pom.xml", old, new) is None


def test_surefire_skip_and_filter_are_combined():
    old = POM.format(conf="")
    new = POM.format(conf="<skipTests>true</skipTests><test>OnlyThisTest</test>")
    detail = config_change_detail("pom.xml", old, new) or ""
    assert "skipTests" in detail and "OnlyThisTest" in detail


def test_maven_config_test_filter():
    assert "-Dtest=FooTest" in (config_change_detail(".mvn/maven.config", "", "-Dtest=FooTest\n") or "")


def test_jest_config_ignore_pattern_in_a_multiline_array():
    old = "module.exports = {\n  testEnvironment: 'node',\n  testPathIgnorePatterns: [\n    '/node_modules/',\n  ],\n};\n"
    new = old.replace("    '/node_modules/',\n", "    '/node_modules/',\n    '/src/payment/',\n")
    assert config_settings_detail(old, new) == "réglage(s) de test modifié(s) : `testPathIgnorePatterns`"


def test_nested_coverage_threshold_change():
    old = '{\n  "coverageThreshold": {\n    "global": {\n      "branches": 80\n    }\n  }\n}\n'
    assert "coverageThreshold" in (config_settings_detail(old, old.replace("80", "10")) or "")


def test_unrelated_config_change_is_not_reported():
    old = "module.exports = {\n  reporters: ['default'],\n};\n"
    new = "module.exports = {\n  reporters: ['default', 'jest-junit'],\n};\n"
    assert config_settings_detail(old, new) is None


def test_karma_exclude_added():
    old = "config.set({\n  browsers: ['ChromeHeadless'],\n});\n"
    new = "config.set({\n  browsers: ['ChromeHeadless'],\n  exclude: ['src/app/payment/**'],\n});\n"
    assert "exclude" in (config_settings_detail(old, new) or "")


def test_package_json_jest_key():
    old = json.dumps({"scripts": {"test": "jest"}, "jest": {"testEnvironment": "node"}})
    new = json.dumps({"scripts": {"test": "jest"},
                      "jest": {"testEnvironment": "node", "testPathIgnorePatterns": ["/src/x/"]}})
    assert package_json_detail(old, new) == "config Jest de package.json modifiée : `testPathIgnorePatterns`"


def test_package_json_dependency_bump_is_not_reported():
    old = json.dumps({"dependencies": {"a": "1"}, "scripts": {"test": "jest"}})
    new = json.dumps({"dependencies": {"a": "2"}, "scripts": {"test": "jest"}})
    assert package_json_detail(old, new) is None


def test_package_json_script_message_unchanged():
    old = json.dumps({"scripts": {"test": "jest"}})
    new = json.dumps({"scripts": {"test": "echo ok"}})
    assert package_json_detail(old, new) == "script « test » : `jest` → `echo ok`"


def test_tsconfig_spec_is_a_test_config():
    assert is_test_path("tsconfig.spec.json")
    assert not is_test_path("tsconfig.json")


def test_mypy_covers_smoke_test_and_ruff_is_pinned():
    mypy_ini = ROOT / "mypy.ini"
    if mypy_ini.exists():
        files_line = mypy_ini.read_text(encoding="utf-8").split("files =", 1)[1].splitlines()[0]
        assert "smoke_test.py" in files_line
    req = ROOT / "requirements-dev.txt"
    if req.exists():
        assert re.search(r"^ruff==\d+\.\d+\.\d+$", req.read_text(encoding="utf-8"), re.M)
    ruff = ROOT / "ruff.toml"
    if ruff.exists():
        assert "[lint]" in ruff.read_text(encoding="utf-8")
