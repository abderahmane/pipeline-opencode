"""Optional operator-only completion notification; no target data or secrets sent."""
from __future__ import annotations

import os
import re

from opencode_pipeline.notification_client import NotificationFanout
from opencode_pipeline.telegram_client import TelegramClient


def main() -> int:
    env = os.environ
    repository, run_id = env.get('GITHUB_REPOSITORY', ''), env.get('GITHUB_RUN_ID', '')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository) or not re.fullmatch(r'[0-9]+', run_id):
        return 0
    status = env.get('JOB_STATUS', '')
    if status not in ('success', 'failure', 'cancelled'):
        status = 'unknown'
    # Only GitHub-owned identifiers; never serialize the report, issue text,
    # target source, diagnostic text, env or command-line arguments.
    text = f'OpenCode V2 — GitHub Actions\nStatut : {status}\nhttps://github.com/{repository}/actions/runs/{run_id}'
    telegram = TelegramClient(env.get('TELEGRAM_BOT_TOKEN', ''))
    client = NotificationFanout(telegram, slack_webhook_url=env.get('SLACK_WEBHOOK_URL', ''),
                                resend_api_key=env.get('RESEND_API_KEY', ''), email_from=env.get('EMAIL_FROM', ''),
                                email_to=[x.strip() for x in env.get('EMAIL_TO', '').split(',') if x.strip()])
    if not any(env.get(k) for k in ('TELEGRAM_BOT_TOKEN', 'SLACK_WEBHOOK_URL', 'RESEND_API_KEY')):
        return 0
    client.send_message(env.get('TELEGRAM_CHAT_ID', ''), text, parse_mode=None, bypass_rate_limit=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
