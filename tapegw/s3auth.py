"""AWS Signature V4 verification (Authorization header and presigned URLs).

Limits, stated plainly: the signature over the request headers is verified, and for ordinary
uploads the declared x-amz-content-sha256 is checked against the received body. For
aws-chunked streaming uploads only the seed signature is verified, not each chunk signature,
so run the gateway behind TLS (or on a trusted network) if you rely on tamper protection.
"""
from __future__ import annotations

import calendar
import hashlib
import hmac
import time
from typing import Dict, Optional
from urllib.parse import parse_qsl, quote, unquote

ALGO = "AWS4-HMAC-SHA256"
_SAFE = "-_.~"


class AuthError(Exception):
    def __init__(self, code: str, message: str, status: int = 403):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def signing_key(secret: str, date: str, region: str, service: str = "s3") -> bytes:
    k = _hmac(("AWS4" + secret).encode(), date)
    return _hmac(_hmac(_hmac(k, region), service), "aws4_request")


def canonical_query(qs: str, exclude=()) -> str:
    pairs = [(quote(k, safe=_SAFE), quote(v, safe=_SAFE))
             for k, v in parse_qsl(qs, keep_blank_values=True) if k not in exclude]
    return "&".join(f"{k}={v}" for k, v in sorted(pairs))


def canonical_request(method: str, path: str, qs: str, headers: Dict[str, str],
                      signed_headers: str, payload_hash: str, exclude_query=()) -> str:
    uri = quote(unquote(path or "/"), safe="/" + _SAFE)
    names = signed_headers.split(";")
    ch = "".join(f"{n}:{' '.join(headers.get(n, '').split())}\n" for n in names)
    return "\n".join([method, uri, canonical_query(qs, exclude_query), ch, signed_headers, payload_hash])


def compute_signature(secret: str, amzdate: str, region: str, service: str, creq: str) -> str:
    date = amzdate[:8]
    scope = f"{date}/{region}/{service}/aws4_request"
    sts = "\n".join([ALGO, amzdate, scope, hashlib.sha256(creq.encode()).hexdigest()])
    return hmac.new(signing_key(secret, date, region, service), sts.encode(), hashlib.sha256).hexdigest()


def _parse_amzdate(s: str) -> float:
    try:
        return calendar.timegm(time.strptime(s, "%Y%m%dT%H%M%SZ"))
    except ValueError:
        raise AuthError("AccessDenied", "malformed x-amz-date", 400)


def verify_request(access_key: str, secret_key: str, method: str, target: str,
                   headers: Dict[str, str], now: Optional[float] = None, max_skew: int = 900) -> str:
    """headers: lower-case name -> value. Returns the declared payload hash.
    Raises AuthError on any failure."""
    now = time.time() if now is None else now
    path, _, qs = target.partition("?")
    q = dict(parse_qsl(qs, keep_blank_values=True))
    auth = headers.get("authorization", "")

    if auth.startswith(ALGO):
        try:
            parts = dict(p.strip().split("=", 1) for p in auth[len(ALGO):].split(","))
            cred, signed, sig = parts["Credential"], parts["SignedHeaders"], parts["Signature"]
        except (KeyError, ValueError):
            raise AuthError("AuthorizationHeaderMalformed", "cannot parse Authorization header", 400)
        amzdate = headers.get("x-amz-date")
        if not amzdate:
            raise AuthError("AccessDenied", "x-amz-date header is required")
        payload_hash = headers.get("x-amz-content-sha256", "UNSIGNED-PAYLOAD")
        exclude = ()
        presigned = False
    elif q.get("X-Amz-Algorithm") == ALGO:
        try:
            cred, signed, sig = q["X-Amz-Credential"], q["X-Amz-SignedHeaders"], q["X-Amz-Signature"]
            amzdate, expires = q["X-Amz-Date"], int(q["X-Amz-Expires"])
        except (KeyError, ValueError):
            raise AuthError("AuthorizationQueryParametersError", "bad presigned URL parameters", 400)
        payload_hash = "UNSIGNED-PAYLOAD"
        exclude = ("X-Amz-Signature",)
        presigned = True
    else:
        raise AuthError("AccessDenied", "Anonymous access is not allowed")

    try:
        ak, date, region, service, term = cred.split("/")
    except ValueError:
        raise AuthError("AuthorizationHeaderMalformed", "bad credential scope", 400)
    if term != "aws4_request" or service != "s3" or not amzdate.startswith(date):
        raise AuthError("AuthorizationHeaderMalformed", "bad credential scope", 400)
    if ak != access_key:
        raise AuthError("InvalidAccessKeyId", "The AWS Access Key Id you provided does not exist")

    ts = _parse_amzdate(amzdate)
    if presigned:
        if now > ts + expires:
            raise AuthError("AccessDenied", "Request has expired")
    elif abs(now - ts) > max_skew:
        raise AuthError("RequestTimeTooSkewed", "The difference between the request time and the server's time is too large")

    creq = canonical_request(method, path, qs, headers, signed, payload_hash, exclude)
    expect = compute_signature(secret_key, amzdate, region, service, creq)
    if not hmac.compare_digest(expect, sig):
        raise AuthError("SignatureDoesNotMatch", "The request signature we calculated does not match the signature you provided")
    return payload_hash
