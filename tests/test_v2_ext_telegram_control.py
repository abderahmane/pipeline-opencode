import unittest
from dataclasses import replace

from scripts import v2_ext_telegram_control as c


class Backend:
    def __init__(self):
        self.state = c.Snapshot("idle", 0)
        self.calls = []
        self.reject = False

    def snapshot(self):
        return self.state

    def request(self, action, expected_revision, request_id):
        self.calls.append((action, expected_revision, request_id))
        if self.reject or expected_revision != self.state.revision:
            return False
        self.state = c.Snapshot(
            c.TRANSITIONS[action][self.state.state], expected_revision + 1
        )
        return True


class Tests(unittest.TestCase):
    def setUp(self):
        self.backend = Backend()
        self.cfg = c.Config(
            enabled=True,
            operator_id=123,
            allowed_actions=("start", "pause", "resume", "stop"),
            notifications=True,
        )
        self.ctrl = c.Controller(self.cfg, self.backend, started=100)
        self.ident = 0

    def msg(self, command, now=100, **extra):
        self.ident += 1
        m = {
            "from": {"id": 123, "is_bot": False},
            "chat": {"id": 123, "type": "private"},
            "date": now,
            "text": command,
        }
        m.update(extra)
        return {"update_id": self.ident, "message": m}

    def send(self, command, now=100, **extra):
        return self.ctrl.handle(self.msg(command, now, **extra), now=now)

    def challenge(self, command, now=100):
        return self.send(command, now).split()[-1]

    def confirm(self, code, now=100):
        return self.send("/confirmer " + code, now)

    def test_disabled(self):
        self.ctrl = c.Controller(c.Config(), self.backend, started=100)
        self.assertIsNone(self.send("/statut"))
        self.assertIsNone(self.ctrl.notification())
        self.assertFalse(self.backend.calls)

    def test_config_validation(self):
        for kwargs in (
            {"enabled": True},
            {"operator_id": True},
            {"confirmation_seconds": 0},
            {"allowed_actions": ("shell",)},
            {"allowed_actions": ("start", "start")},
            {"max_message_age": -1},
            {"notifications": 1},
            {"poll_timeout": 31},
            {"batch_size": 101},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                c.Config(**kwargs)

    def test_status(self):
        self.assertIn("idle", self.send("/statut"))
        self.assertFalse(self.backend.calls)

    def test_full_lifecycle(self):
        for command, state in [
            ("/lancer", "running"),
            ("/pause", "paused"),
            ("/reprendre", "running"),
            ("/arreter", "stopped"),
        ]:
            code = self.challenge(command)
            self.assertIn("enregistrée", self.confirm(code))
            self.assertEqual(self.backend.state.state, state)
        self.assertEqual(len(self.backend.calls), 4)
        self.assertEqual(len({x[2] for x in self.backend.calls}), 4)

    def test_disabled_actions(self):
        self.ctrl = c.Controller(
            replace(self.cfg, allowed_actions=("pause",)), self.backend, started=100
        )
        self.assertIn("indisponible", self.send("/lancer"))
        self.assertFalse(self.backend.calls)

    def test_invalid_transition(self):
        self.assertIn("indisponible", self.send("/pause"))
        self.assertFalse(self.backend.calls)

    def test_no_action_before_confirm(self):
        self.challenge("/lancer")
        self.assertFalse(self.backend.calls)

    def test_wrong_code_consumes(self):
        code = self.challenge("/lancer")
        self.assertIn("invalide", self.confirm("0" * 32))
        self.assertIn("invalide", self.confirm(code))
        self.assertFalse(self.backend.calls)

    def test_replay(self):
        code = self.challenge("/lancer")
        update = self.msg("/confirmer " + code)
        self.ctrl.handle(update, now=100)
        self.assertIsNone(self.ctrl.handle(update, now=100))
        self.assertIn("invalide", self.confirm(code))
        self.assertEqual(len(self.backend.calls), 1)

    def test_expiration_config(self):
        self.ctrl = c.Controller(
            replace(self.cfg, confirmation_seconds=3), self.backend, started=100
        )
        code = self.challenge("/lancer")
        self.assertIn("expirée", self.confirm(code, 103))
        self.assertFalse(self.backend.calls)

    def test_stale_revision(self):
        code = self.challenge("/lancer")
        self.backend.state = c.Snapshot("idle", 1)
        self.assertIn("modifié", self.confirm(code))
        self.assertFalse(self.backend.calls)

    def test_cancel(self):
        code = self.challenge("/lancer")
        self.send("/annuler")
        self.assertIn("invalide", self.confirm(code))
        self.assertFalse(self.backend.calls)

    def test_restart(self):
        code = self.challenge("/lancer")
        old = self.msg("/confirmer " + code)
        self.ctrl = c.Controller(self.cfg, self.backend, started=101)
        self.assertIsNone(self.ctrl.handle(old, now=101))
        self.assertIn("invalide", self.confirm(code, 101))
        self.assertFalse(self.backend.calls)

    def test_unauthorized(self):
        for extra in (
            {"from": {"id": 456, "is_bot": False}},
            {"chat": {"id": 123, "type": "group"}},
            {"from": {"id": 123, "is_bot": True}},
            {"forward_origin": {}},
            {"via_bot": {}},
            {"sender_chat": {}},
            {"is_automatic_forward": True},
            {"date": 99},
            {"date": 106},
        ):
            self.assertIsNone(self.send("/lancer", **extra))
        self.assertFalse(self.backend.calls)

    def test_reject_arbitrary_commands(self):
        self.assertIn("/aide", self.send("/lancer rm -rf /"))
        self.assertFalse(self.backend.calls)

    def test_backend_failure_redacted(self):
        code = self.challenge("/lancer")

        def fail(*args):
            raise RuntimeError("secret token")

        self.backend.request = fail
        result = self.confirm(code)
        self.assertNotIn("secret", result)
        self.assertIn("incertain", result)
        self.assertIn("invalide", self.confirm(code))

    def test_backend_refusal(self):
        code = self.challenge("/lancer")
        self.backend.reject = True
        self.assertIn("non confirmée", self.confirm(code))

    def test_notification_changes(self):
        self.assertIsNone(self.ctrl.notification())
        self.backend.state = c.Snapshot("running", 1)
        self.assertIn("running", self.ctrl.notification())
        self.assertIsNone(self.ctrl.notification())

    def test_notifications_disabled(self):
        self.ctrl = c.Controller(
            replace(self.cfg, notifications=False), self.backend, started=100
        )
        self.backend.state = c.Snapshot("running", 1)
        self.assertIsNone(self.ctrl.notification())

    def test_notification_retry(self):
        self.ctrl.notification()
        self.backend.state = c.Snapshot("running", 1)

        class API:
            def call(self, method, params):
                if method == "getUpdates":
                    return []
                raise RuntimeError("failure")

        with self.assertRaises(RuntimeError):
            c.poll_once(API(), self.ctrl, None, clock=lambda: 100)
        self.assertIn("running", self.ctrl.notification())

    def test_poll_config(self):
        calls = []

        class API:
            def call(_, method, params):
                calls.append((method, params))
                return (
                    [self.msg("/statut")]
                    if method == "getUpdates"
                    else {"message_id": 1}
                )

        self.ctrl = c.Controller(
            replace(self.cfg, poll_timeout=3, batch_size=5), self.backend, started=100
        )
        self.assertEqual(c.poll_once(API(), self.ctrl, None, clock=lambda: 100), 2)
        self.assertEqual(calls[0][1]["timeout"], 3)
        self.assertEqual(calls[0][1]["limit"], 5)
        self.assertTrue(calls[1][1]["protect_content"])

    def test_disabled_no_network(self):
        self.ctrl = c.Controller(c.Config(), self.backend, started=100)
        self.assertEqual(c.poll_once(None, self.ctrl, 4), 4)

    def test_invalid_snapshot(self):
        self.backend.state = c.Snapshot("unknown", 0)
        self.assertIn("indisponible", self.send("/statut"))

    def test_poll_malformed(self):
        class API:
            def call(self, *args):
                return [{"update_id": True}]

        with self.assertRaises(c.TransportError):
            c.poll_once(API(), self.ctrl, None)

    def test_same_state_new_revision_no_notification(self):
        self.ctrl.notification()
        self.backend.state = c.Snapshot("idle", 1)
        self.assertIsNone(self.ctrl.notification())

    def test_config_mapping(self):
        cfg = c.config_from_mapping(
            {"enabled": True, "operator_id": 123, "allowed_actions": ["stop"]}
        )
        self.assertEqual(cfg.allowed_actions, ("stop",))
        for raw in (
            {"unknown": True},
            {"allowed_actions": "stop"},
            {"notification_states": [{}]},
        ):
            with self.assertRaises(ValueError):
                c.config_from_mapping(raw)

    def test_notification_filter(self):
        self.ctrl = c.Controller(
            replace(self.cfg, notification_states=("failed",)),
            self.backend,
            started=100,
        )
        self.ctrl.notification()
        self.backend.state = c.Snapshot("running", 1)
        self.assertIsNone(self.ctrl.notification())
        self.backend.state = c.Snapshot("failed", 2)
        self.assertIn("failed", self.ctrl.notification())

    def test_send_failure_not_acknowledged(self):
        self.ctrl.notification()
        self.backend.state = c.Snapshot("running", 1)

        class API:
            def call(self, method, params):
                return [] if method == "getUpdates" else False

        with self.assertRaises(c.TransportError):
            c.poll_once(API(), self.ctrl, None, clock=lambda: 100)
        self.assertIn("running", self.ctrl.notification())
