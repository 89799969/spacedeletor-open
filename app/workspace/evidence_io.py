"""Bounded reads for ordinary scan evidence, separate from artifact hashing."""
import hashlib
import json
import os
import stat

MAX_EVIDENCE_BYTES=64*1024*1024
MAX_CONTEXT_FILE_BYTES=8*1024*1024
MAX_JSON_BYTES=1024*1024
CHUNK_BYTES=64*1024
MAX_JSON_DEPTH=64
MAX_CONTEXT_HASH_OBSERVATIONS=4096


def decode_json(raw):
    depth,in_string,escaped=0,False,False
    for value in raw:
        if in_string:
            if escaped: escaped=False
            elif value==92: escaped=True
            elif value==34: in_string=False
        elif value==34:
            in_string=True
        elif value in (91,123):
            depth+=1
            if depth>MAX_JSON_DEPTH:
                raise ValueError('项目 JSON 清单嵌套超过 64 层，保留')
        elif value in (93,125):
            depth-=1
    return json.loads(raw.decode('utf-8-sig'))


class EvidenceReadLimit(ValueError):
    def __init__(self,message,code):
        super().__init__(message)
        self.code=code


class EvidenceChanged(ValueError):
    pass


class EvidenceReadBudget:
    def __init__(self,limit=MAX_EVIDENCE_BYTES):
        if type(limit) is not int or limit<0:
            raise ValueError('Invalid evidence byte budget')
        self.limit,self.used=limit,0

    def require(self,amount):
        if amount>self.limit-self.used:
            raise EvidenceReadLimit('本轮项目证据读取额度不足；可单独尝试核验，仍超限时需人工处理','EVIDENCE_TOTAL_LIMIT')


def identity(info):
    return info.st_dev,info.st_ino,info.st_mode,info.st_size


def signature(info):
    return identity(info)+(info.st_mtime_ns,info.st_ctime_ns)


class ContextHashObservations:
    """Bounded scan-local observations, never execution authorization.

    Metadata equality permits reuse of an earlier observation, not a claim
    that bytes are fresh. Execution must use an uncached reader.
    """
    def __init__(self,limit=MAX_CONTEXT_HASH_OBSERVATIONS):
        if type(limit) is not int or limit<0:
            raise ValueError('Invalid context observation limit')
        self.limit=limit
        self.entries={}
        self.hits=self.misses=0

    def lookup(self,path,max_bytes):
        info=path.lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info,'st_file_attributes',0)&0x400):
            raise EvidenceChanged('项目证据不是普通文件或包含链接，保留')
        if info.st_size>max_bytes:
            raise EvidenceReadLimit('单份项目证据超过读取上限，保留并需人工核验','EVIDENCE_FILE_LIMIT')
        previous=self.entries.get(path)
        if previous is not None and previous[0]==signature(info):
            self.hits+=1
            return previous[1]
        self.misses+=1
        self.entries.pop(path,None)
        return None

    def remember(self,path,observed_signature,digest):
        if len(self.entries)<self.limit:
            self.entries[path]=(observed_signature,digest)


class EvidenceReader:
    def __init__(self,budget=None,control=None):
        self.budget=budget if budget is not None else EvidenceReadBudget()
        self.control=control

    def checkpoint(self):
        if self.control:
            self.control.checkpoint()

    def _read(self,path,*,max_bytes=None,prefix=None,offset=None,hash_only=False,capture_signature=False,tail=False):
        self.checkpoint()
        before=path.lstat()
        if (not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
                or getattr(before,'st_file_attributes',0)&0x400):
            raise EvidenceChanged('项目证据不是普通文件或包含链接，保留')
        with path.open('rb') as stream:
            opened=os.fstat(stream.fileno())
            if identity(opened)!=identity(before):
                raise EvidenceChanged('项目证据在打开时已变化，保留')
            if max_bytes is not None and opened.st_size>max_bytes:
                raise EvidenceReadLimit('单份项目证据超过读取上限，保留并需人工核验','EVIDENCE_FILE_LIMIT')
            if offset is not None:
                if offset<0 or (prefix is not None and offset+prefix>opened.st_size) or offset>opened.st_size:
                    raise ValueError('读取偏移超出文件范围')
                remaining=opened.st_size-offset if prefix is None else prefix
            else:
                remaining=opened.st_size if prefix is None else min(prefix,opened.st_size)
            self.budget.require(remaining)  # Reject without starving smaller evidence.
            if offset is not None:
                stream.seek(offset)
            elif tail:
                stream.seek(opened.st_size-remaining)
            digest=hashlib.sha256() if hash_only else None
            content=bytearray() if not hash_only else None
            while remaining:
                self.checkpoint()
                chunk=stream.read(min(CHUNK_BYTES,remaining))
                if not chunk:
                    raise EvidenceChanged('项目证据在读取时被截断，保留')
                remaining-=len(chunk)
                self.budget.used+=len(chunk)
                if digest is not None:
                    digest.update(chunk)
                else:
                    content.extend(chunk)
                if self.control:
                    self.control.progress['evidence_bytes_read']=self.budget.used
                    self.control.emit()
            if signature(os.fstat(stream.fileno()))!=signature(opened):
                raise EvidenceChanged('项目证据在读取时已变化，保留')
        if signature(path.lstat())!=signature(before):
            raise EvidenceChanged('项目证据在读取后已变化，保留')
        value=digest.hexdigest() if digest is not None else bytes(content)
        return (value,signature(before)) if capture_signature else value

    def prefix(self,path,length):
        return self._read(path,prefix=length)

    def tail(self,path,length):
        return self._read(path,prefix=length,tail=True)

    def read_slice(self,path,offset,length):
        return self._read(path,offset=offset,prefix=length)

    def read_bytes(self,path,max_bytes=MAX_JSON_BYTES):
        return self._read(path,max_bytes=max_bytes)

    def hash_file(self,path,max_bytes=MAX_CONTEXT_FILE_BYTES,*,observations=None):
        if observations is not None:
            self.checkpoint()
            cached=observations.lookup(path,max_bytes)
            if self.control:
                self.control.progress.update(context_hash_cache_hits=observations.hits,
                    context_hash_cache_misses=observations.misses)
                self.control.emit()
            if cached is not None:
                return cached
            value,observed=self._read(path,max_bytes=max_bytes,hash_only=True,capture_signature=True)
            observations.remember(path,observed,value)
            return value
        return self._read(path,max_bytes=max_bytes,hash_only=True)
