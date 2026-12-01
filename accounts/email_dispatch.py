"""Best-effort wake-up for the durable email outboxes."""

import logging
import os
import re
from datetime import datetime, timezone
from threading import Lock
from time import monotonic

import requests
from django.db import transaction


logger = logging.getLogger(__name__)
_lock = Lock()
_last_attempt = None
_attempt_day = None
_daily_attempts = 0


def _reserve_attempt():
    global _last_attempt, _attempt_day, _daily_attempts
    with _lock:
        now = monotonic()
        today = datetime.now(timezone.utc).date()
        if _attempt_day != today:
            _attempt_day = today
            _daily_attempts = 0
        if _daily_attempts >= 20 or (_last_attempt is not None and now - _last_attempt < 60):
            return False
        _last_attempt = now
        _daily_attempts += 1
        return True


def dispatch_after_commit(*, using):
    if os.getenv('EMAIL_DISPATCH_ENABLED', '').lower() == 'true':
        transaction.on_commit(_dispatch, using=using)


def _dispatch():
    try:
        repository = os.getenv('EMAIL_DISPATCH_REPOSITORY', '')
        ref = os.getenv('EMAIL_DISPATCH_REF', '')
        token = os.getenv('EMAIL_DISPATCH_TOKEN', '')
        if (not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+', repository)
                or repository.split('/')[1] in {'.', '..'}
                or not ref or any(char.isspace() or not char.isprintable() for char in ref)
                or not token or any(char.isspace() or not char.isprintable() for char in token)):
            logger.warning('Email outbox dispatch configuration is missing or invalid.')
            return
        if not _reserve_attempt():
            return

        url = f'https://api.github.com/repos/{repository}/actions/workflows/email-outboxes.yml/dispatches'
        with requests.Session() as session:
            session.trust_env = False
            session.mount('https://', requests.adapters.HTTPAdapter(max_retries=0))
            with session.post(
                url,
                json={'ref': ref},
                headers={'Authorization': f'Bearer {token}',
                         'Accept': 'application/vnd.github+json',
                         'X-GitHub-Api-Version': '2026-03-10'},
                timeout=(1, 1),
                allow_redirects=False,
                stream=True,
            ) as response:
                status = response.status_code
        if status in (200, 204):
            logger.info('Email outbox dispatch accepted.')
        else:
            logger.warning('Email outbox dispatch rejected (HTTP %d).', status)
    except Exception:
        # A timeout can mean GitHub accepted the request. Let the scheduler recover.
        logger.warning('Email outbox dispatch outcome unavailable.')
