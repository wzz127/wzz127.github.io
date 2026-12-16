"""SSH worker, compatible with server Python 3.6. Draft-only; no publish API."""
import base64
import html
import io
import json
import re
import sys
from html.parser import HTMLParser
from urllib.parse import urlsplit


IMAGE_SRC = re.compile(r"""\s(?:data-)?src=["']([^"']+)["']""", re.I)
IMAGE_TAG = re.compile(r'<img\b[^>]*>', re.I)
IMAGE_ALT = re.compile(r'\salt="[^"]*"', re.I)


class ArticleText(HTMLParser):
    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.parts = []

    def handle_data(self, value):
        self.parts.append(value)


def normalized_text(content):
    parser = ArticleText()
    parser.feed(content)
    return re.sub(r'\s+', '', ''.join(parser.parts))


def decode_response(response):
    # WeChat may advertise ISO-8859-1 while actually returning UTF-8.
    return json.loads(response.content.decode('utf-8'))


def same_image_path(url, uploaded_path):
    # WeChat renders the /0 original as /640 in the draft editor.
    actual = urlsplit(url).path
    return (actual == uploaded_path or
            (uploaded_path.endswith('/0') and actual == uploaded_path[:-1] + '640'))


def run(payload, request, report):
    def read_article(media_id, expected=None):
        result = request('/cgi-bin/draft/get', body={'media_id': media_id})
        articles = result.get('news_item', [])
        if len(articles) != 1:
            raise RuntimeError('Expected one article; existing draft left unchanged')
        article = articles[0]
        # WeChat returns data-src for lazy-loaded images, sometimes together with src.
        images = IMAGE_TAG.findall(article['content'])
        sources = [[html.unescape(url) for url in IMAGE_SRC.findall(tag)] for tag in images]
        verified = (
            article['title'] == payload['title']
            and normalized_text(article['content']) == normalized_text(payload['article'])
            and article.get('author') == payload['author']
            and article.get('digest') == payload['digest']
            and article.get('content_source_url') == payload['source_url']
            and bool(article.get('thumb_media_id'))
            and len(images) == payload['image_count']
            and all(urls and all(re.match(r'https?://mmbiz\.(qpic|qlogo)\.cn/', url)
                                 for url in urls) for urls in sources)
        )
        if expected:
            verified = (verified and article['thumb_media_id'] == expected['thumb_media_id']
                        and len(images) == 1 and all(same_image_path(url, expected['image_path'])
                                                    for url in sources[0]))
        if not verified:
            report({'stage': 'readback_mismatch',
                    'same_title': article.get('title') == payload['title'],
                    'same_text': normalized_text(article['content']) == normalized_text(payload['article']),
                    'same_author': article.get('author') == payload['author'],
                    'same_digest': article.get('digest') == payload['digest'],
                    'same_link': article.get('content_source_url') == payload['source_url'],
                    'has_cover': bool(article.get('thumb_media_id')),
                    'expected_cover': not expected or article.get('thumb_media_id') == expected['thumb_media_id'],
                    'image_count': len(images)})
            raise RuntimeError('Draft readback differs; inspect the original ID before any further writes')
        return article

    def verify(media_id, expected=None):
        article = read_article(media_id, expected)
        event = {'stage': 'verified', 'title': article['title'], 'draft_media_id': media_id,
                 'verified': True, 'mode': 'draft', 'has_cover': True,
                 'body_images': payload['image_count'], 'source_url': article['content_source_url']}
        if expected:
            event['cover_check'] = expected
        report(event)

    def upload(asset):
        uploaded = request('/cgi-bin/material/add_material', params={'type': 'image'},
                           files={'media': (asset['name'], io.BytesIO(base64.b64decode(asset['data'])), asset['mime'])})
        if not uploaded.get('media_id') or not uploaded.get('url'):
            raise RuntimeError('Image upload incomplete; draft not written')
        report({'stage': 'image_uploaded', 'asset': asset['key'], 'media_id': uploaded['media_id']})
        return uploaded

    if payload['mode'] == 'verify':
        verify(payload['media_id'], payload.get('cover_check'))
        return
    offset, matches = 0, []
    while True:
        result = request('/cgi-bin/draft/batchget', body={'offset': offset, 'count': 20, 'no_content': 0})
        items = result.get('item', [])
        for item in items:
            if any(a.get('title') == payload['title'] for a in item.get('content', {}).get('news_item', [])):
                matches.append(item['media_id'])
        offset += len(items)
        if not items or offset >= result.get('total_count', 0):
            break
    report({'stage': 'inspect', 'api_access': True, 'total_drafts': result.get('total_count'),
            'matching_drafts': matches})
    if payload['mode'] == 'inspect':
        return
    if payload['mode'] == 'replace-cover':
        media_id = payload['media_id']
        if not media_id or matches != [media_id]:
            raise RuntimeError('Expected one matching draft with the original receipt ID')
        assets = payload['assets']
        if len(assets) != 1 or assets[0]['key'] != payload['cover_key'] or payload['image_count'] != 1:
            raise RuntimeError('Cover replacement requires one shared image')
        previous = payload.get('cover_check')
        if previous and previous['sha256'] == payload['cover_sha256']:
            verify(media_id, previous)
            return
        original = read_article(media_id, previous)
        uploaded = upload(assets[0])
        new_url = uploaded['url']
        if not re.match(r'https?://mmbiz\.(qpic|qlogo)\.cn/', new_url):
            raise RuntimeError('Unexpected material URL')
        expected = {'thumb_media_id': uploaded['media_id'], 'image_path': urlsplit(new_url).path,
                    'sha256': payload['cover_sha256']}
        # Do not replace edits made in the WeChat editor during the upload.
        current = read_article(media_id, previous)
        fields = ('title', 'author', 'digest', 'content_source_url', 'need_open_comment',
                  'only_fans_can_comment', 'show_cover_pic')
        if any(original.get(k) != current.get(k) for k in fields + ('content', 'thumb_media_id')):
            raise RuntimeError('Draft changed during upload; no update was sent')
        changed = {k: current[k] for k in fields if k in current}
        changed['thumb_media_id'] = uploaded['media_id']
        # Keep the editor's markup, including any custom paragraph formatting.
        new_alt = IMAGE_ALT.search(IMAGE_TAG.search(payload['article']).group())

        def replace_image(match):
            # Submit the normal src attribute as on draft creation, once per image.
            tag = IMAGE_SRC.sub('', match.group())
            tag = tag[:4] + ' src="' + html.escape(new_url, quote=True) + '"' + tag[4:]
            return IMAGE_ALT.sub(lambda m: new_alt.group(), tag) if new_alt else tag

        changed['content'] = IMAGE_TAG.sub(replace_image, current['content'], count=1)
        report({'stage': 'cover_pending', 'draft_media_id': media_id, 'mode': 'draft',
                'title': payload['title'], 'source_url': payload['source_url'], 'cover_check': expected})
        request('/cgi-bin/draft/update', body={'media_id': media_id, 'index': 0, 'articles': changed})
        verify(media_id, expected)
        return
    if payload['mode'] != 'create':
        raise RuntimeError('Unknown draft mode')
    if matches:
        if len(matches) != 1:
            raise RuntimeError('Multiple matching drafts; inspect manually before any changes')
        verify(matches[0])
        return
    article, media = payload['article'], {}
    for asset in payload['assets']:
        uploaded = upload(asset)
        media[asset['key']] = uploaded
        for source in asset['sources']:
            article = article.replace('src="' + html.escape(source, quote=True) + '"',
                                      'src="' + html.escape(uploaded['url'], quote=True) + '"')
    created = request('/cgi-bin/draft/add', body={'articles': [{
        'title': payload['title'], 'author': payload['author'], 'digest': payload['digest'],
        'content': article, 'content_source_url': payload['source_url'],
        'thumb_media_id': media[payload['cover_key']]['media_id'],
        'need_open_comment': 0, 'only_fans_can_comment': 0,
    }]})
    media_id = created['media_id']
    # Emit immediately: caller keeps this ID even if verification fails or SSH times out.
    report({'stage': 'created', 'title': payload['title'], 'draft_media_id': media_id, 'mode': 'draft'})
    verify(media_id)


def main():
    import fcntl
    import requests
    payload = json.load(sys.stdin)
    credentials = payload.pop('credentials')
    token = [None]

    def report(data):
        print(json.dumps(data, ensure_ascii=False), flush=True)

    def request(path, body=None, params=None, files=None):
        allowed = {'/cgi-bin/draft/get', '/cgi-bin/draft/batchget', '/cgi-bin/draft/update',
                   '/cgi-bin/draft/add', '/cgi-bin/material/add_material'}
        if path not in allowed:
            raise RuntimeError('Endpoint is outside draft-only scope')
        if token[0] is None:
            response = requests.post('https://api.weixin.qq.com/cgi-bin/stable_token', json={
                'grant_type': 'client_credential', 'appid': credentials['WECHAT_MP_APPID'],
                'secret': credentials['WECHAT_MP_SECRET'], 'force_refresh': False,
            }, timeout=30)
            data = decode_response(response)
            if not data.get('access_token'):
                raise RuntimeError('Token error: ' + json.dumps(data, ensure_ascii=False))
            token[0] = data['access_token']
        query = dict(params or {}, access_token=token[0])
        kwargs = {'params': query, 'timeout': 60}
        if files is not None:
            kwargs['files'] = files
        if body is not None:
            kwargs['data'] = json.dumps(body, ensure_ascii=False).encode('utf-8')
            kwargs['headers'] = {'Content-Type': 'application/json; charset=utf-8'}
        data = decode_response(requests.post('https://api.weixin.qq.com' + path, **kwargs))
        if data.get('errcode') not in (None, 0):
            raise RuntimeError('WeChat API error: ' + json.dumps(data, ensure_ascii=False))
        return data

    try:
        # Persistent empty lock only; secrets and token stay in process memory.
        with open('/tmp/ai-blog-wechat-draft.lock', 'a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            run(payload, request, report)
    except requests.RequestException as error:
        report({'error': type(error).__name__, 'message': 'Network failure; credential-bearing URL omitted. Inspect before retrying creation.'})
        return 2
    except Exception as error:
        report({'error': type(error).__name__, 'message': str(error)})
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
