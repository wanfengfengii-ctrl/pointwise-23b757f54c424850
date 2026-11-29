"""Run the existing handoff contrast or check the published aid scenarios."""

import argparse
import json
from base64 import b64encode
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from samples.aid_link import editing_link
from service_support import Problem, request_json
from tests.support import ROOT, ServerProcess


def take_specification(take, frozen_id, joined):
    groups = [('1', ['s1']), ('2', ['s2']), ('3', ['s3']), ('4', ['s4'])]
    if take == joined:
        groups[1:3] = [('23', ['s2', 's3'])]
    parts = []
    for suffix, sentence_ids in groups:
        segment_id = take + suffix
        parts.append({'segment_id': segment_id, 'sentence_ids': sentence_ids,
                      'payload_b64': b64encode(segment_id.encode('ascii')).decode('ascii')})
    return {'take_id': take, 'frozen_id': frozen_id, 'segments': parts}


def expect_problem(status, operation, *args, **kwargs):
    try:
        operation(*args, **kwargs)
    except Problem as exc:
        if exc.status == status:
            return exc.body
        raise AssertionError(f'expected HTTP {status}, got {exc.status} {exc.body}') from exc
    raise AssertionError(f'expected HTTP {status}, request succeeded')


class Lecture:
    def __init__(self, stack, joined='a'):
        scratch = Path(stack.enter_context(TemporaryDirectory(prefix='lecture-aid-')))
        self.editing = ServerProcess('edition.http', scratch / 'editing.db')
        stack.callback(self.editing.stop)
        self.edit_url = self.editing.start()
        proxy, self.cut = stack.enter_context(editing_link(self.editing.port))
        self.air = ServerProcess('air.http', scratch / 'air.db', proxy)
        stack.callback(self.air.stop)
        self.air_url = self.air.start()
        script = json.loads((ROOT / 'samples' / 'lecture.json').read_text(encoding='utf-8'))['script']
        frozen_id = self.edit('/freeze', script)['frozen_id']
        self.specifications = {take: take_specification(take, frozen_id, joined) for take in ('a', 'b')}
        self.releases = {take: self.edit('/release', spec) for take, spec in self.specifications.items()}
        self.on_air('/open', frozen_id=frozen_id, take_id='a')

    def edit(self, path, body=None):
        return request_json(self.edit_url, path, body)

    def on_air(self, path, **body):
        return request_json(self.air_url, path, {'show_id': 'show', **body})

    def air_read(self, path):
        return request_json(self.air_url, path)

    def reopen(self):
        self.edit_url = self.editing.reopen()
        self.air_url = self.air.reopen()

    def release_id(self, take):
        return self.releases[take]['release_id']

    def original(self, segment_id):
        release = self.releases[segment_id[0]]
        part = next(item for item in release['segments'] if item['segment_id'] == segment_id)
        return {'release_id': release['release_id'], 'segment_id': segment_id,
                'original_id': part['original_id']}

    def replace(self, take):
        result = self.edit('/replace', {'previous_release_id': self.release_id(take),
                                        'replacement': self.specifications[take]})
        old = {part['original_id'] for part in self.releases[take]['segments']}
        new = {part['original_id'] for part in result['release']['segments']}
        assert old.isdisjoint(new), result
        return [item['status'] for item in result['old_originals']]

    def original_path(self, segment_id):
        return '/originals/' + str(self.original(segment_id)['original_id'])

    def advance(self, segment_id, request_id=None, defer=False):
        body = {'show_id': 'show', 'request_id': request_id or segment_id,
                'release_id': self.release_id(segment_id[0]), 'segment_id': segment_id}
        headers = {'Prefer': 'respond-async'} if defer else None
        return request_json(self.air_url, '/advance', body, headers)

    def aid(self, return_sentence='s4'):
        return self.on_air('/aid', request_id='aid', alternate_release_id=self.release_id('b'),
                           start_sentence='s2', return_sentence=return_sentence)

    def handoff(self):
        return self.on_air('/handoff', request_id='handoff', take_id='b')

    def verify_book(self, segment_ids):
        expected = [self.original(name) for name in segment_ids]
        events = self.air_read('/audible/show')['events']
        book = self.on_air('/close', request_id='book')
        assert book['status'] == 'fixed', book
        for rows in (events, book['rows']):
            actual = [{name: row[name] for name in wanted} for row, wanted in zip(rows, expected)]
            assert len(rows) == len(expected) and actual == expected, rows
            assert [row['sequence'] for row in rows] == list(range(1, len(rows) + 1)), rows
        for event, name in zip(events, segment_ids):
            assert event['payload_b64'] == b64encode(name.encode('ascii')).decode('ascii'), event
        return book['rows']


def verify_cut(lecture, mode):
    hit = lecture.cut.hit
    assert hit is not None and hit[0] == mode, hit
    if mode == 'before':
        assert hit[1] is None, hit
    else:
        assert 200 <= hit[1] < 300, hit


def legacy(cut):
    with ExitStack() as stack:
        lecture = Lecture(stack)
        assert lecture.advance('a1')['status'] == 'played'
        if cut:
            lecture.cut.arm(cut, '/reserve')
            pending = lecture.handoff()
            assert pending['status'] == 'pending', pending
            verify_cut(lecture, cut)
            lecture.cut.restore()
            lecture.reopen()
        confirmation = lecture.handoff()
        assert confirmation['status'] == 'confirmed', confirmation
        old_a, old_b = lecture.replace('a'), lecture.replace('b')
        assert old_a == ['retained', 'retired', 'retired'], old_a
        assert old_b == ['retired', 'retained', 'retained', 'retained'], old_b
        expect_problem(410, lecture.edit, lecture.original_path('a4'))
        lecture.advance('b2')
        lecture.advance('b3')
        expect_problem(409, lecture.advance, 'a4')
        lecture.advance('b4')
        rows = lecture.verify_book(['a1', 'b2', 'b3', 'b4'])
        return {'mode': 'permanent_handoff', 'cut': cut, 'old_a': old_a, 'old_b': old_b, 'book': rows}


def finish_aid(lecture, confirmation, first):
    assert confirmation['status'] == 'confirmed', confirmation
    assert confirmation['request_id'] == 'aid', confirmation
    receipt = confirmation['receipt']
    assert receipt['opening_release_id'] == lecture.release_id('a'), receipt
    assert receipt['alternate_release_id'] == lecture.release_id('b'), receipt
    assert (receipt['start_sentence'], receipt['return_sentence']) == ('s2', 's4'), receipt
    expected = [lecture.original(name) for name in ('b2', 'b3', 'a4')]
    actual = [{name: row[name] for name in wanted} for row, wanted in zip(receipt['segments'], expected)]
    assert len(receipt['segments']) == 3 and actual == expected, receipt
    assert lecture.air_read('/result/show/aid') == confirmation
    assert lecture.aid() == confirmation
    expect_problem(409, lecture.aid, 's3')
    expect_problem(409, lecture.handoff)
    assert [row['segment_id'] for row in lecture.air_read('/audible/show')['events']] == ['a1']
    for name in ('a4', 'b2', 'b3'):
        original = lecture.edit(lecture.original_path(name))
        assert original['payload_b64'] == b64encode(name.encode('ascii')).decode('ascii'), original
    for name in ('a23', 'b1', 'b4'):
        expect_problem(410, lecture.edit, lecture.original_path(name))
    expect_problem(409, lecture.advance, 'a23', 'late-a')
    for name in ('b2', 'b3'):
        played = lecture.advance(name)
        assert played['status'] == 'played', played
        assert lecture.advance(name) == played
    expect_problem(409, lecture.advance, 'b4', 'late-b')
    assert lecture.advance('a4')['status'] == 'played'
    assert lecture.advance('a1') == first
    return lecture.verify_book(['a1', 'b2', 'b3', 'a4'])


def ordinary_aid():
    with ExitStack() as stack:
        lecture = Lecture(stack)
        pending_play = lecture.advance('a1', defer=True)
        assert pending_play['status'] == 'pending', pending_play
        pending_aid = lecture.aid()
        assert pending_aid['status'] == 'pending' and pending_aid['receipt'] is None, pending_aid
        first = lecture.advance('a1')
        assert first['status'] == 'played', first
        confirmation = lecture.aid()
        assert confirmation['status'] == 'confirmed', confirmation
        lecture.replace('a')
        lecture.replace('b')
        lecture.reopen()
        book = finish_aid(lecture, confirmation, first)
    for joined in ('a', 'b'):
        with ExitStack() as stack:
            lecture = Lecture(stack, joined=joined)
            lecture.advance('a1')
            expect_problem(409, lecture.aid, 's3')
            segments = ['a23'] if joined == 'a' else ['a2', 'a3']
            for name in segments + ['a4']:
                lecture.advance(name)
            lecture.verify_book(['a1', *segments, 'a4'])
    return {'mode': 'aid', 'book': book}


def interrupted_aid(mode, editor_path):
    with ExitStack() as stack:
        lecture = Lecture(stack)
        first = lecture.advance('a1')
        assert first['status'] == 'played', first
        lecture.cut.arm(mode, editor_path)
        pending = lecture.aid()
        assert pending['status'] == 'pending' and pending['receipt'] is None, pending
        verify_cut(lecture, mode)
        lecture.replace('a')
        lecture.replace('b')
        lecture.cut.restore()
        lecture.reopen()
        if mode == 'after':
            book = finish_aid(lecture, lecture.aid(), first)
        else:
            denied = expect_problem(409, lecture.aid)
            assert expect_problem(409, lecture.aid) == denied
            expect_problem(410, lecture.edit, lecture.original_path('b2'))
            lecture.advance('a23')
            lecture.advance('a4')
            book = lecture.verify_book(['a1', 'a23', 'a4'])
        return {'mode': 'aid', 'cut': mode, 'book': book}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['legacy', 'aid'])
    parser.add_argument('--cut', choices=['before', 'after'])
    parser.add_argument('--edit-path')
    args = parser.parse_args()
    if args.edit_path and (args.mode != 'aid' or not args.cut):
        parser.error('--edit-path is for an interrupted aid run')
    if args.mode == 'legacy':
        result = legacy(args.cut)
    elif args.cut:
        if not args.edit_path:
            parser.error('--cut in aid mode requires --edit-path')
        result = interrupted_aid(args.cut, args.edit_path)
    else:
        result = ordinary_aid()
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == '__main__':
    main()
