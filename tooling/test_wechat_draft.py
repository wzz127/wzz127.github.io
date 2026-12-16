import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('worker', Path(__file__).with_name('wechat-draft-worker.py'))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class DraftTests(unittest.TestCase):
    def setUp(self):
        self.payload = {'mode': 'create', 'title': '为什么“别碰”？', 'author': 'k_fad',
                        'digest': '摘要', 'source_url': 'https://example.org/post/',
                        'article': '<p>第一段</p><p>第二段</p>', 'image_count': 0,
                        'cover_key': 'cover', 'assets': [{'key': 'cover', 'name': 'cover.png',
                        'mime': 'image/png', 'sources': [], 'data': 'eA=='}]}
        self.article = {key: self.payload[key] for key in ('title', 'author', 'digest')}
        self.article.update(content=self.payload['article'], content_source_url=self.payload['source_url'], thumb_media_id='cover-id')
        self.events, self.calls = [], []

    def api(self, existing=False, mismatch=False, duplicate=False, stale_field=None):
        def request(path, **kwargs):
            self.calls.append(path)
            if path.endswith('batchget'):
                items = [{'media_id': 'existing', 'content': {'news_item': [self.article]}}] if existing else []
                if duplicate:
                    items.append(dict(items[0], media_id='other'))
                return {'total_count': len(items), 'item': items}
            if path.endswith('/get'):
                if self.payload['mode'] == 'replace-cover':
                    self.assertEqual(kwargs['body'], {'media_id': 'existing'})
                article = dict(self.article)
                if mismatch:
                    article['content'] = '<p>不同的正文</p>'
                return {'news_item': [article]}
            if path.endswith('add_material'):
                return {'media_id': 'cover-id', 'url': 'https://mmbiz.qpic.cn/image'}
            if path.endswith('/update'):
                body = kwargs['body']
                self.assertEqual((body['media_id'], body['index']), ('existing', 0))
                updated = dict(body['articles'])
                if stale_field:
                    updated[stale_field] = self.article[stale_field]
                self.article = updated
                return {'errcode': 0}
            if path.endswith('/add'):
                return {'media_id': 'created'}
            self.fail('Unexpected endpoint ' + path)
        return request

    def prepare_replacement(self):
        self.payload.update(mode='replace-cover', media_id='existing', image_count=1,
                            cover_sha256='a' * 64, article='<img src="/cover.png">' + self.payload['article'])
        self.payload['assets'][0]['sources'] = ['/cover.png']
        self.article.update(thumb_media_id='old-id', need_open_comment=1, only_fans_can_comment=1,
                            show_cover_pic=0, content='<img src="https://mmbiz.qpic.cn/old">'
                            '<p style="color:red">第一段</p><p>第二段</p>')

    def test_cover_replaced_in_place_and_same_hash_retry_only_reads(self):
        self.prepare_replacement()
        expected = dict(self.article, thumb_media_id='cover-id',
                        content=self.article['content'].replace('/old', '/image'))
        worker.run(self.payload, self.api(existing=True), self.events.append)
        self.assertEqual(self.article, expected)
        self.assertEqual(self.calls.count('/cgi-bin/material/add_material'), 1)
        self.assertEqual(self.calls.count('/cgi-bin/draft/update'), 1)
        self.assertNotIn('/cgi-bin/draft/add', self.calls)
        self.assertEqual(self.events[-1]['draft_media_id'], 'existing')
        self.assertTrue(self.events[-1]['verified'])
        self.payload['cover_check'] = self.events[-1]['cover_check']
        self.calls.clear()
        self.events.clear()
        worker.run(self.payload, self.api(existing=True), self.events.append)
        self.assertEqual(self.calls, ['/cgi-bin/draft/batchget', '/cgi-bin/draft/get'])
        self.assertTrue(self.events[-1]['verified'])

    def test_cover_replacement_rejects_wrong_or_ambiguous_target_before_upload(self):
        self.prepare_replacement()
        for change, options in [({'title': '另一篇'}, {}), ({'media_id': 'other'}, {}),
                                ({'article': '<p>改过的正文</p>'}, {}), ({}, {'duplicate': True})]:
            with self.subTest(change=change, options=options):
                self.calls.clear()
                with self.assertRaises(RuntimeError):
                    worker.run(dict(self.payload, **change), self.api(existing=True, **options), self.events.append)
                self.assertLessEqual(set(self.calls), {'/cgi-bin/draft/batchget', '/cgi-bin/draft/get'})

    def test_cover_replacement_rejects_stale_thumbnail_or_body_image_on_readback(self):
        self.prepare_replacement()
        original = dict(self.article)
        for field in ('thumb_media_id', 'content'):
            with self.subTest(field=field):
                self.article = dict(original)
                self.calls.clear()
                self.events.clear()
                with self.assertRaisesRegex(RuntimeError, 'readback differs'):
                    worker.run(self.payload, self.api(existing=True, stale_field=field), self.events.append)
                self.assertEqual(self.events[-2]['stage'], 'cover_pending')
                self.assertEqual(self.events[-1]['stage'], 'readback_mismatch')
                self.assertEqual(self.calls[-2:], ['/cgi-bin/draft/update', '/cgi-bin/draft/get'])

    def test_wechat_lazy_image_and_alt_are_replaced_without_mutating_paragraphs(self):
        self.prepare_replacement()
        self.payload['article'] = self.payload['article'].replace('<img ', '<img alt="太阳" ')
        self.article['content'] = self.article['content'].replace('<img src=', '<img alt="猫" data-src=')
        original = self.article['content']
        api = self.api(existing=True)

        def lazy_api(path, **kwargs):
            result = api(path, **kwargs)
            if path.endswith('/update'):
                self.article['content'] = self.article['content'].replace(' src=', ' data-src=')
            return result

        worker.run(self.payload, lazy_api, self.events.append)
        self.assertEqual(self.article['content'].split('>', 1)[1], original.split('>', 1)[1])
        self.assertIn('data-src="https://mmbiz.qpic.cn/image"', self.article['content'])
        self.assertIn('alt="太阳"', self.article['content'])
        self.assertTrue(self.events[-1]['verified'])

    def test_verify_wechat_rendered_size_requires_same_material(self):
        self.prepare_replacement()
        self.payload.update(mode='verify', cover_check={'thumb_media_id': 'old-id',
                                                       'image_path': '/mmbiz_png/approved/0'})
        for name, accepted in [('approved/640', True), ('approved/0', True),
                               ('other/640', False), ('approved/640/extra', False)]:
            with self.subTest(path=name):
                self.article['content'] = ('<img data-src="https://mmbiz.qpic.cn/mmbiz_png/' +
                                           name + '?wx_fmt=png"><p>第一段</p><p>第二段</p>')
                if accepted:
                    worker.run(self.payload, self.api(), self.events.append)
                    self.assertTrue(self.events[-1]['verified'])
                else:
                    with self.assertRaisesRegex(RuntimeError, 'readback differs'):
                        worker.run(self.payload, self.api(), self.events.append)
        self.assertEqual(set(self.calls), {'/cgi-bin/draft/get'})

    def test_existing_draft_is_verified_without_upload_or_creation(self):
        worker.run(self.payload, self.api(existing=True), self.events.append)
        self.assertTrue(self.events[-1]['verified'])
        self.assertEqual(self.calls, ['/cgi-bin/draft/batchget', '/cgi-bin/draft/get'])

    def test_mismatched_draft_stops_without_duplicate(self):
        with self.assertRaises(RuntimeError):
            worker.run(self.payload, self.api(existing=True, mismatch=True), self.events.append)
        self.assertNotIn('/cgi-bin/draft/add', self.calls)

    def test_creation_id_emitted_even_when_readback_fails(self):
        with self.assertRaises(RuntimeError):
            worker.run(self.payload, self.api(mismatch=True), self.events.append)
        self.assertEqual([e['draft_media_id'] for e in self.events if e['stage'] == 'created'], ['created'])
        self.assertEqual(self.calls.count('/cgi-bin/draft/add'), 1)

    def test_utf8_response_ignores_incorrect_http_charset(self):
        class Response:
            content = '{"title":"为什么“别碰”？"}'.encode('utf-8')
            encoding = 'ISO-8859-1'
        self.assertEqual(worker.decode_response(Response())['title'], self.payload['title'])


if __name__ == '__main__':
    unittest.main()
