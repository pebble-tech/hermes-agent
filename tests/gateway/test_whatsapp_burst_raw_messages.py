"""Every WhatsApp message a busy burst merges still reaches ``pre_gateway_dispatch``, exactly once.

A plugin that stores every inbound message (silent group capture) reads each message's own
``mediaUrls`` from ``event.raw_messages or [event.raw_message]``. Photos that arrive while the chat is
busy merge into one event (``merge_pending_message_event``), which kept only the first photo's raw
message. Real bridge poll loop, WhatsAppAdapter, GatewayRunner, SessionAuthority and plugin hook; only
the bridge's HTTP response is a stand-in.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import get_image_cache_dir, get_video_cache_dir
from gateway.run import GatewayRunner
from gateway.session_authority import initialize_session_authority
from hermes_cli.plugins import get_plugin_manager
from persistence_assembly import close_stores_under
from plugins.platforms.whatsapp.adapter import WhatsAppAdapter
from tests.waiting import async_wait_until

ROOM = '120363000000000001@g.us'
ANA, BEN = '15550000001@s.whatsapp.net', '15550000002@s.whatsapp.net'
_CACHE = {'image': (get_image_cache_dir, '.png'), 'video': (get_video_cache_dir, '.mp4')}


def _text(message_id, body, sender=ANA):
    return {'messageId': message_id, 'chatId': ROOM, 'isGroup': True, 'senderId': sender, 'senderName': 'member',
            'body': body, 'hasMedia': False, 'mediaUrls': []}


def _media(message_id, kind='image', body='', sender=ANA):
    cache_dir, suffix = _CACHE[kind]
    path = cache_dir() / f'{message_id}{suffix}'
    path.write_bytes(message_id.encode())
    return {**_text(message_id, body, sender), 'hasMedia': True, 'mediaType': kind, 'mediaUrls': [str(path)]}


class _Poll:
    status = 200

    def __init__(self, batch):
        self._batch = batch

    async def json(self):
        return self._batch

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


async def _capture(*polls, hold=0.2):
    """Deliver each of ``polls`` as one bridge response; return every event the hook was given."""
    runner = GatewayRunner(GatewayConfig(group_sessions_per_user=False))  # one shared room session
    adapter = WhatsAppAdapter(PlatformConfig(enabled=True, typing_indicator=False, extra={
        'group_policy': 'open', 'require_mention': False, 'group_sessions_per_user': False,
        'text_batch_delay_seconds': 0.05}))
    adapter.gateway_runner = runner
    runner.adapters = {Platform.WHATSAPP: adapter}
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter, busy_text_mode='queue', busy_text_timing=(hold, 5.0))
    events = []

    async def capture(event, **_kwargs):
        events.append(event)
        await asyncio.sleep(0.15)  # health: allow HX013 -- the store write that keeps the chat busy
        return {'action': 'skip', 'reason': 'captured'}
    get_plugin_manager()._hooks.setdefault('pre_gateway_dispatch', []).append(capture)

    adapter._http_session, adapter._running = object(), True
    try:
        for batch in polls:
            adapter._bridge_req = lambda method, path, timeout, batch=batch, **kwargs: _Poll(batch)
            # One poll, then the loop's next exit check ends it.
            adapter._check_managed_bridge_exit = AsyncMock(side_effect=[None, 'stop'])
            await asyncio.wait_for(adapter._poll_messages(), timeout=10)
        await async_wait_until(
            lambda: not (adapter._pending_text_batches or adapter._active_sessions or adapter._background_tasks),
            timeout=10, what='every held message to be dispatched')
    finally:
        get_plugin_manager()._hooks['pre_gateway_dispatch'].remove(capture)
        await asyncio.to_thread(runner.session_store.close_all_db_handles)
        await asyncio.to_thread(close_stores_under, authority.persistence.scope.profile_dir)
    return events


def _read(events):
    """What a capture plugin stores: ``(id, own files)`` of each original message, in hook order."""
    stored = []
    for event in events:
        raws, ids = event.raw_messages or [event.raw_message], event.message_ids or [event.message_id]
        assert [raw['messageId'] for raw in raws] == ids
        assert (raws[0], ids[0]) == (event.raw_message, event.message_id)
        stored += [(raw['messageId'], raw['mediaUrls']) for raw in raws]
    return stored


CASES = {
    'five-photos': lambda: [_media(f'P{n}') for n in range(1, 6)],
    'photos-then-text': lambda: [_media('P1'), _media('P2'), _media('P3'), _text('T1', 'the last one is the leak')],
    'text-then-photos': lambda: [_text('T1', 'three photos'), _media('P1'), _media('P2'), _media('P3')],
    'photos-and-video': lambda: [_media('P1'), _media('P2'), _media('P3'), _media('V1', 'video'),
                                 _media('P4'), _media('P5')],
    'two-senders': lambda: [_media('A1'), _media('A2'), _media('A3'), _media('B1', sender=BEN),
                            _media('B2', sender=BEN), _media('A4')],
    'single-photo': lambda: [_media('P1')],
    'single-text': lambda: [_text('T1', 'hello')],
}


@pytest.mark.asyncio
@pytest.mark.parametrize('case', CASES)
async def test_each_message_of_a_burst_reaches_the_hook_once(case):
    batch = CASES[case]()

    events = await _capture(batch)

    assert sorted(_read(events)) == sorted((raw['messageId'], raw['mediaUrls']) for raw in batch)


@pytest.mark.asyncio
async def test_merged_photo_burst_keeps_its_turn_shape():
    """The merged event itself is what it was: first id and raw message, every photo, joined captions."""
    batch = [_media('P0'), _media('P1', body='front'), _media('P2'), _media('P3', body='back')]

    alone, burst = await _capture(batch)

    assert alone.raw_messages == [] and alone.message_ids == []
    assert (burst.message_id, burst.raw_message, burst.text) == ('P1', batch[1], 'front\n\nback')
    assert burst.media_urls == [url for raw in batch[1:] for url in raw['mediaUrls']]
    assert burst.raw_messages == batch[1:] and burst.message_ids == ['P1', 'P2', 'P3']


@pytest.mark.asyncio
async def test_redelivered_photo_is_listed_once():
    """The bridge downloads a redelivered photo again, so only its id tells it is the same message."""
    first = _media('P2')
    again = {**first, 'mediaUrls': [first['mediaUrls'][0].replace('P2', 'P2-again')]}

    events = await _capture([_media('P1'), first, _media('P3'), again])

    assert [message_id for message_id, _files in _read(events)] == ['P1', 'P2', 'P3']


@pytest.mark.asyncio
async def test_text_batches_merged_again_by_a_busy_burst_keep_every_message():
    """Two polls, a second apart, give two text batches of two; the busy burst then merges the batches."""
    events = await _capture([_media('P1'), _text('T1', 'one'), _text('T2', 'two')],
                            [_text('T3', 'three'), _text('T4', 'four')], hold=2.0)

    assert [event.text for event in events] == ['', 'one\ntwo\nthree\nfour']
    assert [message_id for message_id, _files in _read(events)] == ['P1', 'T1', 'T2', 'T3', 'T4']
