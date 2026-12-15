"""Seekable, read-only HTTP ranges for FFmpeg. No URLs or cookies in process arguments."""
import contextlib
import ipaddress
import re
import secrets
import socket
import threading
import time
from http.client import HTTPException
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BLOCK = 192 * 1024
class Failure(Exception):
    pass

class SourceFailure(Failure):
    """Name lookup failed before reading media."""

class Retryable(Failure):
    '''A temporary transport failure. Never used for access, identity or quota errors.'''

class TransientRead(Retryable):
    """A transport interruption, distinct from a short or inconsistent response."""

class MediaFailure(Failure):
    pass

class TimingFailure(Failure):
    '''A timing failure can benefit from a bounded remux before trimming.'''

def validate(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("https", "http") or not p.hostname or p.username is not None or p.password is not None:
        raise Failure("仅支持公开 HTTP(S) 媒体地址。")
    if any(ord(c) < 32 for c in url) or "\\" in p.netloc:
        raise Failure("链接含有不允许的字符。")
    try:
        addrs = socket.getaddrinfo(p.hostname, p.port or 443, type=socket.SOCK_STREAM)
    except (ValueError, OSError):
        raise SourceFailure("已找到媒体链接，但无法解析下载服务器的地址。请稍后重试，无需更改清晰度。") from None
    for item in addrs:
        a = ipaddress.ip_address(item[4][0])
        if not a.is_global or a.is_multicast:
            raise Failure("不访问本机、内网或保留地址。")

class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate(newurl)
        if req.type == 'https' and not newurl.startswith('https://'):
            raise Failure("拒绝从 HTTPS 降到 HTTP。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

class Track:
    def __init__(self, url, headers, limit):
        validate(url)
        self.url = url
        self.headers = {k:v for k,v in headers.items()
                        if k.lower() in ('user-agent','referer','origin','accept-language')
                        and isinstance(v,str) and '\r' not in v and '\n' not in v}
        self.opener = urllib.request.build_opener(SafeRedirect())
        self.cache = OrderedDict()
        self.size = self.etag = self.error = None
        self.received = 0
        self.limit = limit
        self.lock = threading.Lock()
        self.seconds = 0.
        self.requests = 0
        self.wide = False
        self.probing = False
        self.late_read_errors = 0

    def start(self):
        if self.size is None:
            self.fetch(0,0)

    def stats(self):
        return dict(fetched_bytes=self.received,source_bytes=self.size,
                    requests=self.requests,late_read_errors=self.late_read_errors,read_seconds=round(self.seconds,3))

    def fetch(self, start, end):
        if self.limit and self.received + end - start + 1 > self.limit:
            raise Failure("达到设定的媒体传输上限，已停止。")
        if self.probing and self.received + end - start + 1 > 8*1024**2:
            raise Failure('仅探测媒体信息就需要超过 8 MiB，已停止。请检查索引或改用完整的本地素材。')
        hdr = dict(self.headers, Range=f'bytes={start}-{end}', **{'Accept-Encoding':'identity'})
        if self.etag:
            hdr['If-Range'] = self.etag
        req = urllib.request.Request(self.url, headers=hdr)
        before = time.monotonic()
        self.requests += 1
        try:
            with self.opener.open(req, timeout=40 if self.wide else 22) as r:
                if r.status != 206 or r.headers.get('Content-Encoding','identity') != 'identity':
                    raise Failure("来源不支持按范围读取，已停止，未改为整片下载。")
                m = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)',r.headers.get('Content-Range','').strip(),re.I)
                if not m or (int(m[1]),int(m[2])) != (start,end) or end >= int(m[3]):
                    raise Failure("服务器返回的字节范围与请求不符。")
                tag = r.headers.get('ETag','')
                if self.size is None:
                    self.size = int(m[3])
                    self.etag = tag if tag.startswith('"') else None
                if int(m[3]) != self.size or (self.etag and tag != self.etag):
                    raise Failure("来源在截取期间改变，请重新解析。")
                data = bytearray()
                while len(data) < end-start+1:
                    part = r.read(min(65536,end-start+1-len(data)))
                    if not part:
                        raise Retryable("分段响应提前结束，媒体数据不完整。")
                    self.received += len(part)
                    data.extend(part)
                return bytes(data)
        except urllib.error.HTTPError as exc:
            if exc.code in (408,500,502,503,504):
                raise TransientRead(f"媒体来源暂时不可用，HTTP {exc.code}。") from None
            raise Failure(f"媒体来源返回 HTTP {exc.code}，未改选低画质。") from None
        except TimeoutError:
            raise TransientRead("读取媒体分段时连接超时。") from None
        except (OSError, EOFError, HTTPException, ValueError):
            raise Retryable("读取媒体分段时连接异常，无法确认原因。") from None
        finally:
            self.seconds += time.monotonic()-before

    def chunk(self, offset, exported, continuing):
        # Small audio tracks should not incur video-sized read-ahead.
        block = BLOCK if self.size>=4*1024**2 else 48*1024
        n = offset // block
        with self.lock:
            if self.error:
                raise self.error
            if exported.is_set():
                return b''
            if n not in self.cache:
                # Group consecutive uncached blocks on recovery. Keep the same
                # source identity, cache, byte limit and accounting across attempts.
                last = n
                if self.wide and n and self.size > 24*block:
                    while last < n+5 and last+1 not in self.cache and (last+1)*block < self.size:
                        additional = min(self.size,(last+2)*block)-n*block
                        if self.limit and self.received + additional > self.limit:
                            break
                        last += 1
                try:
                    data = self.fetch(n*block,min(self.size,(last+1)*block)-1)
                except Exception as exc:
                    # Only a continuing read still in flight AFTER a clean FFmpeg
                    # exit can be proven unnecessary. Never forgive short data,
                    # denial, source changes, quotas, a first read or probe errors.
                    if continuing and exported.is_set() and isinstance(exc,TransientRead):
                        self.late_read_errors += 1
                        return b''
                    self.error = exc if isinstance(exc,Failure) else Failure('读取分段失败。')
                    raise self.error from None
                for i in range(n,last+1):
                    self.cache[i] = data[(i-n)*block:(i-n+1)*block]
                    if len(self.cache) > 64:
                        self.cache.popitem(last=False)
            self.cache.move_to_end(n)
            return self.cache[n][offset % block:]

class ReadRanges(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass
    def do_HEAD(self):
        self.respond(True)
    def do_GET(self):
        self.respond(False)
    def respond(self,head):
        tr = self.server.tracks.get(self.path)
        if not tr:
            return self.send_error(404)
        h = self.headers.get('Range')
        m = re.fullmatch(r'bytes=(\d+)-(\d*)',h or 'bytes=0-')
        if not m:
            return self.send_error(416)
        pos = start = int(m[1])
        end = min(tr.size-1, int(m[2]) if m[2] else tr.size-1)
        if pos > end:
            return self.send_error(416)
        try:
            self.connection.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,32768)
            self.send_response(206 if h else 200)
            if h:
                self.send_header('Content-Range',f'bytes {pos}-{end}/{tr.size}')
            self.send_header('Accept-Ranges','bytes')
            self.send_header('Content-Length',str(end-pos+1))
            self.send_header('Content-Type','video/mp4')
            self.end_headers()
            while not head and pos <= end:
                block = tr.chunk(pos,self.server.exported,pos>start)[:end-pos+1]
                if not block:
                    break
                self.wfile.write(block)
                pos += len(block)
        except (OSError,Failure):
            self.close_connection = True

class Server(ThreadingHTTPServer):
    daemon_threads = False
    def handle_error(self,*args):
        pass

@contextlib.contextmanager
def relay(streams,wide=False,probing=False,*,export=False):
    for track in streams:
        if track.error and not isinstance(track.error,Retryable):
            raise track.error
        track.error = None
        track.wide = wide
        track.probing = probing
        track.start()
    tracks = {'/'+secrets.token_hex(20)+'.mp4':t for t in streams}
    try:
        server = Server(('127.0.0.1',0),ReadRanges)
    except OSError:
        raise Failure("本地回环端口不可用，无法执行受控的分段读取。") from None
    server.tracks = tracks
    server.exported = threading.Event()
    with server:
        worker = threading.Thread(target=server.serve_forever,args=(0.05,),daemon=True)
        worker.start()
        try:
            yield [f'http://127.0.0.1:{server.server_port}{key}' for key in tracks]
            # Reached only when the exporter returned successfully, without
            # errors. Set the marker before shutdown joins in-flight reads.
            if export and not probing:
                server.exported.set()
        finally:
            server.shutdown()
            worker.join()
            server.server_close()  # Join active reads before accepting a clip.
            errors = [t.error for t in streams if t.error]
            if errors:
                raise next((e for e in errors if not isinstance(e,Retryable)),errors[0])
