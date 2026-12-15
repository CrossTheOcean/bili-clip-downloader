"""Time parsing and timestamped caption lookup for the agent."""
import html
import json
import math
import re
import unicodedata
from pathlib import Path
from media_ranges import Failure

def seconds(s):
    s = str(s).strip().replace(',', '.').replace('：',':')
    if not re.fullmatch(r'(?:\d+:){0,2}\d+(?:\.\d{1,6})?',s):
        raise Failure("时间格式应为 秒、分:秒 或 时:分:秒，可带小数。")
    nums = [float(i) for i in s.split(':')]
    if any(i >= 60 for i in nums[1:]):
        raise Failure("冒号后每一段应小于 60。")
    value = sum(x * 60**i for i,x in enumerate(nums[::-1]))
    if not math.isfinite(value) or value > 3600000:
        raise Failure("时间过大。")
    return round(value,6)

def stamp(x):
    t = round(x*1000)
    return f'{t//3600000:02}:{t//60000%60:02}:{t//1000%60:02}.{t%1000:03}'

def caption_file(name):
    path=Path(name).expanduser()
    if not path.is_file() or path.stat().st_size > 32*1024**2:
        raise Failure("字幕文件不存在或超过 32 MiB。")
    try:
        return path.read_text(encoding='utf-8-sig')
    except UnicodeError:
        raise Failure('无法解析字幕编码，请提供 UTF-8 字幕。') from None

def decode(text):
    text=text.strip('\ufeff \r\n\t')
    if text.startswith(('[','{')):
        data=json.loads(text)
        if isinstance(data,dict):
            data=data.get('body') or data.get('segments') or []
        for obj in data:
            yield (seconds(obj.get('from',obj.get('start'))),seconds(obj.get('to',obj.get('end'))),
                   obj.get('content') or obj.get('text') or '')
    else:
        for block in re.split(r'\n[ \t]*\n',text.replace('\r\n','\n').replace('\r','\n')):
            lines=block.splitlines()
            for i,line in enumerate(lines):
                m=re.fullmatch(r'\s*([\d:.,]+)\s*-->\s*([\d:.,]+).*',line)
                if m:
                    yield seconds(m[1]),seconds(m[2]),' '.join(lines[i+1:])
                    break
                if '-->' in line:
                    raise ValueError('invalid subtitle timing')

def clean(s):
    return ' '.join(html.unescape(re.sub('<[^>]*>',' ',s)).split())

def norm(s):
    return re.sub(r'[\W_]+','',unicodedata.normalize('NFKC',s).casefold())

def search(text,keywords,pad,limit,offset,duration=None):
    try:
        rows=[]
        for a,b,t in decode(text):
            line=clean(t)
            if b>a and line:
                rows.append((a,b,line))
        rows.sort()
    except (Failure,TypeError,ValueError,AttributeError,RecursionError):
        raise Failure('无法解析字幕。可用 SRT、VTT、B 站 JSON 或 Whisper segments。') from None
    if not rows:
        raise Failure("没有可用的带时间字幕。")
    q=[norm(t) for t in keywords]
    if any(not v for v in q):
        raise Failure("关键词不能为空。")
    items=[]
    words=[norm(t) for _,_,t in rows] if q else []
    for i,(a,b,t) in enumerate(rows):
        match=not q or any(k in words[i] for k in q)
        if not match and words[i]:
            joined=words[i]
            for j in range(i+1,min(i+3,len(rows))):
                if rows[j][0]-rows[j-1][1]>1.5:
                    break
                prev=len(joined)
                joined+=words[j]
                # Count only a match using both the first and last cue.
                # A complete phrase in a later cue gets its own result.
                if any(0<=joined.find(k,max(0,prev-len(k)+1))<len(words[i]) for k in q):
                    b=max(row[1] for row in rows[i:j+1])
                    t=' '.join(row[2] for row in rows[i:j+1])
                    match=True
                    break
        if not match:
            continue
        lo=max(0,a-pad)
        hi=min(duration,b+pad) if duration else b+pad
        items.append({'row':i+1,'start':stamp(a),'end':stamp(b),'text':t[:550],
                      'suggested':stamp(lo)+'-'+stamp(hi) if hi>lo else None})
    return {'total':len(items),'offset':offset,'next':offset+limit if len(items)>offset+limit else None,
            'candidates':items[offset:offset+limit]}
