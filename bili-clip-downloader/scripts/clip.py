#!/usr/bin/env python3
"""bili-clip-downloader: inspect, locate by timed text, or save verified excerpts."""
import argparse
import contextlib
import errno
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time

import captions
from media_ranges import Failure, MediaFailure, Retryable, SourceFailure, TimingFailure, Track, relay
import source

VERSION='1.1.1'

def size_arg(value):
    value=value.lower()
    return {'720':'720p','1080':'1080p','1440':'1440p','2160p':'4k','4320p':'8k'}.get(value,value)

def arguments(argv):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--version',action='version',version='bili-clip-downloader '+VERSION)
    p.add_argument('action',choices=('inspect','locate','plan','cut'))
    p.add_argument('input',help='BV, Bilibili URL, direct MP4 URL, local file or subtitle file')
    p.add_argument('--clip',action='append',default=[],metavar='START-END')
    p.add_argument('--mode',choices=('copy','precise'),default='copy')
    p.add_argument('--out',help='output folder')
    sizes=p.add_mutually_exclusive_group()
    sizes.add_argument('--size','--min-size', type=size_arg,choices=source.SIZES,help='minimum long-side class')
    sizes.add_argument('--exact-size',type=size_arg,choices=source.SIZES,help='exact standard dimensions, either orientation')
    p.add_argument('--speed-kib-s',type=float,help='estimated KiB/s instead of measuring transfer speed')
    p.add_argument('--fps',type=float,help='minimum input fps, allow 59.94 for 60')
    p.add_argument('--codec',choices=('h264','hevc','av1'),help='required input codec')
    p.add_argument('--video-id')
    p.add_argument('--audio-id')
    p.add_argument('--silent',action='store_true',help='accept verified silent sources')
    p.add_argument('--cookies',help='explicitly authorized site-only Netscape cookie file')
    p.add_argument('--track-mib',type=int,help='optional per-track transfer budget for the entire request')
    p.add_argument('--subs',help='matching local timed transcript for locate')
    p.add_argument('--lang',help='Bilibili subtitle key')
    p.add_argument('--query',action='append',default=[],help='literal phrase, repeat for synonyms (OR)')
    p.add_argument('--pad',type=float,default=0)
    p.add_argument('--limit',type=int,default=60)
    p.add_argument('--offset',type=int,default=0)
    o=p.parse_args(argv)
    if o.action=='cut' and (not o.clip or not o.out):
        p.error('cut needs --clip START-END and --out DIRECTORY')
    if o.action=='plan' and not o.clip:
        p.error('plan needs --clip START-END')
    if o.speed_kib_s is not None and not .001<=o.speed_kib_s<=1e10:
        p.error('invalid speed')
    if (not 1<=o.limit<=250 or o.offset<0 or not 0<=o.pad<=86400 or
       (o.track_mib is not None and o.track_mib<=0) or (o.fps is not None and not 0<o.fps<=1000)):
        p.error('invalid bounds')
    if o.action!='locate' and (o.query or o.subs or o.pad):
        p.error('use locate before cut to select a topic')
    return o

def ranges(items):
    spans=[]
    for s in items:
        e=re.split(r'\s*[-–—~至]\s*',s.strip())
        if len(e)!=2:
            raise Failure("每段都需要起止时间，如 12:30-13:40。")
        a,b=map(captions.seconds,e)
        if b<=a:
            raise Failure("终点必须晚于起点。")
        if (a,b) not in spans:
            spans.append((a,b))
    return spans

def probe(path,web=False):
    flags=['-protocol_whitelist','http,tcp' if web else 'file']
    if web:
        flags+=['-rw_timeout','30000000','-f','mov']
    else:
        flags+=['-format_whitelist','mov,matroska,webm,avi,flv,mpegts,mpeg,h264,hevc,asf,ogg']
    data,err=source.run('ffprobe',['-v','error',*flags,'-show_streams','-show_format','-of','json',str(path)],
                        reason='媒体探测失败，请检查格式、网络和片段是否完整。')
    if err.strip():
        raise Failure('媒体探测报告异常。')
    return json.loads(data)

def maintrack(d,t):
    return next((s for s in d.get('streams',[]) if s.get('codec_type')==t and
                 not s.get('disposition',{}).get('attached_pic')),None)

def fps(s):
    try:
        return float(Fraction(s.get('avg_frame_rate') or '0'))
    except (ValueError,ZeroDivisionError):
        return 0.

def length(d):
    v=maintrack(d,'video') or {}
    t=float(v.get('duration') or d['format'].get('duration') or 0)
    if not 0<t<3600000:
        raise Failure('未确认有限完整时长，无法核对片段范围。')
    return t

def spec(d):
    v=maintrack(d,'video')
    if not v:
        raise Failure('未找到视频轨。')
    if not all(type(v.get(k)) is int and v[k]>0 for k in ('width','height')):
        raise Failure('无法确认视频宽高，请检查片源或选择其他视频轨。')
    a=maintrack(d,'audio') or {}
    return dict(width=v.get('width'),height=v.get('height'),fps=round(fps(v),4),
        video=v.get('codec_name'),audio=a.get('codec_name'),channels=a.get('channels'),
        pixel_format=v.get('pix_fmt'),transfer=v.get('color_transfer'),duration=round(length(d),6))

def is_hdr(v):
    return (v.get('color_transfer') in ('smpte2084','arib-std-b67') or
            v.get('codec_tag_string') in ('dvh1','dvhe') or
            any('dovi' in str(x).lower() for x in v.get('side_data_list') or []))

def check_precise(v,manifest=False):
    """Reject known incompatibilities early. Confirm bit depth on the real stream."""
    if v['width']%2 or v['height']%2:
        raise Failure('精确模式需要偶数宽高。请先使用原编码模式。')
    pixel=v.get('pix_fmt') or v.get('pixel_format') or ''
    depth=str(v.get('bits_per_raw_sample') or v.get('bit_depth') or 0)
    if (is_hdr(v) or source.dynamic_range(v) not in ('SDR','UNKNOWN') or
        str(v.get('vcodec') or '').lower().startswith(('dvhe','dvh1')) or
        re.search(r'10|12|14|16|p9|rgb48|rgba64',pixel) or
        (depth.isdecimal() and int(depth)>8)):
        raise Failure('精确模式会改变 HDR 或高位深信号，请使用原编码模式。')
    if not manifest and not pixel:
        raise Failure('无法确认像素格式和位深，精确模式已停止。可使用原编码模式。')

def verify_source(metas,o,selected):
    s=spec(metas[0])
    v=maintrack(metas[0],'video')
    audio=maintrack(metas[-1],'audio')
    if not audio and not o.silent:
        raise Failure("来源没有可确认的音轨。确认原片无声后才可用 --silent。")
    if not source.dimensions_ok(s['width'],s['height'],o.size,o.exact_size) or (o.fps and s['fps']<o.fps-.12) or (o.codec and s['video']!=o.codec):
        raise Failure('媒体轨道达不到指定的尺寸、帧率或编码要求，未降档。')
    if selected:
        f=selected[0]
        if f.get('check_sdr'):
            standard=v.get('color_transfer') in ('bt709','smpte170m','bt470bg','bt470m','iec61966-2-1')
            if is_hdr(v) or (source.dynamic_range(f)=='UNKNOWN' and not standard):
                raise Failure('同档中有未标明动态范围的视频，实测无法确认 SDR。请用 inspect 比较并指定 --video-id。')
        if ((f.get('width'),f.get('height')) != (s['width'],s['height']) or
            (f.get('vcodec') and source.codec(f['vcodec'])!=s['video']) or
            (f.get('fps') and abs(f['fps']-s['fps'])>max(0.2,0.015*f['fps']))):
            raise Failure("所选视频与实际流不一致，已停止。")
        ac=source.codec(selected[-1].get('acodec'))
        if ac and ac!='none' and (not audio or audio['codec_name']!=ac):
            raise Failure('实际音轨与预选音轨不一致。')
        if len(selected)==2:
            s.update(audio=audio['codec_name'],channels=audio.get('channels'))
    if o.mode=='precise':
        check_precise(v)
    return s

def verify(path,span,orig,mode):
    d=probe(path)
    actual=spec(d)
    v=maintrack(d,'video')
    a=maintrack(d,'audio')
    if actual['width']!=orig['width'] or actual['height']!=orig['height']:
        raise Failure('成片尺寸与输入不符。')
    if bool(a)!=bool(orig['audio']):
        raise Failure('音轨数量检查未通过。')
    if mode=='copy':
        for k in ('video','audio','channels','transfer','pixel_format'):
            if orig[k] and actual[k]!=orig[k]:
                raise Failure('原编码核验未通过，字段 '+k)
    want=span[1]-span[0]
    frametime=1/(orig['fps'] or 24)
    tol=max(.055,frametime*1.6) if mode=='precise' else max(.16,frametime*4.5)
    for t in [v]+([a] if a else []):
        if not t.get('duration') or abs(float(t['duration'])-want)>tol or abs(float(t.get('start_time') or 0))>tol:
            raise TimingFailure("成片轨道时长或起始偏差超限。")
    if orig['fps'] and want>2 and abs(orig['fps']-actual['fps'])>max(1,orig['fps']*.05):
        raise Failure('成片平均帧率偏差过大。')
    # The null muxer otherwise rounds distinct VFR frames to the same tick.
    # Use a fine clock for validation only. Never rewrite the delivered video here.
    progress,err=source.run('ffmpeg',['-v','error','-nostdin','-xerror','-progress','pipe:1','-nostats',
                '-protocol_whitelist','file','-i',str(path),'-map','0:v:0','-map','0:a:0?',
                '-fps_mode','passthrough','-enc_time_base:v','1:1000000','-f','null','-'],max(180,want*4),reason='成片全段解码失败，未交付。')
    frames=re.findall(r'^frame=\s*(\d+)',progress,re.M)
    if err.strip():
        if 'non monotonically increasing dts' in err.lower() or 'non-monotonic dts' in err.lower():
            raise TimingFailure('验收时发现视频时间戳冲突。')
        raise MediaFailure('全段解码发现音画数据异常，无法确认成片完整。')
    if not frames or int(frames[-1])<1:
        raise MediaFailure('全段解码未得到画面帧，无法确定是数据问题还是格式问题。')
    if a:
        actual['audio_duration']=round(float(a['duration']),6)
    actual.update(decoded_frames=int(frames[-1]),video_delta_s=round(actual['duration']-want,6),
                  tolerance_s=round(tol,5),decode_checked=True)
    pkt,scan_errors=source.run('ffprobe',['-v','error','-protocol_whitelist','file','-select_streams','v:0',
        '-show_entries','packet=pts_time,duration_time,size,flags','-of','compact=p=0',str(path)],max(90,want),
        reason='无法核对视频数据包。')
    if scan_errors.strip():
        raise MediaFailure('核对视频时间戳时发现媒体错误。')
    visible=0
    last_pts=last_duration=None
    earliest=0.
    unknown=False
    for line in pkt.splitlines():
        if 'size=' not in line:
            continue
        fields=dict(p.split('=',1) for p in line.split('|') if '=' in p)
        if fields.get('pts_time','N/A')=='N/A':
            unknown=True
            continue
        absolute=float(fields['pts_time'])
        pts=absolute-float(v.get('start_time') or 0)
        earliest=min(earliest,pts)
        if 'D' in fields.get('flags',''):
            continue
        # Decode order and presentation order can disagree for B frames.
        # Inspect the latest presentation time, not the last packet in the file.
        if last_pts is None or absolute>last_pts:
            last_pts=absolute
            dt=fields.get('duration_time')
            last_duration=float(dt) if dt and dt!='N/A' else None
        if 0<=pts<actual['duration']:
            visible+=int(fields['size'])
    actual['video_preroll_s']=round(-earliest,6) if earliest<0 else 0.0
    if last_pts is not None and not unknown:
        actual['last_video_pts_s']=round(last_pts,6)
        if last_pts>want+tol:
            raise TimingFailure('末帧时间超出允许的切点偏差。')
        outside=last_pts>=want-0.000001
        if last_duration and last_duration>0:
            delta=round(last_pts+last_duration-want,6)
            actual['video_packet_end_delta_s']=delta
            outside=outside or abs(delta)>frametime+0.00001
        if outside:
            actual['boundary_note']='末尾视频包与请求切点有偏差。请核对最后几帧。'
    if visible and not unknown:
        actual['visible_video_kbps']=round(visible*8/actual['duration']/1000,3)
    actual.update(bytes=path.stat().st_size,sha256=digest(path))
    return actual

def digest(path):
    sha=hashlib.sha256()
    with open(path,'rb') as file:
        for chunk in iter(lambda:file.read(1024**2),b''):
            sha.update(chunk)
    return sha.hexdigest()

def render(inputs,metas,orig,span,mode,path,web):
    dur=span[1]-span[0]
    stop=None
    if mode=='copy' and orig['fps']:
        delay=(maintrack(metas[0],'video').get('has_b_frames') or 0)/orig['fps']
        if 0 < delay < dur/2 and (len(inputs)==2 or not web):
            stop=dur-delay
            if len(inputs)==1 and orig['audio']:
                inputs=inputs*2
                metas=metas*2
    args=input_args(inputs,metas,span[0],web,stop)+map_args(inputs,metas,orig,dur)
    if mode=='copy':
        args+=['-c','copy']
    else:
        args+=['-noautoscale','-c:v','libx264','-preset','medium','-crf','17','-fps_mode','passthrough','-enc_time_base:v','1:90000',
               '-c:a','aac','-b:a','256k']
    _,err=source.run('ffmpeg',args+['-movflags','+faststart','-use_editlist','1',str(path)],
            max(240,6*dur),reason='保存失败，可能是传输异常或编码与 MP4 不兼容。未自动转码。')
    if err.strip():
        if 'non-monotonic dts' in err.lower() or 'non monotonically increasing dts' in err.lower():
            raise TimingFailure('封装时出现时间戳冲突。')
        raise MediaFailure('封装遇到媒体错误，未交付。')

def short_name(x):
    return (re.sub(r'[^\w.-]+','_',x)[:42].strip('._') or 'clip')

@contextlib.contextmanager
def place(src,dst,expected):
    """Never replace an existing path. Roll back only our own directory entry."""
    created=None
    try:
        try:
            identity=src.stat()
            os.link(src,dst)
            created=identity
        except OSError as exc:
            unsupported={'ENOSYS','ENOTSUP','EOPNOTSUPP','EPERM','EXDEV','EINVAL'}
            if (errno.errorcode.get(exc.errno) not in unsupported and
                getattr(exc,'winerror',None) not in (1,50)):
                raise
            # Some removable/network volumes lack hard links. Make an
            # exclusive copy and read it back before publishing the receipt.
            with src.open('rb') as inp, dst.open('xb') as out:
                created=os.fstat(out.fileno())
                shutil.copyfileobj(inp,out,1024**2)
                out.flush()
                os.fsync(out.fileno())
            if digest(dst)!=expected:
                raise Failure('保存后的文件校验不一致，已停止交付。')
        yield
    except BaseException:
        if created is not None:
            with contextlib.suppress(FileNotFoundError):
                if os.path.samestat(created,dst.lstat()):
                    dst.unlink()
        raise

def publish(path,report,record):
    note=path.with_suffix('.json')
    try:
        data=(json.dumps(record,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode('utf-8')
        note.write_bytes(data)
        with place(path,report,record['result']['sha256']):
            with place(note,report.with_suffix('.json'),hashlib.sha256(data).hexdigest()):
                pass
    except FileExistsError:
        raise Failure("同名文件已存在，已保留旧文件。请更换输出目录。") from None
    except OSError as exc:
        if exc.errno in (errno.ENOSPC,errno.EFBIG):
            raise Failure('剩余空间不足或文件超过该磁盘的大小限制，请更换输出目录。') from None
        raise Failure('无法安全写入，请检查目录权限和可用空间，或改用本地目录。') from None

def estimate(orig,spans,tracks,speed):
    """Estimate media payload, not an upper bound or a deadline."""
    if not tracks:
        return dict(network=False,estimated_media_bytes=0,estimated_transfer_s=0)
    duration=sum(b-a for a,b in spans)
    size=sum(t.size for t in tracks)
    seconds=sum(t.seconds for t in tracks)
    measured=sum(t.received for t in tracks)/seconds/1024 if seconds else None
    rate=speed or measured
    amount=round(size*duration/orig['duration'])
    return dict(network=True,full_source_bytes=size,estimated_media_bytes=amount,
                speed_source='given' if speed else 'probe',kib_per_s=round(rate,2) if rate else None,
                estimated_transfer_s=round(amount/1024/rate,2) if rate else None,
                note='按全片均值粗估，不含索引、缓冲、重试及本地处理。实际流量受场景和网络影响。')

def track_stats(tracks):
    return [t.stats() for t in tracks]

@contextlib.contextmanager
def attempt(log,stage,tracks,**extra):
    item=dict(stage=stage,**extra)
    before=[t.received for t in tracks]
    prev_late=sum(t.late_read_errors for t in tracks)
    clock=time.monotonic()
    log.append(item)
    try:
        yield
        item['ok']=True
    except Failure as exc:
        item.update(ok=False,error=str(exc),category=category(exc))
        raise
    finally:
        late=sum(t.late_read_errors for t in tracks)-prev_late
        if late:
            item['late_read_errors']=late
        item.update(elapsed_s=round(time.monotonic()-clock,3),
                    fetched_bytes=[t.received-n for t,n in zip(tracks,before)])

def category(exc):
    if isinstance(exc,SourceFailure):
        return 'dns'
    if isinstance(exc,Retryable):
        return 'transfer'
    if isinstance(exc,TimingFailure):
        return 'timing'
    if isinstance(exc,MediaFailure):
        return 'media'
    return 'stop'

def input_args(inputs,metas,at,web,stop=None):
    args=['-v','error','-nostdin','-xerror','-n']
    for num,url in enumerate(inputs):
        if web:
            args+=['-rw_timeout','55000000','-protocol_whitelist','http,tcp','-f','mov']
        else:
            args+=['-protocol_whitelist','file','-format_whitelist','mov,matroska,webm,avi,flv,mpegts,mpeg,h264,hevc,asf,ogg']
        args+=['-ss',f'{at:.6f}']
        if num==0 and stop:
            args+=['-t',f'{stop:.6f}']
        args+=['-i',str(url)]
    return args

def map_args(inputs,metas,orig,duration):
    out=['-t',f'{duration:.6f}','-map','0:'+str(maintrack(metas[0],'video')['index'])]
    if orig['audio']:
        out+=['-map',str(len(inputs)-1)+':'+str(maintrack(metas[-1],'audio')['index'])]
    return out+['-map_metadata','-1','-map_chapters','-1','-sn','-dn']

def get_window(inputs,metas,orig,lo,hi,path):
    # Keep the edit list, so that keyframes preceding the selected time
    # are available to decoders but do not shift the visible time origin.
    args=input_args(inputs,metas,lo,True)+map_args(inputs,metas,orig,hi-lo)
    _,err=source.run('ffmpeg',args+['-c','copy','-movflags','+faststart',
        '-use_editlist','1',str(path)],max(240,6*(hi-lo)),reason='读取目标附近的片段失败。')
    if err.strip():
        raise MediaFailure('取得的临时片段存在封装错误。')

def check_window(path,orig):
    meta=probe(path)
    for kind in (['video','audio'] if orig['audio'] else ['video']):
        stream=maintrack(meta,kind)
        if not stream or stream.get('codec_name')!=orig[kind]:
            raise Failure('临时片段出现缺轨或编码变化。')
        if abs(float(stream.get('start_time') or 0))>.16:
            raise TimingFailure('无法确认临时片段的时间起点。')
    return meta

def take_clip(url,tracks,metas,orig,span,mode,tmp,history):
    web=bool(tracks)
    branch='direct' if web else 'local'
    path=tmp/'direct.mp4'
    try:
        with attempt(history,branch,tracks,mode=mode):
            with (relay(tracks,export=True) if web else contextlib.nullcontext([url])) as inputs:
                render(inputs,metas,orig,span,mode,path,web)
            stats=verify(path,span,orig,mode)
        return path,stats,branch
    except (Retryable,TimingFailure,MediaFailure):
        if not web:
            raise
    # One recovery attempt only. Do not expand a near-full request into
    # a full-length fallback and never reset a per-track budget.
    start,end=span
    lo=round(max(0.,start-min(8.,max(1.,(end-start)*.08),start/2)),6)
    hi=round(min(orig['duration'],end+min(15.,max(2.,(end-start)*.14),max(0.,orig['duration']-end)/2)),6)
    if lo==0 and hi>=orig['duration']-.001:
        raise Failure('备用区间会覆盖整片，已停止。')
    window=tmp/'window.mp4'
    with attempt(history,'window',tracks,mode='copy',source_span_s=[lo,hi]):
        with relay(tracks,wide=True,export=True) as inputs:
            get_window(inputs,metas,orig,lo,hi,window)
        local=check_window(window,orig)
        if length(local)+.16<end-lo:
            raise TimingFailure('临时片段没有覆盖要求的终点。')
    path=tmp/'trim.mp4'
    sub=(round(start-lo,6),round(end-lo,6))
    with attempt(history,'trim',tracks,mode=mode,window_span_s=list(sub)):
        render([window],[local],orig,sub,mode,path,False)
        stats=verify(path,sub,orig,mode)
    return path,stats,'window'

def process(o):
    spans=ranges(o.clip)
    if o.action=='locate' and (o.subs or (not o.input.startswith(('https://','http://')) and
            Path(o.input).suffix.lower() in ('.srt','.vtt','.json'))):
        return captions.search(captions.caption_file(o.subs or o.input),o.query,o.pad,o.limit,o.offset)
    kind,url,expected,part=source.identify(o.input)
    info={};selected=[]
    if kind=='bili':
        info=source.extract(url,expected,part,o,subs=o.action=='locate')
        if o.action=='locate':
            key,text=source.subtitles(info,o.lang)
            return captions.search(text,o.query,o.pad,o.limit,o.offset,info.get('duration')) | {'id':info['id'],'lang':key}
        if o.action=='inspect':
            v,a=source.stream_list(info)
            return dict(id=info['id'],title=info.get('title'),duration=info.get('duration'),
                  videos=list(map(source.brief,v)),audios=list(map(source.brief,a)),unit='kb/s, declared only')
        selected=source.select(info,o)
        base=short_name(info['id'])
    else:
        if o.action=='locate':
            if kind=='local':
                for ext in ('.srt','.vtt','.json'):
                    f=Path(url).with_suffix(ext)
                    if f.is_file():
                        return captions.search(captions.caption_file(f),o.query,o.pad,o.limit,o.offset)
            raise Failure('需要相应字幕或带时间的转录。请用 --subs，或直接指定时间。')
        if o.audio_id or o.video_id:
            raise Failure('此输入不提供 B 站格式编号。')
        base=short_name(Path(url).stem) if kind=='local' else 'remote'
    tracks=[]
    history=[]
    common=dict(version=VERSION,source_kind=kind,id=base,selected=list(map(source.brief,selected)),
                requirements=dict(min_size=o.size,exact_size=o.exact_size,min_fps=o.fps,codec=o.codec))
    if kind=='bili':
        num=info['id'].lower().partition('_p')[2]
        common.update(part=int(num or 1),source_url='https://www.bilibili.com/video/'+info['id'][:12]+'/?p='+(num or '1'))
    # With a known rate, the manifest suffices to quote a Bilibili transfer.
    # This estimate is not a probe of whether the media hosts are reachable.
    if selected and o.mode=='precise':
        check_precise(selected[0],manifest=True)
    if o.action=='plan' and selected and o.speed_kib_s and info.get('duration'):
        if any(b>info['duration']+.001 for a,b in spans):
            raise Failure('请求越界，请检查原片时长和分 P。')
        rates=[f.get('tbr') or f.get('vbr') or f.get('abr') for f in selected]
        if all(rates):
            bps=sum(rates)*1000/8
            amount=round(bps*sum(b-a for a,b in spans))
            quote=dict(network=True,full_source_bytes=round(bps*info['duration']),
                estimated_media_bytes=amount,speed_source='given',kib_per_s=o.speed_kib_s,
                estimated_transfer_s=round(amount/1024/o.speed_kib_s,2),
                note='仅按清单估算，未连接媒体服务器，实际音画规格和可截取性待核实。')
            return dict(**common,ok=True,mode=o.mode,source_check='manifest_only',
                        requested_s=spans,estimate=quote,steps=[],transfers=[])
    try:
        if kind!='local':
            try:
                for f in selected or [{'url':url}]:
                    tracks.append(Track(f['url'],f.get('http_headers') or {},(o.track_mib or 0)*1024**2))
            except Failure as exc:
                history.append(dict(stage='connect',ok=False,error=str(exc),category=category(exc)))
                raise
        for wide in (False,True):
            try:
                with attempt(history,'probe_retry' if wide else 'probe',tracks):
                    with (relay(tracks,wide,probing=True) if tracks else contextlib.nullcontext([url])) as inputs:
                        metas=[probe(u,bool(tracks)) for u in inputs]
                break
            except Retryable:
                if wide or not tracks:
                    raise
        if o.action=='inspect':
            return spec(metas[0])
        orig=verify_source(metas,o,selected)
        if info.get('duration') and abs(info['duration']-orig['duration'])>max(2,orig['duration']*.01):
            raise Failure('视频流与投稿时长不符，可能为预览或其他分 P。')
        if any(b>orig['duration']+.001 for a,b in spans):
            raise Failure('请求越界，实际视频时长为 '+captions.stamp(orig['duration']))
        common.update(input_spec=orig,estimate=estimate(orig,spans,tracks,o.speed_kib_s))
        if o.action=='plan':
            return dict(**common,ok=True,mode=o.mode,source_check='probed',
                        requested_s=spans,steps=history,transfers=track_stats(tracks))
        return save_clips(o,url,spans,tracks,metas,common,history)
    except Failure as exc:
        exc.context=dict(**common,steps=getattr(exc,"failed_steps",history),transfers=track_stats(tracks),category=category(exc))
        raise

def save_clips(o,url,spans,tracks,metas,common,setup):
    folder=Path(o.out).expanduser().resolve()
    folder.mkdir(parents=True,exist_ok=True)
    results=[]; failures=[]
    for span in spans:
        times=[captions.stamp(x) for x in span]
        name=common['id']+'_'+'-'.join(t.replace(':','') for t in times)+'_'+o.mode
        dest=folder/(name+'.mp4')
        history=list(setup)
        try:
            if os.path.lexists(dest) or os.path.lexists(dest.with_suffix('.json')):
                raise Failure("已存在同名结果，保留旧文件。请另选目录。")
            with tempfile.TemporaryDirectory(prefix='.clipping-',dir=folder) as tmp:
                path,stats,method=take_clip(url,tracks,metas,common['input_spec'],span,o.mode,Path(tmp),history)
                record=dict(**common,requested=times,requested_s=list(span),mode=o.mode,method=method,
                    reencoded=any(s.get('mode')=='precise' and s.get('ok') for s in history),
                    history_scope='from_supplied_input',steps=history,transfers=track_stats(tracks),
                    transfer_scope='cumulative_request',result=stats,output=dest.name)
                publish(path,dest,record)
                results.append(dict(clip=str(dest),receipt=str(dest.with_suffix('.json')),**record))
        except Failure as exc:
            if len(spans)==1 and any(t.error and not isinstance(t.error,Retryable) for t in tracks):
                exc.failed_steps=history
                raise
            failed=dict(requested=times,error=str(exc),category=category(exc),steps=history)
            if isinstance(exc,TimingFailure) and o.mode=='copy':
                failed['next']='原编码无法通过时间检查。请先确认是否允许重新编码，获准后才可使用 precise。'
            failures.append(failed)
    return dict(**common,ok=not failures,clips=results,failed=failures,transfers=track_stats(tracks))

def main():
    try:
        result=process(arguments(sys.argv[1:]))
    except Failure as e:
        result={'ok':False,'error':str(e),**getattr(e,'context',{})}
    except (ValueError,KeyError,TypeError,OverflowError,UnicodeError,IndexError):
        result={'ok':False,'error':'无法核对来源或时间数据，请检查视频格式和字幕。'}
    except OSError:
        result={'ok':False,'error':'访问文件或网络失败，请检查目录权限、可用空间和连接。'}
    result.setdefault('version',VERSION)
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    return 0 if result.get('ok',True) else 2

if __name__=='__main__':
    sys.exit(main())
