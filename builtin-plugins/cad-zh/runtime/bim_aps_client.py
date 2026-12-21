"""Opt-in Autodesk Platform Services (APS) Model Derivative BIM translator.

Translates `.rvt`, `.nwd`, `.nwc`, `.dwg`, `.ipt`, `.iam`, or `.stp` models to
`.ifc`, `.dwg`, `.obj`, `.step`, or `.stl` via Autodesk's official APS OSS
Direct-to-S3 upload and Model Derivative v2 REST APIs using pure Python stdlib.

Security & confidentiality guarantees:
  - Strictly opt-in (`backend="aps"` only): never runs automatically on
    `backend="auto"` so confidential local files are never uploaded to
    Autodesk's cloud without explicit user/caller intent.
  - Uses transient OSS buckets (`policyKey="transient"`, 24-hour auto-expiry)
    with caller-specific entropy when no `client_id` is supplied to prevent
    global OSS namespace collisions.
  - Enforces HTTPS-only requests (port 443, no embedded userinfo) to allowlisted
    Autodesk APS and AWS S3/CF derivative download hosts across all redirect
    hops, stripping sensitive `Authorization`/`Cookie` headers on cross-origin
    redirects and scrubbing query tokens/secrets from all raised errors.
  - Bounds API response reads in memory and streams derivative downloads in
    fixed-size chunks to disk with an explicit maximum byte cap.
  - Reads credentials from GemCAD's OS-keychain `secret_store` (`autodesk_aps`
    connector) or `GEMCAD_SECRET_AUTODESK_APS_*` environment variables; never
    logs or returns secrets.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable, Mapping
import hashlib
import json
import os
import pathlib
import re
import secrets
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import secret_store

APS_BASE_URL = "https://developer.api.autodesk.com"
_APS_TOKEN_URL = f"{APS_BASE_URL}/authentication/v2/token"
_APS_BUCKETS_URL = f"{APS_BASE_URL}/oss/v2/buckets"
_APS_JOB_URL = f"{APS_BASE_URL}/modelderivative/v2/designdata/job"
_APS_SCOPES = "bucket:create bucket:read data:read data:write data:create"
_SUPPORTED_APS_FORMATS = frozenset({"ifc", "dwg", "obj", "step", "stl"})
_ALLOWED_DOWNLOAD_HOST_SUFFIXES = (
    "developer.api.autodesk.com",
    ".autodesk.com",
    ".amazonaws.com",
    ".cloudfront.net",
)
_SAFE_BUCKET_CHARS_RE = re.compile(r"[^a-z0-9_-]+")
_SAFE_OBJECT_KEY_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_SAFE_MODEL_URN_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_URL_QUERY_RE = re.compile(r"(https?://[^\s'\"?]+)\?[^\s'\"]+")
_UPLOAD_CHUNK_BYTES = 5 * 1024 * 1024  # 5 MiB S3 multipart minimum
_MAX_APS_SIGNED_URLS_PER_CALL = 25
_MAX_S3_PARTS = 10_000
_MAX_S3_PART_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB S3 part maximum
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_MAX_API_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MiB cap for JSON responses
_MAX_ERROR_BODY_BYTES = 64 * 1024
_MAX_DERIVATIVE_DOWNLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB cap
_MAX_REDIRECTS = 3
_POLL_INTERVAL_S = 3.0


class ApsTranslationError(RuntimeError):
  """Raised when an APS OAuth, OSS upload, or Model Derivative API call fails."""


def _strip_url_query(url: str) -> str:
  """Returns `url` with userinfo, query string, and fragment removed."""
  clean = (url or "").strip()
  try:
    parsed = urllib.parse.urlparse(clean)
  except ValueError:
    return "<unparseable-url>"
  if not parsed.scheme or not parsed.hostname:
    return clean.split("?", 1)[0].split("#", 1)[0]
  try:
    port = parsed.port
  except ValueError:
    port = None
  netloc = parsed.hostname
  if port is not None:
    netloc = f"{netloc}:{port}"
  return urllib.parse.urlunparse(
      (parsed.scheme, netloc, parsed.path, "", "", "")
  )


def _scrub_error_text(
    text: str,
    *,
    secrets_to_redact: Iterable[str] = (),
) -> str:
  """Redacts secrets and presigned query parameters from error text."""
  scrubbed = _URL_QUERY_RE.sub(r"\1?[REDACTED]", str(text or ""))
  return str(
      secret_store.redact_secrets(
          scrubbed,
          secret_values=tuple(s for s in secrets_to_redact if s),
      )
  )


def _extract_response_headers(msg: Any) -> dict[str, str]:
  """Extracts lowercased headers, preserving all `Set-Cookie` values."""
  if msg is None:
    return {}
  out = {k.lower(): v for k, v in msg.items()}
  get_all = getattr(msg, "get_all", None)
  if callable(get_all):
    cookies = get_all("Set-Cookie") or []
    if cookies:
      out["set-cookie"] = "\n".join(str(c) for c in cookies if c)
  return out


def _parse_json_object(
    raw: bytes,
    *,
    context: str,
    secrets_to_redact: Iterable[str] = (),
) -> dict[str, Any]:
  """Decodes UTF-8 JSON object bytes or raises `ApsTranslationError`."""
  try:
    parsed = json.loads(raw.decode("utf-8"))
  except (UnicodeDecodeError, ValueError) as exc:
    raise ApsTranslationError(
        _scrub_error_text(
            f"{context} returned invalid JSON: {exc}",
            secrets_to_redact=secrets_to_redact,
        )
    ) from exc
  if not isinstance(parsed, Mapping):
    raise ApsTranslationError(
        f"{context} returned non-object JSON ({type(parsed).__name__})."
    )
  return dict(parsed)


def _validate_https_url(url: str, *, allow_download_cdn: bool = False) -> str:
  """Validates that `url` is HTTPS, port 443, userinfo-free, and allowlisted."""
  clean_url = (url or "").strip()
  parsed = urllib.parse.urlparse(clean_url)
  safe_display = _strip_url_query(clean_url)
  if parsed.scheme != "https" or not parsed.hostname:
    raise ApsTranslationError(f"Refusing non-HTTPS APS URL: {safe_display!r}")
  if parsed.username is not None or parsed.password is not None:
    raise ApsTranslationError(
        f"Refusing APS URL with embedded credentials: {safe_display!r}"
    )
  try:
    port = parsed.port
  except ValueError as exc:
    raise ApsTranslationError(
        f"Refusing APS URL with invalid port: {safe_display!r}"
    ) from exc
  if port not in (None, 443):
    raise ApsTranslationError(
        f"Refusing APS URL with non-443 port {port}: {safe_display!r}"
    )
  host = parsed.hostname.lower()
  if host == "developer.api.autodesk.com":
    return clean_url
  if allow_download_cdn and any(
      host == sfx.lstrip(".") or host.endswith(sfx)
      for sfx in _ALLOWED_DOWNLOAD_HOST_SUFFIXES
  ):
    return clean_url
  raise ApsTranslationError(f"Refusing unexpected APS host: {host!r}")


class _ValidatedApsRedirectHandler(urllib.request.HTTPRedirectHandler):
  """Re-validates redirect hops and strips auth headers across origins."""

  def __init__(self, *, allow_download_cdn: bool) -> None:
    self._allow_download_cdn = allow_download_cdn
    self._hops = 0

  @staticmethod
  def _close_fp(fp: Any) -> None:
    if fp is not None:
      try:
        fp.close()
      except Exception:  # pylint: disable=broad-exception-caught
        pass

  def redirect_request(
      self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
  ) -> urllib.request.Request | None:
    self._hops += 1
    if self._hops > _MAX_REDIRECTS:
      self._close_fp(fp)
      raise ApsTranslationError("APS HTTP request exceeded max redirects.")
    resolved = urllib.parse.urljoin(req.full_url, newurl)
    try:
      _validate_https_url(resolved, allow_download_cdn=self._allow_download_cdn)
    except ApsTranslationError:
      self._close_fp(fp)
      raise
    new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
    if new_req is None:
      return None
    old_host = (urllib.parse.urlparse(req.full_url).hostname or "").lower()
    new_host = (urllib.parse.urlparse(resolved).hostname or "").lower()
    if old_host != new_host:
      for hdr_name in list(new_req.headers) + list(new_req.unredirected_hdrs):
        if hdr_name.lower() in ("authorization", "cookie"):
          new_req.remove_header(hdr_name)
    return new_req


def _build_validated_opener(
    *, allow_download_cdn: bool
) -> urllib.request.OpenerDirector:
  return urllib.request.build_opener(
      _ValidatedApsRedirectHandler(allow_download_cdn=allow_download_cdn)
  )


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    body: bytes | None = None,
    timeout_s: float = 60.0,
    allow_download_cdn: bool = False,
    max_bytes: int = _MAX_API_RESPONSE_BYTES,
) -> tuple[int, dict[str, str], bytes]:
  """Executes a bounded HTTPS request and returns `(status, headers, bytes)`."""
  safe_url = _validate_https_url(url, allow_download_cdn=allow_download_cdn)
  req = urllib.request.Request(
      safe_url,
      data=body,
      headers=dict(headers or {}),
      method=method,
  )
  opener = _build_validated_opener(allow_download_cdn=allow_download_cdn)
  try:
    with opener.open(req, timeout=max(5.0, float(timeout_s))) as resp:
      final_url = str(getattr(resp, "geturl", lambda: safe_url)() or safe_url)
      _validate_https_url(final_url, allow_download_cdn=allow_download_cdn)
      resp_headers = _extract_response_headers(resp.headers)
      data = resp.read(max_bytes + 1)
      if len(data) > max_bytes:
        raise ApsTranslationError(
            f"APS response exceeded {max_bytes} byte limit."
        )
      return int(resp.status), resp_headers, data
  except urllib.error.HTTPError as exc:
    err_body = b""
    try:
      err_body = exc.read(_MAX_ERROR_BODY_BYTES)
    except OSError:
      err_body = b""
    resp_headers = _extract_response_headers(exc.headers)
    return int(exc.code), resp_headers, err_body
  except (urllib.error.URLError, OSError) as exc:
    raise ApsTranslationError(
        _scrub_error_text(f"APS network error: {exc}")
    ) from exc


def _stream_download_to_file(
    url: str,
    *,
    dest_path: pathlib.Path,
    headers: Mapping[str, str] | None = None,
    timeout_s: float = 120.0,
    max_bytes: int = _MAX_DERIVATIVE_DOWNLOAD_BYTES,
) -> int:
  """Streams an allowlisted HTTPS derivative download directly to `dest_path`."""
  safe_url = _validate_https_url(url, allow_download_cdn=True)
  req = urllib.request.Request(
      safe_url,
      headers=dict(headers or {}),
      method="GET",
  )
  opener = _build_validated_opener(allow_download_cdn=True)
  dest_path.parent.mkdir(parents=True, exist_ok=True)
  tmp_path = dest_path.with_suffix(dest_path.suffix + ".tmp")
  total = 0
  try:
    with opener.open(req, timeout=max(5.0, float(timeout_s))) as resp:
      final_url = str(getattr(resp, "geturl", lambda: safe_url)() or safe_url)
      _validate_https_url(final_url, allow_download_cdn=True)
      if int(resp.status) != 200:
        raise ApsTranslationError(
            f"APS derivative download failed (HTTP {resp.status})."
        )
      with tmp_path.open("wb") as out_f:
        while True:
          chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
          if not chunk:
            break
          total += len(chunk)
          if total > max_bytes:
            raise ApsTranslationError(
                f"APS derivative download exceeded {max_bytes} byte cap."
            )
          out_f.write(chunk)
    if total <= 0:
      raise ApsTranslationError("APS derivative download returned 0 bytes.")
    os.replace(tmp_path, dest_path)
    return total
  except urllib.error.HTTPError as exc:
    if tmp_path.exists():
      try:
        tmp_path.unlink()
      except OSError:
        pass
    raise ApsTranslationError(
        f"APS derivative download failed (HTTP {exc.code})."
    ) from exc
  except ApsTranslationError:
    if tmp_path.exists():
      try:
        tmp_path.unlink()
      except OSError:
        pass
    raise
  except (urllib.error.URLError, OSError) as exc:
    if tmp_path.exists():
      try:
        tmp_path.unlink()
      except OSError:
        pass
    raise ApsTranslationError(
        _scrub_error_text(f"APS download error: {exc}")
    ) from exc


def _resolve_aps_credentials() -> tuple[str, str, str]:
  """Returns `(token, client_id, client_secret)` from GemCAD secret store."""
  token = (
      secret_store.get_secret("connector.autodesk_aps.token")
      or secret_store.get_secret("autodesk_aps.token")
      or secret_store.get_secret("autodesk_aps_token")
      or os.environ.get("GEMCAD_SECRET_AUTODESK_APS_TOKEN", "")
      or os.environ.get("APS_ACCESS_TOKEN", "")
  ).strip()
  client_id = (
      secret_store.get_secret("connector.autodesk_aps.client_id")
      or secret_store.get_secret("autodesk_aps.client_id")
      or secret_store.get_secret("autodesk_aps_client_id")
      or os.environ.get("GEMCAD_SECRET_AUTODESK_APS_CLIENT_ID", "")
      or os.environ.get("APS_CLIENT_ID", "")
  ).strip()
  client_secret = (
      secret_store.get_secret("connector.autodesk_aps.client_secret")
      or secret_store.get_secret("autodesk_aps.client_secret")
      or secret_store.get_secret("autodesk_aps_client_secret")
      or os.environ.get("GEMCAD_SECRET_AUTODESK_APS_CLIENT_SECRET", "")
      or os.environ.get("APS_CLIENT_SECRET", "")
  ).strip()
  return token, client_id, client_secret


def _acquire_access_token_with_expiry(
    *,
    token: str,
    client_id: str,
    client_secret: str,
    timeout_s: float = 30.0,
) -> tuple[str, float]:
  """Returns `(access_token, expires_at_monotonic)` (`0.0` for static token)."""
  if token:
    return token, 0.0
  if not (client_id and client_secret):
    raise ApsTranslationError(
        "Autodesk APS credentials not configured. Store `autodesk_aps.token`"
        " or `autodesk_aps.client_id` + `autodesk_aps.client_secret` via"
        " `gemcad_manage_secrets` / `gemcad_service_connectors`."
    )
  basic = base64.b64encode(
      f"{client_id}:{client_secret}".encode("utf-8")
  ).decode("ascii")
  secret_vals = (client_id, client_secret, basic)
  form = urllib.parse.urlencode({
      "grant_type": "client_credentials",
      "scope": _APS_SCOPES,
  }).encode("utf-8")
  status, _, raw = _http_request(
      _APS_TOKEN_URL,
      method="POST",
      headers={
          "Authorization": f"Basic {basic}",
          "Content-Type": "application/x-www-form-urlencoded",
          "Accept": "application/json",
      },
      body=form,
      timeout_s=timeout_s,
  )
  if status != 200:
    snippet = _scrub_error_text(
        raw.decode("utf-8", errors="replace")[:400],
        secrets_to_redact=secret_vals,
    )
    raise ApsTranslationError(
        f"APS OAuth token request failed ({status}): {snippet}"
    )
  parsed = _parse_json_object(
      raw,
      context="APS OAuth response",
      secrets_to_redact=secret_vals,
  )
  access_token = str(parsed.get("access_token") or "").strip()
  if not access_token:
    raise ApsTranslationError("APS OAuth response missing `access_token`.")
  try:
    expires_in = max(60.0, float(parsed.get("expires_in") or 3600.0))
  except (TypeError, ValueError):
    expires_in = 3600.0
  return access_token, time.monotonic() + expires_in


def _acquire_access_token(
    *,
    token: str,
    client_id: str,
    client_secret: str,
    timeout_s: float = 30.0,
) -> str:
  """Returns a bearer access token via direct token or 2-legged OAuth2."""
  access_token, _ = _acquire_access_token_with_expiry(
      token=token,
      client_id=client_id,
      client_secret=client_secret,
      timeout_s=timeout_s,
  )
  return access_token


def _make_transient_bucket_key(client_id: str) -> str:
  """Generates a valid APS transient bucket key avoiding global collisions."""
  cleaned_cid = (client_id or "").strip()
  if cleaned_cid:
    digest = hashlib.sha256(f"cid:{cleaned_cid}".encode("utf-8")).hexdigest()[
        :20
    ]
  else:
    # Avoid a fixed global bucket key when only a bearer token is supplied.
    digest = secrets.token_hex(10)
  clean = _SAFE_BUCKET_CHARS_RE.sub("", f"gemcad_bim_{digest}")
  return clean[:48]


def _ensure_transient_bucket(
    *, access_token: str, bucket_key: str, timeout_s: float = 30.0
) -> None:
  """Creates a 24h transient OSS bucket (treats 409 Conflict as ready)."""
  payload = json.dumps({
      "bucketKey": bucket_key,
      "policyKey": "transient",
  }).encode("utf-8")
  status, _, raw = _http_request(
      _APS_BUCKETS_URL,
      method="POST",
      headers={
          "Authorization": f"Bearer {access_token}",
          "Content-Type": "application/json",
          "Accept": "application/json",
      },
      body=payload,
      timeout_s=timeout_s,
  )
  if status not in (200, 201, 409):
    snippet = _scrub_error_text(
        raw.decode("utf-8", errors="replace")[:400],
        secrets_to_redact=(access_token,),
    )
    raise ApsTranslationError(
        f"APS OSS bucket creation failed ({status}): {snippet}"
    )


def _upload_file_direct_s3(
    *,
    access_token: str,
    bucket_key: str,
    file_path: pathlib.Path,
    timeout_s: float = 120.0,
) -> str:
  """Uploads `file_path` via APS OSS Direct-to-S3 and returns unpadded URN."""
  size_bytes = file_path.stat().st_size
  if size_bytes <= 0:
    raise ApsTranslationError(f"Input file is empty: {file_path}")
  chunk_bytes = _UPLOAD_CHUNK_BYTES
  if size_bytes > chunk_bytes * _MAX_S3_PARTS:
    chunk_bytes = (size_bytes + _MAX_S3_PARTS - 1) // _MAX_S3_PARTS
    if chunk_bytes > _MAX_S3_PART_BYTES:
      raise ApsTranslationError(
          f"Input file ({size_bytes} bytes) exceeds S3 multipart size limit."
      )
  parts_count = max(1, (size_bytes + chunk_bytes - 1) // chunk_bytes)
  safe_name = _SAFE_OBJECT_KEY_RE.sub("_", file_path.name) or "model.rvt"
  object_key = f"{int(time.time())}_{safe_name}"
  enc_bucket = urllib.parse.quote(bucket_key, safe="")
  enc_key = urllib.parse.quote(object_key, safe="")
  base_ep = (
      f"{APS_BASE_URL}/oss/v2/buckets/{enc_bucket}/objects/{enc_key}"
      "/signeds3upload"
  )

  upload_deadline = time.monotonic() + max(30.0, float(timeout_s))

  def _remaining_upload_s(cap_s: float) -> float:
    rem = upload_deadline - time.monotonic()
    if rem <= 0.0:
      raise ApsTranslationError(
          f"APS Direct-to-S3 upload exceeded overall timeout ({timeout_s}s)."
      )
    return max(5.0, min(cap_s, rem))

  upload_key = ""
  etags: list[str] = []
  total_read = 0
  with file_path.open("rb") as fh:
    first_part = 1
    while first_part <= parts_count:
      batch_parts = min(
          _MAX_APS_SIGNED_URLS_PER_CALL, parts_count - first_part + 1
      )
      qs = f"parts={batch_parts}&firstPart={first_part}"
      if upload_key:
        qs += f"&uploadKey={urllib.parse.quote(upload_key, safe='')}"
      status, _, raw = _http_request(
          f"{base_ep}?{qs}",
          method="GET",
          headers={
              "Authorization": f"Bearer {access_token}",
              "Accept": "application/json",
          },
          timeout_s=_remaining_upload_s(60.0),
      )
      if status != 200:
        snippet = _scrub_error_text(
            raw.decode("utf-8", errors="replace")[:400],
            secrets_to_redact=(access_token, upload_key),
        )
        raise ApsTranslationError(
            f"APS signeds3upload init failed ({status}): {snippet}"
        )
      init_data = _parse_json_object(
          raw,
          context="APS signeds3upload response",
          secrets_to_redact=(access_token, upload_key),
      )
      resp_key = str(init_data.get("uploadKey") or "").strip()
      if not upload_key:
        upload_key = resp_key
      urls = list(init_data.get("urls") or [])
      if not upload_key or len(urls) < batch_parts:
        raise ApsTranslationError(
            "APS signeds3upload returned incomplete upload URLs."
        )
      for batch_idx in range(batch_parts):
        part_num = first_part + batch_idx
        expected_len = min(chunk_bytes, size_bytes - total_read)
        chunk = fh.read(expected_len)
        if not chunk or len(chunk) != expected_len:
          raise ApsTranslationError(
              f"Short read while uploading part {part_num} of {file_path.name}:"
              f" expected {expected_len} bytes, read {len(chunk)} bytes."
          )
        total_read += len(chunk)
        put_status, put_headers, put_raw = _http_request(
            str(urls[batch_idx]),
            method="PUT",
            headers={"Content-Length": str(len(chunk))},
            body=chunk,
            timeout_s=_remaining_upload_s(float(timeout_s)),
            allow_download_cdn=True,
        )
        if put_status not in (200, 201):
          snippet = _scrub_error_text(
              put_raw.decode("utf-8", errors="replace")[:300],
              secrets_to_redact=(access_token, upload_key),
          )
          raise ApsTranslationError(
              f"APS S3 part {part_num} upload failed ({put_status}): {snippet}"
          )
        etag = put_headers.get("etag", "").strip('"')
        if etag:
          etags.append(etag)
      first_part += batch_parts

  if total_read != size_bytes:
    raise ApsTranslationError(
        f"APS upload byte-count mismatch: read {total_read} of {size_bytes}"
        " bytes."
    )

  complete_body = json.dumps({
      "uploadKey": upload_key,
      "size": size_bytes,
      **({"eTags": etags} if len(etags) == parts_count else {}),
  }).encode("utf-8")
  fin_status, _, fin_raw = _http_request(
      base_ep,
      method="POST",
      headers={
          "Authorization": f"Bearer {access_token}",
          "Content-Type": "application/json",
          "Accept": "application/json",
      },
      body=complete_body,
      timeout_s=_remaining_upload_s(60.0),
  )
  if fin_status not in (200, 201):
    snippet = _scrub_error_text(
        fin_raw.decode("utf-8", errors="replace")[:400],
        secrets_to_redact=(access_token, upload_key),
    )
    raise ApsTranslationError(
        f"APS signeds3upload finalize failed ({fin_status}): {snippet}"
    )
  fin_data = _parse_json_object(
      fin_raw,
      context="APS signeds3upload finalize response",
      secrets_to_redact=(access_token, upload_key),
  )
  object_id = str(fin_data.get("objectId") or "").strip()
  if not object_id:
    raise ApsTranslationError("APS finalize response missing `objectId`.")
  return (
      base64.urlsafe_b64encode(object_id.encode("utf-8"))
      .decode("ascii")
      .rstrip("=")
  )


def _find_derivative_urn(
    manifest: Mapping[str, Any], export_format: str
) -> str:
  """Walks an APS Model Derivative manifest to find the exported artifact URN."""
  target_ext = "." + export_format.lstrip(".").lower()
  target_fmt = export_format.strip().lower()

  def _walk(node: Any) -> str:
    if isinstance(node, Mapping):
      urn = str(node.get("urn") or "").strip()
      mime = str(node.get("mime") or "").lower()
      role = str(node.get("role") or "").lower()
      out_type = str(node.get("outputType") or "").lower()
      if urn and (
          urn.lower().endswith(target_ext)
          or role == target_fmt
          or (out_type == target_fmt and "." in urn)
          or (target_fmt == "ifc" and "ifc" in mime)
      ):
        return urn
      for child in node.get("children") or ():
        found = _walk(child)
        if found:
          return found
      for deriv in node.get("derivatives") or ():
        found = _walk(deriv)
        if found:
          return found
    elif isinstance(node, list):
      for item in node:
        found = _walk(item)
        if found:
          return found
    return ""

  return _walk(manifest)


def _download_derivative(
    *,
    access_token: str,
    model_urn: str,
    derivative_urn: str,
    dest_path: pathlib.Path,
    timeout_s: float = 120.0,
) -> int:
  """Downloads an APS derivative via `signedcookies` to `dest_path`."""
  enc_urn = urllib.parse.quote(model_urn, safe="")
  enc_deriv = urllib.parse.quote(derivative_urn, safe="")
  cookies_ep = (
      f"{APS_BASE_URL}/modelderivative/v2/designdata/{enc_urn}/manifest/"
      f"{enc_deriv}/signedcookies"
  )
  status, resp_headers, raw = _http_request(
      cookies_ep,
      method="GET",
      headers={
          "Authorization": f"Bearer {access_token}",
          "Accept": "application/json",
      },
      timeout_s=min(60.0, timeout_s),
  )
  if status != 200:
    snippet = _scrub_error_text(
        raw.decode("utf-8", errors="replace")[:400],
        secrets_to_redact=(access_token,),
    )
    raise ApsTranslationError(
        f"APS signedcookies request failed ({status}): {snippet}"
    )
  info = _parse_json_object(
      raw,
      context="APS signedcookies response",
      secrets_to_redact=(access_token,),
  )
  dl_url = str(info.get("url") or "").strip()
  if not dl_url:
    raise ApsTranslationError("APS signedcookies response missing `url`.")
  dl_headers: dict[str, str] = {}
  set_cookie = resp_headers.get("set-cookie", "")
  if set_cookie:
    cookie_pairs: list[str] = []
    for line in set_cookie.splitlines():
      for part in re.split(r",(?=\s*[^;,\s]+=)", line):
        pair = part.split(";", 1)[0].strip()
        if "=" in pair:
          cookie_pairs.append(pair)
    if cookie_pairs:
      dl_headers["Cookie"] = "; ".join(cookie_pairs)
  return _stream_download_to_file(
      dl_url,
      dest_path=dest_path,
      headers=dl_headers,
      timeout_s=timeout_s,
  )


def start_aps_translation(
    *,
    file_path: pathlib.Path,
    export_format: str = "ifc",
    output_path: str = "",
    scratch_dir: str = "",
    async_mode: bool = False,
    timeout_s: float = 300.0,
) -> dict[str, Any]:
  """Uploads `file_path` to transient APS OSS and translates via Model Derivative."""
  norm_fmt = (export_format or "ifc").strip().lower()
  if norm_fmt not in _SUPPORTED_APS_FORMATS:
    return {
        "status": "error",
        "backend": "aps",
        "error": (
            f"Unsupported APS Model Derivative format {norm_fmt!r}; expected"
            f" one of {sorted(_SUPPORTED_APS_FORMATS)}."
        ),
    }

  token, client_id, client_secret = _resolve_aps_credentials()
  if not token and not (client_id and client_secret):
    return {
        "status": "unavailable",
        "backend": "aps",
        "error": (
            "Autodesk Platform Services (APS) credentials are not configured."
            " Configure the `autodesk_aps` connector via"
            " `gemcad_service_connectors` or store `autodesk_aps.client_id` +"
            " `autodesk_aps.client_secret` (or `autodesk_aps.token`) via"
            " `gemcad_manage_secrets`."
        ),
    }

  try:
    access_token, token_expires_at = _acquire_access_token_with_expiry(
        token=token,
        client_id=client_id,
        client_secret=client_secret,
        timeout_s=min(30.0, timeout_s),
    )
    bucket_key = _make_transient_bucket_key(client_id)
    _ensure_transient_bucket(
        access_token=access_token,
        bucket_key=bucket_key,
        timeout_s=min(30.0, timeout_s),
    )
    model_urn = _upload_file_direct_s3(
        access_token=access_token,
        bucket_key=bucket_key,
        file_path=file_path,
        timeout_s=min(180.0, timeout_s),
    )
    job_payload = json.dumps({
        "input": {"urn": model_urn},
        "output": {"formats": [{"type": norm_fmt}]},
    }).encode("utf-8")
    job_status, _, job_raw = _http_request(
        _APS_JOB_URL,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "x-ads-force": "true",
        },
        body=job_payload,
        timeout_s=min(60.0, timeout_s),
    )
    if job_status not in (200, 201, 202):
      snippet = _scrub_error_text(
          job_raw.decode("utf-8", errors="replace")[:400],
          secrets_to_redact=(access_token,),
      )
      raise ApsTranslationError(
          f"APS Model Derivative job submit failed ({job_status}): {snippet}"
      )
  except ApsTranslationError as exc:
    return {
        "status": "error",
        "backend": "aps",
        "error": _scrub_error_text(str(exc)),
    }

  dest = _resolve_local_dest(
      file_path=file_path,
      export_format=norm_fmt,
      output_path=output_path,
      scratch_dir=scratch_dir,
  )
  job_id = f"aps:{model_urn}"
  if async_mode:
    return {
        "status": "running",
        "running": True,
        "completed": False,
        "backend": "aps",
        "job_id": job_id,
        "urn": model_urn,
        "bucket_key": bucket_key,
        "export_format": norm_fmt,
        "output_path": str(dest),
    }

  deadline = time.monotonic() + max(10.0, float(timeout_s))
  while True:
    if (
        not token
        and client_id
        and client_secret
        and token_expires_at > 0.0
        and time.monotonic() >= token_expires_at - 120.0
    ):
      try:
        access_token, token_expires_at = _acquire_access_token_with_expiry(
            token="",
            client_id=client_id,
            client_secret=client_secret,
            timeout_s=min(30.0, max(10.0, deadline - time.monotonic())),
        )
      except ApsTranslationError as exc:
        return {
            "status": "error",
            "backend": "aps",
            "job_id": job_id,
            "urn": model_urn,
            "bucket_key": bucket_key,
            "error": _scrub_error_text(str(exc)),
        }
    poll = poll_aps_translation(
        model_urn=model_urn,
        export_format=norm_fmt,
        dest_path=dest,
        timeout_s=max(10.0, deadline - time.monotonic()),
        access_token=access_token,
    )
    if (
        poll.get("status") == "error"
        and poll.get("http_status") == 401
        and not token
        and client_id
        and client_secret
    ):
      try:
        access_token, token_expires_at = _acquire_access_token_with_expiry(
            token="",
            client_id=client_id,
            client_secret=client_secret,
            timeout_s=min(30.0, max(10.0, deadline - time.monotonic())),
        )
      except ApsTranslationError:
        pass
      else:
        poll = poll_aps_translation(
            model_urn=model_urn,
            export_format=norm_fmt,
            dest_path=dest,
            timeout_s=max(10.0, deadline - time.monotonic()),
            access_token=access_token,
        )
    if poll.get("status") != "running":
      poll["bucket_key"] = bucket_key
      return poll
    if time.monotonic() >= deadline:
      return {
          "status": "running",
          "running": True,
          "completed": False,
          "timed_out_sync_wait": True,
          "backend": "aps",
          "job_id": job_id,
          "urn": model_urn,
          "bucket_key": bucket_key,
          "export_format": norm_fmt,
          "output_path": str(dest),
          "progress": poll.get("progress", ""),
          "note": (
              "APS Model Derivative translation is still in progress; poll"
              f" with `action='status', job_id={job_id!r}`."
          ),
      }
    time.sleep(min(_POLL_INTERVAL_S, max(0.5, deadline - time.monotonic())))


def poll_aps_translation(
    *,
    model_urn: str,
    export_format: str,
    dest_path: pathlib.Path,
    timeout_s: float = 60.0,
    access_token: str = "",
) -> dict[str, Any]:
  """Polls an APS Model Derivative manifest and downloads artifact on success."""
  norm_fmt = (export_format or "ifc").strip().lower()
  clean_urn = (model_urn or "").strip()
  job_id = f"aps:{clean_urn}"
  if not clean_urn or not _SAFE_MODEL_URN_RE.match(clean_urn):
    return {
        "status": "error",
        "backend": "aps",
        "job_id": job_id,
        "urn": clean_urn,
        "error": (
            f"Invalid APS model URN {clean_urn!r}; expected unpadded"
            " base64url characters (`^[A-Za-z0-9_-]+$`)."
        ),
    }
  resolved_token = (access_token or "").strip()
  try:
    if not resolved_token:
      token, client_id, client_secret = _resolve_aps_credentials()
      resolved_token = _acquire_access_token(
          token=token,
          client_id=client_id,
          client_secret=client_secret,
          timeout_s=min(30.0, timeout_s),
      )
    enc_urn = urllib.parse.quote(clean_urn, safe="")
    man_url = f"{APS_BASE_URL}/modelderivative/v2/designdata/{enc_urn}/manifest"
    status, _, raw = _http_request(
        man_url,
        method="GET",
        headers={
            "Authorization": f"Bearer {resolved_token}",
            "Accept": "application/json",
        },
        timeout_s=min(60.0, timeout_s),
    )
    if status != 200:
      snippet = _scrub_error_text(
          raw.decode("utf-8", errors="replace")[:400],
          secrets_to_redact=(resolved_token,),
      )
      return {
          "status": "error",
          "backend": "aps",
          "job_id": job_id,
          "urn": clean_urn,
          "http_status": int(status),
          "error": f"APS manifest poll failed ({status}): {snippet}",
      }
    manifest = _parse_json_object(
        raw,
        context="APS manifest response",
        secrets_to_redact=(resolved_token,),
    )
  except ApsTranslationError as exc:
    return {
        "status": "error",
        "backend": "aps",
        "job_id": job_id,
        "urn": clean_urn,
        "error": _scrub_error_text(
            str(exc), secrets_to_redact=(resolved_token,)
        ),
    }

  man_status = str(manifest.get("status") or "").lower()
  progress = str(manifest.get("progress") or "")
  if man_status in ("pending", "inprogress"):
    return {
        "status": "running",
        "running": True,
        "completed": False,
        "backend": "aps",
        "job_id": job_id,
        "urn": model_urn,
        "export_format": norm_fmt,
        "progress": progress,
    }
  if man_status != "success":
    return {
        "status": "error",
        "running": False,
        "completed": True,
        "backend": "aps",
        "job_id": job_id,
        "urn": model_urn,
        "export_format": norm_fmt,
        "manifest_status": man_status,
        "progress": progress,
        "error": (
            "APS Model Derivative translation ended with"
            f" status={man_status!r}."
        ),
    }

  deriv_urn = _find_derivative_urn(manifest, norm_fmt)
  if not deriv_urn:
    return {
        "status": "error",
        "running": False,
        "completed": True,
        "backend": "aps",
        "job_id": job_id,
        "urn": model_urn,
        "export_format": norm_fmt,
        "error": (
            f"APS translation succeeded but no .{norm_fmt} derivative URN was"
            " present in the manifest."
        ),
    }
  try:
    size_bytes = _download_derivative(
        access_token=resolved_token,
        model_urn=clean_urn,
        derivative_urn=deriv_urn,
        dest_path=dest_path,
        timeout_s=timeout_s,
    )
  except ApsTranslationError as exc:
    return {
        "status": "error",
        "running": False,
        "completed": True,
        "backend": "aps",
        "job_id": job_id,
        "urn": clean_urn,
        "derivative_urn": deriv_urn,
        "error": _scrub_error_text(
            str(exc), secrets_to_redact=(resolved_token,)
        ),
    }
  return {
      "status": "ok",
      "running": False,
      "completed": True,
      "backend": "aps",
      "job_id": job_id,
      "urn": clean_urn,
      "derivative_urn": deriv_urn,
      "export_format": norm_fmt,
      "output_path": str(dest_path),
      "size_bytes": size_bytes,
      "progress": progress,
  }


def _resolve_local_dest(
    *,
    file_path: pathlib.Path,
    export_format: str,
    output_path: str,
    scratch_dir: str,
) -> pathlib.Path:
  """Resolves local destination file path for a downloaded APS artifact."""
  dot_ext = "." + export_format.lstrip(".").lower()
  stem = file_path.stem or "model"
  cleaned = (output_path or "").strip()
  if cleaned:
    cand = pathlib.Path(os.path.expanduser(cleaned))
    if cand.suffix.lower() == dot_ext:
      return cand
    return cand / f"{stem}{dot_ext}"
  base = pathlib.Path(scratch_dir) if scratch_dir else file_path.parent
  return base / "aps_exports" / f"{stem}{dot_ext}"
