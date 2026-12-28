"""Offline Telegram command contract. No network or real provider."""
import unittest
from unittest.mock import Mock, patch

from scripts import v2_ext_telegram as telegram


class BotTests(unittest.TestCase):
    def setUp(self):
        self.status = Mock(return_value={
            'synthetic': True, 'production_ready': False,
            'publication_authorized': False, 'checkpoint_sha256': 'a' * 64,
            'passed_launches': 3, 'total_launches': 52,
            'last_status': 'RUNNING', 'pause_requested': False,
            'secret': 'NEVER EXPOSE',
        })
        self.pause = Mock(return_value=True)
        self.bot = telegram.Controller(42, self.status, self.pause, started=1000)

    def update(self, command, *, uid=42, chat=42, kind='private', date=1001, seq=1):
        return {'update_id': seq, 'message': {'from': {'id': uid, 'is_bot': False},
                'chat': {'id': chat, 'type': kind}, 'date': date, 'text': command}}

    def send(self, command, **kwargs):
        return self.bot.handle(self.update(command, **kwargs), now=1002)

    def test_status_redacted(self):
        answer = self.send('/statut')
        self.assertIn('3/52', answer)
        self.assertNotIn('NEVER EXPOSE', answer)
        self.assertNotIn('a' * 64, answer)
        self.pause.assert_not_called()

    def test_unauthorized_group_stale_and_future(self):
        for kwargs in ({'uid': 7}, {'chat': 7}, {'kind': 'group'}, {'date': 999}, {'date': 2000}):
            self.assertIsNone(self.send('/pause', **kwargs))
        self.status.assert_not_called()
        self.pause.assert_not_called()

    def test_unknown_commands_no_dispatch(self):
        for i, command in enumerate(('/run', '/push', '/reprendre', '/pause ; ls', '/live', '/statut@other'), 1):
            self.assertIn('Commandes', self.send(command, seq=i))
        self.status.assert_not_called()
        self.pause.assert_not_called()

    def test_pause_confirm_one_use_and_replay(self):
        code = self.send('/pause').split()[-1]
        self.pause.assert_not_called()
        self.assertIn('enregistrée', self.send('/confirmer ' + code, seq=2))
        self.pause.assert_called_once_with('a' * 64)
        self.assertIsNone(self.send('/confirmer ' + code, seq=2))
        self.assertIn('invalide', self.send('/confirmer ' + code, seq=3))
        self.pause.assert_called_once()

    def test_checkpoint_change_and_expiry(self):
        code = self.send('/pause').split()[-1]
        self.status.return_value['checkpoint_sha256'] = 'b' * 64
        self.assertIn('modifié', self.send('/confirmer ' + code, seq=2))
        self.pause.assert_not_called()
        code = self.send('/pause', seq=3).split()[-1]
        self.assertIn('invalide', self.bot.handle(self.update('/confirmer ' + code, date=1124, seq=4), now=1124))
        self.pause.assert_not_called()

    def test_invalid_scope(self):
        self.status.return_value['production_ready'] = True
        self.assertIn('indisponible', self.send('/statut'))
        self.assertIn('indisponible', self.send('/pause', seq=2))
        self.pause.assert_not_called()

    def test_already_paused_and_terminal(self):
        self.status.return_value['pause_requested'] = True
        self.assertIn('non disponible', self.send('/pause'))
        self.status.return_value['pause_requested'] = False
        self.status.return_value['last_status'] = 'BLOCKED'
        self.assertIn('non disponible', self.send('/pause', seq=2))
        self.pause.assert_not_called()

    def test_failed_pause_is_not_success(self):
        code = self.send('/pause').split()[-1]
        self.pause.return_value = False
        self.assertIn('non confirmée', self.send('/confirmer ' + code, seq=2))

    def test_transport_failure_redacted(self):
        self.status.side_effect = ValueError('secret-token')
        self.assertEqual(self.send('/statut'), 'État indisponible ou non authentifié.')

    def test_poller_ack_and_private_recipient(self):
        api = Mock()
        api.call.return_value = [self.update('/statut', uid=7), self.update('/statut', seq=2)]
        offset = telegram.poll_once(api, self.bot, None, clock=lambda: 1002)
        self.assertEqual(offset, 3)
        self.assertEqual(api.call.call_args_list[1].args[0], 'sendMessage')
        self.assertEqual(api.call.call_args_list[1].args[1]['chat_id'], 42)
        self.assertEqual(api.call.call_count, 2)

    def test_cancel_and_restart_invalidate_challenge(self):
        code = self.send('/pause').split()[-1]
        self.assertIn('annulée', self.send('/annuler', seq=2))
        self.assertIn('invalide', self.send('/confirmer ' + code, seq=3))
        code = self.send('/pause', seq=4).split()[-1]
        fresh = telegram.Controller(42, self.status, self.pause, started=1003)
        self.assertIn('invalide', fresh.handle(self.update('/confirmer ' + code, date=1004, seq=5), now=1004))
        self.pause.assert_not_called()

    def test_forwarded_or_bot_message_ignored(self):
        for key, value in (('forward_origin', {}), ('via_bot', {}), ('sender_chat', {}),
                           ('is_automatic_forward', True)):
            update = self.update('/pause')
            update['message'][key] = value
            self.assertIsNone(self.bot.handle(update, now=1002))
        update = self.update('/pause')
        update['message']['from']['is_bot'] = True
        self.assertIsNone(self.bot.handle(update, now=1002))
        self.status.assert_not_called()

    def test_duplicate_batch_and_invalid_result(self):
        api = Mock()
        update = self.update('/statut')
        api.call.return_value = [update, update]
        self.assertEqual(telegram.poll_once(api, self.bot, None, clock=lambda: 1002), 2)
        self.assertEqual(api.call.call_count, 2)
        api.call.return_value = [{'update_id': True}]
        with self.assertRaises(telegram.TransportError):
            telegram.poll_once(api, self.bot, 2, clock=lambda: 1002)

    def test_api_no_redirect_and_error_redacted(self):
        api = telegram.BotAPI('123456:' + 'a' * 35)
        with patch.object(api, 'opener') as opener:
            opener.open.side_effect = OSError('secret-token')
            with self.assertRaisesRegex(telegram.TransportError, '^Telegram indisponible$'):
                api.call('getUpdates', {})
        self.assertIsNone(telegram.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://example.invalid'))


if __name__ == '__main__':
    unittest.main()
