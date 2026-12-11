"""Opt-in safe file inspection; does NOT intercept or re-encode existing streams."""
from __future__ import annotations
import asyncio
from dataclasses import dataclass
import json
import mimetypes
import os
from pathlib import Path
import re
import stat
import shutil
import subprocess
import tempfile
import zipfile

MAX_BYTES=20*1024*1024
MAGIC=(
 (b'\x89PNG\r\n\x1a\n','image/png'),(b'\xff\xd8\xff','image/jpeg'),
 (b'GIF87a','image/gif'),(b'GIF89a','image/gif'),
 (b'%PDF-','application/pdf'),(b'PK\x03\x04','application/zip'),
 (b'Rar!\x1a\x07','application/x-rar-compressed'),(b'7z\xbc\xaf\x27\x1c','application/x-7z-compressed'),
 (b'\x1f\x8b','application/gzip'),(b'ID3','audio/mpeg'),
 (b'OggS','application/ogg'),(b'fLaC','audio/flac'),(b'RIFF','application/riff'),
 (b'\x1aE\xdf\xa3','video/x-matroska'),(b'\x7fELF','application/x-executable'),
 (b'MZ','application/x-dosexec'),(b'SQLite format 3\x00','application/x-sqlite3'),
)
_ALLOWED_MEDIA={'image/png','image/jpeg','image/gif','image/webp','application/pdf','audio/mpeg',
                'audio/flac','application/ogg','video/mp4','video/x-matroska',
                'application/zip','application/x-rar-compressed','application/x-7z-compressed',
                'application/gzip','application/riff','application/octet-stream','text/plain',
                'application/x-sqlite3','application/x-executable','application/x-dosexec'}


def detect(head:bytes,filename:str='')->str:
    if head.startswith(b'RIFF') and head[8:12]==b'WEBP':return 'image/webp'
    if head.startswith(b'RIFF') and head[8:12]==b'WAVE':return 'audio/wav'
    for pattern,mime in MAGIC:
        if head.startswith(pattern):return mime
    if head.startswith(b'RIFF') and head[8:12]==b'WEBP':return 'image/webp'
    if len(head)>12 and head[4:8]==b'ftyp':return 'video/mp4'
    if head.startswith(b'RIFF') and head[8:12]==b'WAVE':return 'audio/wav'
    if head.startswith(b'<?xml') or head.startswith(b'<svg'):return 'image/svg+xml'
    if head and b'\0' not in head and all(x in (9,10,13) or 32<=x<=126 or x>=128 for x in head):
        return 'text/plain'
    return 'application/octet-stream'


def archive_check(path:Path)->dict:
    if not zipfile.is_zipfile(path):return {'archive':'unverified/non-zip'}
    with zipfile.ZipFile(path) as z:
        if len(z.infolist())>1000:return {'archive':'rejected: too many entries'}
        total=0
        for item in z.infolist():
            name=item.filename
            # zipfile decompression is NEVER attempted by this validator.
            if name.startswith('/') or re.match(r'^[A-Za-z]:',name) or '\\' in name or '..' in Path(name).parts:
                return {'archive':'rejected: path traversal'}
            if stat.S_ISLNK(item.external_attr>>16):
                return {'archive':'rejected: symlink entry'}
            total+=item.file_size
            if total>512*1024*1024:return {'archive':'rejected: expanded size'}
            if item.file_size>20*1024*1024 and item.file_size/max(1,item.compress_size)>100:
                return {'archive':'rejected: compression ratio'}
        return {'archive':'metadata-only safe','entries':len(z.infolist()),'expanded_bytes':total}


def inspect_local(path:Path)->dict:
    if path.is_symlink() or not path.is_file():raise ValueError('File is not a regular non-symlink path')
    size=path.stat().st_size
    with path.open('rb') as fp:head=fp.read(4096)
    mime=detect(head,path.name)
    out={'size_bytes':size,'signature_mime':mime,'status':'inspected'}
    if mime in ('application/x-dosexec','application/x-executable'):
        out['status']='executable: do not run'
    if mime=='application/zip':out.update(archive_check(path))
    return out


async def probe_media(path:Path,timeout=6)->dict:
    """Bounded ffprobe (no ffmpeg encode), with no file content included in output."""
    if not shutil.which('ffprobe'):return {'probe':'ffprobe not installed'}
    proc=await asyncio.create_subprocess_exec('ffprobe','-v','error','-show_entries',
            'format=duration,format_name:stream=codec_type,codec_name,width,height',
            '-of','json',str(path),stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
    try:stdout,_=await asyncio.wait_for(proc.communicate(),timeout)
    except asyncio.TimeoutError:
        proc.kill();await proc.communicate();return {'probe':'timeout'}
    if proc.returncode:return {'probe':'unsupported or malformed media'}
    try:
        parsed=json.loads(stdout[:30000]);streams=[]
        for row in parsed.get('streams',[])[:6]:
            streams.append({k:row[k] for k in ('codec_type','codec_name','width','height') if k in row})
        return {'probe':'ok','streams':streams,'format':str(parsed.get('format',{}).get('format_name',''))[:80],
                'duration':str(parsed.get('format',{}).get('duration',''))[:32]}
    except (ValueError,TypeError):return {'probe':'invalid metadata'}


def selected_telegram_file(msg):
    for type_name in ('document','video','animation','audio','voice','video_note','sticker'):
        obj=getattr(msg,type_name,None)
        if obj:return obj
    if msg.photo:return msg.photo[-1]
    return None


async def inspect_telegram_file(bot,message,workdir:Path,max_bytes=MAX_BYTES)->dict:
    obj=selected_telegram_file(message)
    if not obj:return {'status':'no supported attached file'}
    size=getattr(obj,'file_size',None)
    out={'telegram_type':type(obj).__name__,'declared_size_bytes':size,
         'filename_extension':Path(str(getattr(obj,'file_name','') or '')).suffix.lower()[:12]}
    if not isinstance(size,int) or size<0 or size>max_bytes:
        return {**out,'status':'metadata-only: size missing or above safe download limit'}
    workdir.mkdir(parents=True,exist_ok=True,mode=0o700)
    if workdir.is_symlink():raise OSError('Unsafe inspection directory')
    fd,name=tempfile.mkstemp(prefix='media53_',suffix='.bin',dir=workdir)
    os.close(fd)
    path=Path(name)
    try:
        file=await bot.get_file(obj.file_id,read_timeout=12)
        await asyncio.wait_for(file.download_to_drive(custom_path=path,read_timeout=30),timeout=45)
        actual=path.stat().st_size
        if actual>max_bytes:return {**out,'status':'oversize after download'}
        measured=await asyncio.to_thread(inspect_local,path)
        if measured['signature_mime'].startswith(('video/','audio/')) or measured['signature_mime']=='application/ogg':
            measured.update(await probe_media(path))
        return {**out,**measured}
    finally:
        path.unlink(missing_ok=True)
