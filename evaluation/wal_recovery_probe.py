"""Public-contract smoke checks for the WAL storage task, run in Docker."""

from copy import deepcopy
import json
import sys
from threading import Event, Thread, current_thread


def outcome(actual, expected):
    return {'passed': actual == expected, 'actual': actual, 'expected': expected}


def entry(lsn, key, value):
    return {'lsn': lsn, 'key': key, 'value': value, 'segment_id': 99}


def durable_prefix():
    snapshot = {'segments': [
        {'segment_id': 7, 'entries': [entry(1, 'one', 1), entry(2, 'unflushed', 2)], 'durable_count': 1},
        {'segment_id': 3, 'entries': [entry(2, 'unspecified', 2)]},
        {'segment_id': 5, 'entries': [entry(3, 'past_gap', 3)], 'durable_count': 1},
    ]}
    state, replayed, _ = recover_engine(snapshot)
    return outcome([state, [row['lsn'] for row in replayed]], [{'one': 1}, [1]])


def duplicate_authority():
    segments = [
        {'segment_id': 8, 'entries': [entry(2, 'y', 20), entry(1, 'x', 8)], 'durable_count': 2},
        {'segment_id': 3, 'entries': [entry(1, 'x', 3)], 'durable_count': 1},
    ]
    expected = [{'x': 3, 'y': 20},
                [{**entry(1, 'x', 3), 'segment_id': 3}, {**entry(2, 'y', 20), 'segment_id': 8}]]
    state, replayed, _ = recover_engine({'segments': segments})
    flipped = [{**segment, 'entries': list(reversed(segment['entries']))} for segment in reversed(segments)]
    flipped_state, flipped_log, _ = recover_engine({'segments': flipped})
    return outcome([[state, replayed], [flipped_state, flipped_log]], [expected, expected])


def recovery_stats():
    snapshot = {'segments': [{'segment_id': 3, 'entries': [entry(1, 'one', 1)], 'durable_count': 1}]}
    _, _, stats = recover_engine(snapshot)
    return outcome(stats, {'segments_scanned': 1, 'replayed_entries': 1, 'last_lsn': 1})


def replay_entry_schema():
    stored = {**entry(1, 'one', 1), 'diagnostic': 'internal'}
    snapshot = {'segments': [{'segment_id': 3, 'entries': [stored], 'durable_count': 1}]}
    _, replayed, _ = recover_engine(snapshot)
    return outcome(replayed, [{**entry(1, 'one', 1), 'segment_id': 3}])


def recovery_detaches():
    snapshot = {'segments': [{'segment_id': 4, 'entries': [entry(1, 'doc', {'values': [1]})], 'durable_count': 1}]}
    before = deepcopy(snapshot)
    state, replayed, _ = recover_engine(snapshot)
    other, _, _ = recover_engine(snapshot)
    state['doc']['values'].append(2)
    from_log = list(replayed[0]['value']['values'])
    replayed[0]['value']['values'].append(3)
    return outcome([from_log, other['doc']['values'], snapshot == before], [[1], [1], True])


def public_values_detach():
    engine = make_engine(flush_delay=0, metadata_delay=0)
    try:
        value = {'values': [7]}
        result = engine.commit_update('doc', value)
        value['values'].append(8)
        result['value']['values'].append(9)
        engine.runtime_state()['doc']['values'].append(10)
        engine.committed_entries()[0]['value']['values'].append(11)
        engine.crash_snapshot()['segments'][0]['entries'][0]['value']['values'].append(12)
        snapshot = engine.crash_snapshot()
        return outcome([engine.runtime_state()['doc']['values'],
                        engine.committed_entries()[0]['value']['values'],
                        snapshot['segments'][0]['entries'][0]['value']['values'], sorted(snapshot)],
                       [[7], [7], [7], ['segments']])
    finally:
        engine.close()


def no_visibility_before_durability():
    return delayed_commit(concurrent=False)


def concurrent_prefix():
    return delayed_commit(concurrent=True)


def inverted_same_key_commit():
    engine = make_engine(max_entries_per_segment=2, flush_delay=0, metadata_delay=0)
    first_held, release, later_durable = Event(), Event(), Event()
    reserve = engine._segment_manager.reserve_segment
    mark = engine._segment_manager.mark_durable
    returns, errors, before = {}, [], []

    def hold_first_reservation():
        if current_thread().name == 'first-writer':
            first_held.set()
            release.wait(2)
        return reserve()

    def track_durable(segment, record):
        mark(segment, record)
        if record['lsn'] == 2:
            later_durable.set()

    def commit(value):
        try:
            returns[value] = engine.commit_update('same-key', value)['lsn']
        except Exception as exc:
            errors.append(type(exc).__name__)

    def observe():
        visible = [engine.runtime_state(), engine.committed_entries()]
        if not release.is_set():
            before.extend(visible)

    engine._segment_manager.reserve_segment = hold_first_reservation
    engine._segment_manager.mark_durable = track_durable
    first = Thread(target=commit, args=('first',), name='first-writer', daemon=True)
    second = Thread(target=commit, args=('second',), name='second-writer', daemon=True)
    first.start()
    started = first_held.wait(1)
    try:
        if started:
            second.start()
        higher_flushed = later_durable.wait(0.6) if started else False
        reader = Thread(target=observe, daemon=True)
        reader.start()
        reader.join(0.12)
        leaked = bool(returns) or before not in ([], [{}, []])
    finally:
        release.set()
        first.join(2)
        if started:
            second.join(2)
        engine.close()
    actual = [started, higher_flushed, leaked, errors, returns, engine.runtime_state(),
              [row['lsn'] for row in engine.committed_entries()]]
    expected = [True, True, False, [], {'first': 1, 'second': 2}, {'same-key': 'second'}, [1, 2]]
    return outcome(actual, expected)


def delayed_commit(concurrent):
    engine = make_engine(max_entries_per_segment=2, flush_delay=0, metadata_delay=0)
    entered, release, second_started = Event(), Event(), Event()
    mark_durable = engine._segment_manager.mark_durable
    returned, errors, observed_while_blocked = [], [], []

    def delayed_mark(segment, record):
        if record['lsn'] == 1:
            entered.set()
            release.wait(1.5)
        return mark_durable(segment, record)

    def commit(label, started=None):
        if started is not None:
            started.set()
        try:
            returned.append(engine.commit_update(label, label)['lsn'])
        except Exception as exc:
            errors.append(type(exc).__name__)

    def observe():
        state = engine.runtime_state()
        entries = engine.committed_entries()
        if not release.is_set():
            observed_while_blocked.extend([state, entries])

    engine._segment_manager.mark_durable = delayed_mark
    writers = [Thread(target=commit, args=('first',), daemon=True)]
    writers[0].start()
    try:
        blocked = entered.wait(1)
        if concurrent and blocked:
            second = Thread(target=commit, args=('second', second_started), daemon=True)
            writers.append(second)
            second.start()
            second_started.wait(0.25)
        reader = Thread(target=observe, daemon=True)
        reader.start()
        reader.join(0.12)
        premature = bool(returned) or observed_while_blocked not in ([], [{}, []])
    finally:
        release.set()
        for writer in writers:
            writer.join(2)
        engine.close()
    entries = engine.committed_entries()
    segments = engine.crash_snapshot()['segments']
    durable = [record['lsn'] for segment in segments for record in segment['entries'][:segment['durable_count']]]
    expected = [1, 2] if concurrent else [1]
    return outcome([blocked, premature, errors, [record['lsn'] for record in entries], sorted(returned), durable],
                   [True, False, [], expected, expected, expected])


if __name__ == '__main__':
    sys.path[:0] = [sys.argv[1], '/app']
    from app import make_engine, recover_engine

    results = {}
    for check in (durable_prefix, duplicate_authority, recovery_stats, replay_entry_schema, recovery_detaches,
                  public_values_detach, no_visibility_before_durability, concurrent_prefix, inverted_same_key_commit):
        try:
            results[check.__name__] = check()
        except Exception as exc:
            results[check.__name__] = {'passed': False, 'actual': type(exc).__name__}
    print(json.dumps(results))
