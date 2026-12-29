# -*- coding: utf-8 -*-
"""Api._webapi / items / mkdir 契约测试：用只提供 .request 的 P115Client 形状假客户端，
防止再次出现误用 self.c.get/.post（P115Client 无此方法）导致线上全量接口报错而单测全绿的盲区。
"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync_direct as sd  # noqa: E402


class FakeP115ClientRequestOnly:
    """严格模仿 P115Client：只有 request()，没有 get()/post()。"""
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def request(self, url, method='GET', payload=None, **kw):
        self.calls.append((url, method, kw.get('params'), kw.get('data')))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class ApiWebapiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='apitest-')
        self.ckp = os.path.join(self.tmp, 'ck.json')
        with open(self.ckp, 'w', encoding='utf-8') as f:
            json.dump({'UID': '123', 'CID': 'abc'}, f)

    def _api(self, script):
        with mock.patch.object(sd, 'P115Client', side_effect=lambda ck: FakeP115ClientRequestOnly(script)):
            api = sd.Api(self.ckp, gap=0)
        return api

    def test_items_uses_client_request_and_parses_dict(self):
        api = self._api([{'state': True, 'count': 1, 'data': [{'n': 'A', 'cid': 11, 's': 10}]}])
        got = api.items(5)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]['n'], 'A')
        self.assertEqual(len(api.c.calls), 1)
        url, method, params, data = api.c.calls[0]
        self.assertTrue(url.endswith('/files'))
        self.assertEqual(method, 'GET')
        self.assertEqual(params['cid'], 5)

    def test_state_false_is_not_treated_as_empty_dir(self):
        api = self._api([{'state': False, 'errno': 990001, 'error': '登录超时'}])
        with self.assertRaises(RuntimeError):
            api.items(0)

    def test_non_list_data_raises(self):
        api = self._api([{'state': True, 'data': 'oops'}])
        with self.assertRaises(RuntimeError):
            api.items(0)

    def test_repeated_page_cursor_stops_without_infinite_loop(self):
        page = {'state': True, 'count': 999999, 'data': [{'n': 'x%d' % i, 'cid': 100 + i, 's': 1} for i in range(10)]}
        api = self._api([dict(page) for _ in range(600)])
        got = api.items(1, limit=10)
        self.assertEqual(len(got), 10)
        self.assertEqual(len(api.c.calls), 2)

    def test_http_405_dict_and_exception_raise_blocked(self):
        api = self._api([{'state': False, 'code': 405, 'error': 'method not allowed'}])
        with self.assertRaises(sd.Blocked):
            api.items(1)
        class HttpErr(Exception):
            status_code = 405
        api2 = self._api([HttpErr('waf')])
        with self.assertRaises(sd.Blocked):
            api2.items(1)

    def test_mkdir_post_form_and_fallback_lookup(self):
        api = self._api([{'state': False, 'errno': 20004, 'msg': '目录已存在'},
                         {'state': True, 'data': [{'n': 'sub', 'cid': 777}]}])
        cid = api.mkdir(3, 'sub')
        self.assertEqual(cid, 777)
        self.assertEqual(api.c.calls[0][1], 'POST')
        self.assertEqual(api.c.calls[0][3], {'pid': 3, 'cname': 'sub'})

    def test_mkdir_never_returns_zero_or_root(self):
        api = self._api([{'state': False}, {'state': True, 'data': []}])
        with self.assertRaises(RuntimeError):
            api.mkdir(9, 'nope')


if __name__ == '__main__':
    unittest.main()