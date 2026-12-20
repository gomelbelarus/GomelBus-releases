"""Local HTTP transport tests only; no production endpoints or credentials."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.error import HTTPError, URLError
from urllib.request import Request
from unittest.mock import patch
import requests
import unittest
from source_http import SourceHttpClient


class SourceHttpTests(unittest.TestCase):
    def setUp(self):
        self.calls=[]
        owner=self
        class Handler(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def do_POST(self):
                body=self.rfile.read(int(self.headers.get('Content-Length','0')))
                owner.calls.append((self.client_address,self.path,body))
                status=302 if self.path=='/redirect' else 500 if self.path=='/error' else 200
                raw=b'x'*100_000 if self.path=='/large' else b'{"ok":true}'
                self.send_response(status)
                if status==302:self.send_header('Location','/must-not-follow')
                self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
            def log_message(self,*unused):pass
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.worker=Thread(target=self.server.serve_forever,daemon=True);self.worker.start()
        self.client=SourceHttpClient()
    def tearDown(self):
        self.client.close();self.server.shutdown();self.server.server_close();self.worker.join()
    def request(self,path='/ok'):
        return Request('http://127.0.0.1:'+str(self.server.server_port)+path,data=b'{}',headers={'Content-Type':'application/json'})
    def test_two_requests_reuse_one_tcp_connection_without_changing_payload(self):
        for _ in range(2):
            with self.client.open(self.request())as r:self.assertEqual(b'{"ok":true}',r.read(100))
        self.assertEqual(2,len(self.calls));self.assertEqual(self.calls[0][0],self.calls[1][0])
        self.assertEqual(b'{}',self.calls[0][2])
    def test_http500_keeps_its_status_for_history_policy(self):
        with self.assertRaises(HTTPError)as caught:self.client.open(self.request('/error'))
        self.assertEqual(500,caught.exception.code);self.assertEqual(1,len(self.calls))
    def test_redirect_is_not_followed(self):
        with self.assertRaises(HTTPError)as caught:self.client.open(self.request('/redirect'))
        self.assertEqual(302,caught.exception.code);self.assertEqual(1,len(self.calls))
    def test_connection_timeout_is_not_retried(self):
        with patch.object(self.client.session,'request',side_effect=requests.ConnectTimeout)as request:
            with self.assertRaises(URLError):self.client.open(self.request())
            self.assertEqual(1,request.call_count)
        self.assertEqual(0,self.client.session.adapters['https://'].max_retries.total)
    def test_read_limit_is_respected(self):
        with self.client.open(self.request('/large'))as r:self.assertEqual(17,len(r.read(17)))
