"""Opt-in encrypted GitHub artifact for private acceptance checkpoints.

The trusted host alone holds the random 256-bit key. Authenticate ciphertext
before invoking GPG; never upload source, cleartext or credentials. No pickle,
no archive extraction, no use of the downloaded artifact as executable code.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import stat
import struct
import subprocess
import tempfile
from pathlib import Path

from opencode_pipeline.v2_acceptance_resume import (
    CANDIDATE,
    MAX_META,
    META,
    read_private,
)
from opencode_pipeline.v2_local_publication import private_directory
from opencode_pipeline.v2_output_guard import MAX_ARCHIVE
from opencode_pipeline.v2_recovery import durable

MAGIC = b'OCV2-ACCEPTANCE-1\0'
MAX_PLAIN = MAX_META + MAX_ARCHIVE + 4
MAX_CIPHER = MAX_PLAIN + 1024 * 1024


def keys(secret: str) -> tuple[bytes, bytes]:
    if not isinstance(secret,str) or not re.fullmatch(r'[0-9a-fA-F]{64}',secret):
        raise ValueError('acceptance-checkpoint-key-required')
    master = bytes.fromhex(secret)
    # Domain-separated encryption and MAC keys. The secret must be randomly generated.
    return (hmac.digest(master,b'OpenCode V2 acceptance encryption/1','sha256').hex().encode(),
            hmac.digest(master,b'OpenCode V2 acceptance authentication/1','sha256'))


def gpg(raw: bytes, key: bytes, *, decrypt: bool) -> bytes:
    with tempfile.TemporaryDirectory(prefix='v2-checkpoint-crypto-') as tmp:
        root=Path(tmp)
        src,dst=root/'input',root/'output'
        durable(src,raw)
        args=['gpg','--no-options','--homedir',tmp,'--batch','--no-tty','--pinentry-mode','loopback',
              '--passphrase-fd','0','--no-symkey-cache','--max-output',str(MAX_PLAIN if decrypt else MAX_CIPHER),
              '--output',str(dst)]
        args += ['--decrypt'] if decrypt else ['--symmetric','--cipher-algo','AES256','--compress-algo','none','--s2k-mode','3','--s2k-digest-algo','SHA256']
        env={'PATH':os.defpath,'HOME':tmp,'LC_ALL':'C','GNUPGHOME':tmp}
        try:
            p=subprocess.run(args+[str(src)],input=key+b'\n',stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                             env=env,timeout=180,check=False)
        except (OSError,subprocess.TimeoutExpired):
            raise ValueError('acceptance-checkpoint-crypto-unavailable') from None
        if p.returncode or not dst.is_file() or dst.stat().st_size > (MAX_PLAIN if decrypt else MAX_CIPHER):
            raise ValueError('acceptance-checkpoint-crypto-failed')
        return dst.read_bytes()


def encrypt(root: Path, output: Path, secret: str) -> str:
    private_directory(root)
    key,mac=keys(secret)
    meta=read_private(root/META,MAX_META)
    raw=read_private(root/CANDIDATE,MAX_ARCHIVE)
    if any(secret.encode() in data for data in (meta,raw)):
        raise ValueError('acceptance-checkpoint-secret-in-data')
    ciphertext=gpg(struct.pack('>I',len(meta))+meta+raw,key,decrypt=False)
    envelope=MAGIC+hmac.digest(mac,MAGIC+ciphertext,'sha256')+ciphertext
    durable(output,envelope)
    return hashlib.sha256(envelope).hexdigest()


def decrypt(source: Path, root: Path, secret: str) -> None:
    key,mac=keys(secret)
    with os.fdopen(os.open(source,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK),'rb') as f:
        info=os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1 or not 0<info.st_size<=MAX_CIPHER+len(MAGIC)+32:
            raise ValueError('acceptance-checkpoint-envelope-size')
        envelope=f.read(MAX_CIPHER+len(MAGIC)+33)
    offset=len(MAGIC)
    ciphertext=envelope[offset+32:]
    if (not envelope.startswith(MAGIC) or not ciphertext or len(envelope)!=info.st_size
            or not hmac.compare_digest(envelope[offset:offset+32],hmac.digest(mac,MAGIC+ciphertext,'sha256'))):
        raise ValueError('acceptance-checkpoint-authentication')
    plain=gpg(ciphertext,key,decrypt=True)
    if len(plain)<4:
        raise ValueError('acceptance-checkpoint-plaintext')
    size=struct.unpack('>I',plain[:4])[0]
    if not 0<size<=MAX_META or not 0<len(plain)-4-size<=MAX_ARCHIVE:
        raise ValueError('acceptance-checkpoint-plaintext')
    if root.resolve()!=root or root.exists():
        raise ValueError('acceptance-checkpoint-import-path')
    root.mkdir(mode=0o700)
    durable(root/META,plain[4:4+size])
    durable(root/CANDIDATE,plain[4+size:])
