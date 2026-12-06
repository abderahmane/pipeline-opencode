"""Q0-only Pytest observer. Never used in the V1 runtime."""
from __future__ import annotations

import json
import os
from pathlib import Path

from _pytest.junitxml import bin_xml_escape, mangle_test_address
from _pytest.subtests import SubtestReport

# Capture the real OS function before a test can monkeypatch the shared os module.
_GETPID = os.getpid


def pytest_addoption(parser):
    parser.addoption('--v2-events', default=None, help='Q0 event evidence file')


def pytest_configure(config):
    path = config.getoption('--v2-events')
    if path:
        config.pluginmanager.register(Observer(Path(path)), 'v2-event-observer')


class Observer:
    def __init__(self, path: Path):
        self.path = path
        self.pid = _GETPID()
        self.collection = []
        self.events = []
        self.collection_finished = False
        self.deselected = 0
        self.collection_errors = 0

    def pytest_deselected(self, items):
        self.deselected += len(items)

    def pytest_collectreport(self, report):
        self.collection_errors += int(report.failed)

    def pytest_collection_finish(self, session):
        self.collection_finished = True
        for item in session.items:
            names = mangle_test_address(item.nodeid)
            self.collection.append([item.nodeid, '.'.join(names[:-1]), bin_xml_escape(names[-1])])

    def pytest_runtest_logreport(self, report):
        if _GETPID() == self.pid:
            phase = "subtest" if isinstance(report, SubtestReport) else report.when
            self.events.append([report.nodeid, phase, report.outcome])

    def pytest_sessionfinish(self, session, exitstatus):
        if _GETPID() != self.pid:
            return
        with self.path.open('x', encoding='utf-8') as stream:
            json.dump({'schema': 'v2-pytest-events/2', 'exit': int(exitstatus),
                       'collection_finished': self.collection_finished,
                       'collection_errors': self.collection_errors, 'deselected': self.deselected,
                       'collection': self.collection, 'events': self.events}, stream)
