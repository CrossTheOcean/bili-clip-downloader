"""Resolve only ordinary Bilibili submissions. Never return signed links to the caller."""
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
from media_ranges import Failure, MediaFailure, Retryable, TimingFailure

def tool(name):
    exe=shutil.which(name)
    for folder in ('/opt/homebrew/bin','/usr/local/bin'):
        if not exe and os.access(folder+'/'+name,os.X_OK):
            exe=folder+'/'+name
    if not exe:
        raise Failure('缺少 '+name+'，请先在本机安装。')
    return exe

def run(name,args,timeout=120,reason="媒体处理失败。"):
    try:
        cp=subprocess.run([tool(name),*args],stdin=subprocess.DEVNULL,capture_output=True,
                          encoding='utf-8',errors='replace',timeout=timeout,check=False)
    except subprocess.TimeoutExpired:
        raise Failure(name+' 超时，未将未完成的片段标为成功。') from None
    if cp.returncode:
        err=cp.stderr.lower()
        if 'non-monotonic dts' in err or 'non monotonically increasing dts' in err:
            raise TimingFailure('封装时遇到重复或倒退的时间戳。')
        if 'connection timed out' in err or 'connection reset' in err:
            raise Retryable('连接超时或中断。')

        for word,detail in [('403','来源拒绝访问'),('412','来源拒绝请求'),('429','请求频率受限'),
                            ('login required','需要有效的授权会话'),('no space left','磁盘空间不足'),
                            ('protocol not found','此 FFmpeg 缺少必要的协议支持'),
                            ('requested format is not available','指定规格不可用')]:
            if (re.search(r'\b(?:http(?: error)?|server returned)\s+'+word+r'\b',err)
                    if word.isdigit() else word in err):
                raise Failure(detail+'，操作已停止。') from None
        raise (MediaFailure if name=='ffmpeg' else Failure)(reason)
    return cp.stdout,cp.stderr

def identify(s):
    s=s.strip()
    if re.fullmatch(r'BV[A-Za-z\d]{10}|av\d+',s,re.I):
        s='https://www.bilibili.com/video/'+s
    u=urlsplit(s)
    drive=re.match(r'^[A-Za-z]:[\\/]',s)
    # FFmpeg receives absolute local paths. A colon in a bare filename
    # (e.g. lecture:12:30.mp4) must not turn it into a URL.
    if not u.scheme or drive or ('://' not in s and Path(s).expanduser().is_file()):
        path=Path(s).expanduser().resolve()
        if not path.is_file():
            raise Failure('本地文件不存在，请提供本地视频、普通 BV 链接或媒体直链。')
        return 'local',str(path),None,1
    if u.scheme not in ('http','https') or not u.hostname or u.username is not None:
        raise Failure('请使用本地文件或 HTTP(S) 链接。')
    if u.hostname in ('www.bilibili.com','m.bilibili.com','bilibili.com','b23.tv'):
        query=parse_qs(u.query,keep_blank_values=True)
        p=query.get('p',['1'])
        if len(p)!=1 or not re.fullmatch('[1-9][0-9]{0,5}',p[0]):
            raise Failure('分 P 参数错误。')
        if u.hostname=='b23.tv':
            if not re.fullmatch('/[A-Za-z0-9_-]+/?',u.path):
                raise Failure('短链接格式错误。')
            clean='https://b23.tv'+u.path
            if 'p' in query:
                return 'bili',clean+'?p='+p[0],None,int(p[0])
            return 'bili',clean,None,None
        m=re.fullmatch(r'/video/(BV[A-Za-z0-9]{10}|av[0-9]+)/?',u.path,re.I)
        if not m:
            raise Failure('仅支持普通投稿，不处理付费课程、番剧、直播或受保护的来源。')
        v=m[1]
        return 'bili',f'https://www.bilibili.com/video/{v}?p={p[0]}',v,int(p[0])
    if u.hostname.endswith('.bilibili.com') or not u.path.lower().endswith(('.mp4','.mov','.m4v')):
        raise Failure("请提供普通 B 站投稿、获准使用的 MP4/MOV 直链或本地文件。")
    return 'direct',s,None,None

def extract(url,expected,part,opts,subs=False):
    with tempfile.TemporaryDirectory(prefix="clip-auth-") as tmp:
        flags=['--ignore-config','--no-plugin-dirs','--no-playlist','--no-cache-dir',
               '--simulate','--dump-single-json','--socket-timeout','18','--retries','1',
               '--extractor-retries','1','--no-progress']
        if opts.cookies:
            auth=Path(opts.cookies).expanduser()
            if not auth.is_file():
                raise Failure('指定的站点 Cookie 文件不存在。')
            copy=Path(tmp)/'session.txt'
            shutil.copyfile(auth,copy)
            flags+=['--cookies',str(copy)]
        if subs:
            flags+=['--write-subs','--write-auto-subs','--sub-langs','all,-danmaku']
        raw,warnings=run('yt-dlp',flags+['--',url],115,
                         'B 站解析失败。请核对普通投稿网址、网络、授权或工具版本。')
    info=json.loads(raw)
    if re.search(r'only the preview|preview only|试看|trailer only',warnings,re.I):
        raise Failure("来源只提供预览，已停止。")
    vid=str(info.get('id',''))
    m=re.fullmatch(r'(BV[0-9a-zA-Z]{10})(?:_p([0-9]+))?',vid,re.I)
    if not m or info.get('_type','video')!='video' or info.get('is_live') or info.get('is_drm'):
        raise Failure('无法确认单个普通投稿，已停止。')
    if expected and expected.lower().startswith('bv') and expected[2:]!=m[1][2:]:
        raise Failure('返回的 BV 号不同，已停止。')
    if part and int(m[2] or 1)!=part:
        raise Failure('实际分 P 与要求不符。请使用包含 p 参数的原始长链接。')
    if info.get('availability') in ('premium_only','subscriber_only','needs_auth','private'):
        raise Failure('不处理受限或需要额外授权的内容。')
    return info

def subtitles(info,lang):
    choices=[]
    for field in ('subtitles','automatic_captions'):
        for key, entries in (info.get(field) or {}).items():
            if key.lower()=='danmaku' or (lang and key!=lang):
                continue
            tokens=re.split('[-_.]',key.lower())
            auto=field=='automatic_captions' or 'ai' in tokens or 'auto' in tokens
            rank=(auto,'zh' not in tokens,key)
            for e in entries or []:
                if not isinstance(e,dict) or e.get('ext') not in ('srt','vtt','json'):
                    continue
                text=e.get('data')
                if isinstance(text,str) and text.strip():
                    choices.append((rank,key,text))
    if not choices:
        raise Failure('没有可用的内嵌时间字幕。请提供匹配的 SRT、VTT、JSON 或时间范围。')
    _,key,text=min(choices,key=lambda c:c[0])
    return key,text

def dynamic_range(f):
    return str(f.get('dynamic_range') or 'UNKNOWN').strip().upper() or 'UNKNOWN'

def codec(t):
    k=str(t or '').lower().split('.')[0]
    return {'avc1':'h264','h265':'hevc','hev1':'hevc','hvc1':'hevc','av01':'av1',
            'mp4a':'aac','ec-3':'eac3','ac-3':'ac3','dvh1':'hevc','dvhe':'hevc'}.get(k,k)

SIZES={'720p':(1280,720),'1080p':(1920,1080),'1440p':(2560,1440),
       '4k':(3840,2160),'8k':(7680,4320)}

def dimensions_ok(w,h,want,exact=None):
    if exact:
        return tuple(sorted((w or 0,h or 0),reverse=True))==SIZES[exact]
    if not want:
        return True
    w,h=sorted((w or 0,h or 0),reverse=True)
    # Include widescreen and rotated material using the long side.
    return w>=SIZES[want][0]

def stream_list(info):
    video=[];audio=[]
    for f in info.get('formats') or []:
        if f.get('has_drm') or f.get('fragments') or not (f.get('url') or '').startswith(('http://','https://')):
            continue
        if f.get('protocol') not in ('https','http',None) or f.get('ext') not in ('mp4','m4a','mov',None):
            continue
        if f.get('vcodec')=='none' and f.get('acodec') not in (None,'none'):
            audio.append(f)
        elif f.get('vcodec')!='none' and all(type(f.get(k)) is int and f[k]>0 for k in ('width','height')):
            video.append(f)
    return video,audio

def brief(f):
    return {k:f[k] for k in ('format_id','width','height','fps','vcodec','acodec','dynamic_range',
            'tbr','vbr','abr','filesize','language') if f.get(k)!=None}

def declared(f):
    return f.get('vbr') or (f.get('tbr') if f.get('acodec')=='none' else None)

def select(info,opts):
    vs,aa=stream_list(info)
    viable=[f for f in vs if dimensions_ok(f.get('width'),f.get('height'),opts.size,opts.exact_size)
            and (not opts.fps or (f.get('fps') or 0)>=opts.fps-0.12)
            and (not opts.codec or codec(f.get('vcodec'))==opts.codec)
            and (not opts.video_id or str(f.get('format_id'))==opts.video_id)]
    if not viable:
        raise Failure('清单中无符合要求的可用 MP4 视频流。未降档。')
    def score(f):
        return f['width']*f['height'], f.get('fps') or 0
    top=max(map(score,viable))
    same=[f for f in viable if score(f)==top]
    ranges={dynamic_range(f) for f in same}
    if len(ranges)>1 and ranges!={'SDR','UNKNOWN'}:
        raise Failure('同档有不同动态范围，请先用 inspect 比较，再用 --video-id 锁定。')
    if len(same)>1 and any(not declared(f) for f in same):
        raise Failure('同规格候选缺少可比较的标称视频码率，请先检查清单并指定 --video-id。')
    v=max(same,key=lambda f:declared(f) or 0)
    if ranges=={'SDR','UNKNOWN'}:
        # Preserve normal ranking. Never silently assume that the winning
        # unlabelled stream is SDR or switch to a lower-rate alternative.
        v=dict(v,check_sdr=True)
    tracks=[v]
    if v.get('acodec')=='none':
        ax=[a for a in aa if (not opts.audio_id or str(a.get('format_id'))==opts.audio_id)]
        if not ax and not (opts.silent and not opts.audio_id):
            raise Failure("没有匹配的音轨，未输出无声替代品。")
        if ax:
            if not opts.audio_id and len({a.get('language') for a in ax})>1:
                raise Failure("存在多种语言，请用 --audio-id 锁定音轨。")
            tracks.append(max(ax,key=lambda a:(codec(a.get('acodec'))=='flac',a.get('abr') or a.get('tbr') or 0)))
    elif opts.audio_id:
        raise Failure('视频自带音轨，无法确认指定的独立音轨。')
    return [dict(f,http_headers={**(info.get('http_headers') or {}),**(f.get('http_headers') or {})}) for f in tracks]
