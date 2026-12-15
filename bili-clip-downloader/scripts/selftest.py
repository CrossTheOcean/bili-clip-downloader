"""Offline acceptance checks. Uses temporary media, loopback only and no site credentials."""
import errno
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import captions
import clip
import media_ranges as mr
import source

BV = 'BV1234567890'
URL = 'https://fixture.invalid/example.mp4'


def invoke(*args):
    return clip.process(clip.arguments(list(map(str, args))))


class MemoryTrack(mr.Track):
    """A range source backed by memory. No DNS or external network calls."""
    def __init__(self, data):
        with patch.object(mr, 'validate', lambda s: None):
            super().__init__(URL, {}, 0)
        self.data = data
        self.size = len(data)
        self.started = threading.Event()
        self.fail = None

    def chunk(self, offset, exported, continuing):
        self.exported = exported
        return super().chunk(offset, exported, continuing)

    def fetch(self, start, end):
        self.requests += 1
        if self.fail and start <= self.fail[0] <= end:
            self.started.set()
            if self.fail[2] and not self.exported.wait(4):
                raise mr.Failure('export did not finish')
            raise self.fail[1]
        self.received += end - start + 1
        return self.data[start:end+1]


class Delivery(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.root = Path(directory.name)
        cls.sample = cls.root / '示例 video.mp4'
        source.run('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=480x270:rate=25',
                   '-f', 'lavfi', '-i', 'sine=frequency=330', '-t', '12', '-c:v', 'libx264',
                   '-preset', 'ultrafast', '-g', '25', '-crf', '18', '-c:a', 'aac',
                   '-movflags', '+faststart', str(cls.sample)])
        cls.data = cls.sample.read_bytes()
        cls.meta = clip.probe(cls.sample)
        cls.orig = clip.spec(cls.meta)

    def delivery(self, name, track):
        # Start with previously probed metadata, so the probe cache cannot mask missing data.
        o = clip.arguments(['cut', URL, '--out', str(self.root / name), '--clip', '3-8'])
        common = dict(id=name, input_spec=self.orig, version=clip.VERSION)
        return clip.save_clips(o, URL, [(3., 8.)], [track], [self.meta], common, [])

    def test_b_frame_end(self):
        sample = self.root / 'reordered.mp4'
        source.run('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25',
                   '-t', '4', '-c:v', 'libx264', '-preset', 'ultrafast', '-bf', '2',
                   '-x264-params', 'b-adapt=0:b-pyramid=normal:keyint=50:min-keyint=50:scenecut=0',
                   '-pix_fmt', 'yuv420p', str(sample)])
        args = ['cut', sample, '--clip', '0-1.40', '--silent', '--out', self.root / 'tail']
        item = invoke(*args)['clips'][0]
        raw, _ = source.run('ffprobe', ['-v','error','-select_streams','v:0','-show_frames',
                          '-show_entries','frame=pts_time','-of','json',item['clip']])
        last = float(json.loads(raw)['frames'][-1]['pts_time'])
        stats = item['result']
        self.assertAlmostEqual(stats['last_video_pts_s'], last, places=5)
        if 'video_packet_end_delta_s' in stats:
            self.assertAlmostEqual(stats['video_packet_end_delta_s'], last + .04 - 1.4, places=5)
        if last >= 1.4:
            self.assertIn('boundary_note', stats)
        precise = invoke(*args, '--mode', 'precise')['clips'][0]['result']
        self.assertAlmostEqual(precise['last_video_pts_s'], 1.36, places=4)

    def test_extra_read_identical_clip(self):
        ref = self.delivery('reference', MemoryTrack(self.data))['clips'][0]
        tr = MemoryTrack(self.data)
        real = clip.render
        def export(*args):
            real(*args)
            # A second consumer has its first byte; hold the next block until
            # the successful exporter exits the relay. No timing sleeps.
            with tr.lock:
                tr.cache.clear()
            self.outstanding(tr, args[0][0], mr.TransientRead('HTTP 503'))
        with patch.object(clip, 'render', export):
            item = self.delivery('late', tr)['clips'][0]
        self.assertEqual(item['method'], 'direct')
        self.assertEqual(item['steps'][0]['late_read_errors'], 1)
        self.assertEqual(item['result']['sha256'], ref['result']['sha256'])
        self.assertTrue(item['result']['decode_checked'])

    def outstanding(self, tr, url, error):
        # Both sizes straddle one cache block. Wait until the worker has
        # reached the pending fetch before signalling completion.
        block = mr.BLOCK if tr.size >= 4*1024**2 else 48*1024
        tr.fail = (block, error, True)
        loc = urlsplit(url)
        client = HTTPConnection(loc.hostname, loc.port, timeout=5)
        self.addCleanup(client.close)
        client.request('GET', loc.path, headers={'Range':f'bytes={block-1}-{block}'})
        response = client.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.read(1), tr.data[block-1:block])
        self.assertTrue(tr.started.wait(3))

    def test_hard_errors_are_never_waived(self):
        for error in [mr.Failure('HTTP 403'), mr.Failure('changed'), mr.Failure('quota'),
                      mr.Retryable('short response')]:
            with self.subTest(error=str(error)), self.assertRaisesRegex(mr.Failure, str(error)):
                track = MemoryTrack(self.data)
                with mr.relay([track], export=True) as urls:
                    self.outstanding(track, urls[0], error)

    def test_required_read_never_published(self):
        tr = MemoryTrack(self.data)
        tr.fail = (len(self.data)//2, mr.TransientRead('HTTP 503'), False)
        result = self.delivery('missing', tr)
        self.assertTrue(tr.started.is_set())
        self.assertFalse(result['ok'])
        self.assertEqual(result['failed'][0]['category'], 'transfer')
        self.assertEqual(list((self.root / 'missing').iterdir()), [])

    def test_failed_verification_never_published(self):
        with patch.object(clip, 'verify', side_effect=mr.MediaFailure('decode failed')):
            result = self.delivery('decode', MemoryTrack(self.data))
        self.assertFalse(result['ok'])
        self.assertEqual(list((self.root / 'decode').iterdir()), [])

    def test_volume_without_links(self):
        out = self.root / 'removable'
        with patch.object(clip.os, 'link', side_effect=OSError(errno.EPERM, 'no links')):
            item = invoke('cut', self.sample, '--clip', '0-2', '--out', out)['clips'][0]
        receipt = json.loads(Path(item['receipt']).read_text(encoding='utf-8'))
        self.assertEqual(clip.digest(Path(item['clip'])), receipt['result']['sha256'])
        self.assertEqual(str(receipt['result']['video_preroll_s']), '0.0')

    def test_disk_full(self):
        dst = self.root / 'disk-full.mp4'
        with patch.object(clip.os, 'link', side_effect=OSError(errno.EPERM, 'no links')), \
             patch.object(clip.shutil, 'copyfileobj', side_effect=OSError(errno.ENOSPC, 'disk full')):
            with self.assertRaisesRegex(mr.Failure, '空间不足'):
                clip.publish(self.sample, dst, {'result': {'sha256':clip.digest(self.sample)}})
        self.assertFalse(dst.exists())
        self.assertFalse(dst.with_suffix('.json').exists())

    def test_preserve_existing_receipt(self):
        movie = self.root / 'collision.mp4'
        note = movie.with_suffix('.json')
        note.write_bytes(b'keep')
        with patch.object(clip.os, 'link', side_effect=OSError(errno.EPERM, 'no links')):
            with self.assertRaisesRegex(mr.Failure, '同名'):
                clip.publish(self.sample, movie, {'result': {'sha256':clip.digest(self.sample)}})
        self.assertEqual(note.read_bytes(), b'keep')
        self.assertFalse(movie.exists())

    def test_corrupt_copy_rolled_back(self):
        dst = self.root / 'corrupt.mp4'
        with patch.object(clip.os, 'link', side_effect=OSError(errno.EPERM, 'no links')):
            with self.assertRaisesRegex(mr.Failure, '校验'):
                clip.publish(self.sample, dst, {'result': {'sha256':'incorrect'}})
        self.assertFalse(dst.exists())
        self.assertFalse(dst.with_suffix('.json').exists())


class Choices(unittest.TestCase):
    def setUp(self):
        self.opts = clip.arguments(['plan', BV, '--clip', '1-3', '--mode', 'precise', '--speed-kib-s', '200'])
        self.fmt = dict(url=URL, width=640, height=360, vcodec='h264', acodec='aac', vbr=700, tbr=800)
        self.stream = dict(codec_type='video', width=640, height=360, duration='10',
                           codec_name='h264', pix_fmt='yuv420p')
        self.audio = dict(codec_type='audio', codec_name='aac')

    def test_precise_quote(self):
        for change in [dict(dynamic_range='HDR10'), dict(width=641), dict(pix_fmt='yuv420p10le')]:
            info = dict(id=BV, formats=[dict(self.fmt, **change)], duration=10)
            with self.subTest(change=change), patch.object(source, 'extract', return_value=info):
                with self.assertRaisesRegex(mr.Failure, '精确模式'):
                    clip.process(self.opts)
        info = dict(id=BV, formats=[self.fmt], duration=10)
        with patch.object(source, 'extract', return_value=info):
            self.assertEqual(clip.process(self.opts)['source_check'], 'manifest_only')

    def test_unknown_video_properties(self):
        for field in ('width','height','pix_fmt'):
            video = dict(self.stream, **{field:None})
            with self.assertRaisesRegex(mr.Failure, '宽高|像素格式'):
                clip.verify_source([dict(streams=[video,self.audio])], self.opts, [])

    def test_unlabelled_is_not_automatically_sdr(self):
        choices = [dict(self.fmt, dynamic_range='SDR'), dict(self.fmt, vbr=900)]
        selected = source.select(dict(formats=choices), self.opts)
        self.assertEqual(selected[0]['vbr'], 900)
        for color in ('smpte2084', None):
            video = dict(self.stream, color_transfer=color)
            with self.assertRaisesRegex(mr.Failure, '动态范围'):
                clip.verify_source([dict(streams=[video,self.audio])], self.opts, selected)
        video = dict(self.stream, color_transfer='bt709')
        clip.verify_source([dict(streams=[video,self.audio])], self.opts, selected)

    def test_short_url(self):
        _, url, expected, part = source.identify(' https://b23.tv/AbC?p=2&from=share ')
        self.assertEqual((url, part), ('https://b23.tv/AbC?p=2', 2))
        with patch.object(source, 'run', return_value=(json.dumps({'id':BV+'_p1'}),'')):
            with self.assertRaisesRegex(mr.Failure, '分 P'):
                source.extract(url, expected, part, self.opts)

    def test_drive(self):
        with self.assertRaisesRegex(mr.Failure, '本地文件不存在'):
            source.identify(r'D:\nonexistent-bili-clip-downloader-test\missing.mp4')

    def test_auto_and_manual_captions(self):
        auto = {'zh-CN':[dict(ext='srt', data='generated')]}
        manual = {'zh-CN':[dict(ext='srt', data='manual')]}
        self.assertEqual(source.subtitles(dict(automatic_captions=auto), None)[1], 'generated')
        self.assertEqual(source.subtitles(dict(subtitles=manual, automatic_captions=auto), None)[1], 'manual')

    def test_three_cues_and_gaps(self):
        text = '0 --> 1\r考古\r\r1 --> 2\r线\r\r2 --> 3\r图'
        def hits(s, q):
            return captions.search(s,[q],0,10,0)['candidates']
        self.assertEqual(hits(text,'考古线图')[0]['end'], '00:00:03.000')
        self.assertEqual([x['row'] for x in hits(text,'线图')], [2])
        self.assertFalse(hits(text.replace('2 --> 3','5 --> 6'),'考古线图'))

    def test_bad_captions(self):
        for text in ['[{"to":1,"content":"test"}]', '00:70 --> 00:90\nword']:
            with self.assertRaisesRegex(mr.Failure, '无法解析字幕'):
                captions.search(text,[],0,10,0)
        data = '[{"from":0,"to":1,"content":null},{"from":1,"to":2,"content":"ok"}]'
        self.assertEqual(captions.search(data,['None'],0,10,0)['total'], 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
