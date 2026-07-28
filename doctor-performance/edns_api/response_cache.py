"""Whole-response cache for the EDNS 360 read API.

Why a middleware rather than more per-view wrapping: `cached_projection()` memoises the expensive
*aggregate* behind a view, which fixes the endpoints whose slowness is aggregation. It cannot fix
the rest of the request cost (serialisation, DRF rendering, the per-entity work behind a specific
id), and it has to be applied by hand one call site at a time -- so the first click on any specific
doctor / payer / patient / drill parent still paid seconds, and binary report downloads paid the
whole render every time. Caching the finished response covers every route uniformly, including ones
nobody remembered to wrap, and including bytes that were never a projection at all.

Correctness rests on one property: a completed CalculationRun is immutable, so for a given run the
read API is a pure function of (method, path, query, body, user). The run_id is part of every cache
key, so a recompute invalidates the whole surface by key rather than by expiry -- there is no window
where a new run serves old numbers.

Deliberately NOT cached:
  * anything that mutates (uploads, computation-runs, actions, notification ack, preference writes,
    report generation) -- listed explicitly, not inferred from the HTTP verb, because three of the
    read endpoints are POSTs (`/answers/slot`, `/answers/heatmap-explain`, `/ask/query`) and those
    DO cache.
  * auth (token issue/refresh) -- responses are per-credential and short-lived by design.
  * non-2xx responses -- an error must never be pinned for an hour.
"""
import hashlib
import json

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from rest_framework_simplejwt.authentication import JWTAuthentication

CACHE_PREFIX = "edns:resp"

# Read endpoints that arrive as POST. Everything else non-GET is treated as a write -- listing the
# read POSTs is safer than listing the writes, because a route added later defaults to "write"
# (bypass + invalidate) rather than silently getting cached.
READ_POST_PATHS = (
    "answers/slot",
    "answers/heatmap-explain",
    "ask/query",
)

# Responses that depend on who is asking, so the key must carry the user.
PER_USER_PATHS = (
    "me",
    "me/preferences/control-centre",
)

# Reads that must NEVER be cached because their value changes on its own, with no write to this API
# in between. Caching these does not just serve a stale number, it breaks a workflow: the client
# polls /computation-runs/{id} until status becomes "completed" and /reports/jobs/{id} until the job
# is ready, so pinning the first "pending" response makes the poll loop never terminate.
NEVER_CACHE_PATHS = (
    "computation-runs",   # polled after a recompute is kicked off
    "reports/jobs/",      # polled after POST /reports/generate
    "health",             # liveness must reflect the process, not a snapshot of it
    "platform/status",    # ingestion/platform state changes outside the request cycle
)

# Read paths whose content a write can change. Their keys carry a mutation generation that every
# write bumps, so a write is immediately visible to the next read.
#
# Without this the cache is simply wrong, not merely stale: PUT /me/preferences/control-centre
# returned 200 and then GET returned the pre-write value from cache, so pinning a KPI silently did
# nothing. The run_id in the key only invalidates on a recompute -- it says nothing about writes
# made against the same run.
MUTABLE_READ_PATHS = (
    "me/preferences/control-centre",
    "notifications",
    "actions",
)


def _relative(path):
    marker = "/api/v1/"
    idx = path.find(marker)
    return path[idx + len(marker):] if idx >= 0 else None


def _classify(request):
    """(rel, kind) where kind is 'read', 'write' or None (not our surface).

    Reads are GET plus the three POST answer endpoints. Everything else under /api/v1/ is a write,
    which must both bypass the cache AND invalidate the reads it can affect -- classifying in one
    place is what makes the second half impossible to forget.
    """
    rel = _relative(request.path)
    if rel is None or "/api/v1/auth/" in request.path:
        return None, None
    if any(rel.startswith(p) for p in NEVER_CACHE_PATHS):
        return rel, None
    if request.method == "GET":
        # GET is always a read, including on paths whose other verbs write
        # (GET /me/preferences/control-centre).
        return rel, "read"
    if request.method == "POST" and any(rel.startswith(p) for p in READ_POST_PATHS):
        return rel, "read"
    return rel, "write"


def _is_mutable_read(rel):
    return any(rel == p or rel.startswith(p) for p in MUTABLE_READ_PATHS)


def _mutation_generation():
    return cache.get(f"{CACHE_PREFIX}:gen") or 0


def bump_mutation_generation():
    """Invalidate every cached read that a write can affect.

    Called on any write to the API. Bumping one counter is enough because only MUTABLE_READ_PATHS
    carry it in their key -- the immutable bulk of the surface (every aggregate, every answer, every
    report) keeps its entries and stays fast.
    """
    try:
        cache.incr(f"{CACHE_PREFIX}:gen")
    except ValueError:
        # incr() raises when the key is absent; seed it instead.
        cache.set(f"{CACHE_PREFIX}:gen", 1, timeout=None)


def _key(request, rel):
    run_stamp = _current_run_stamp()
    parts = [request.method, rel, request.META.get("QUERY_STRING", "")]
    if _is_mutable_read(rel):
        parts.append(f"g{_mutation_generation()}")
    if any(rel == p or rel.startswith(p) for p in PER_USER_PATHS):
        user = getattr(request, "user", None)
        parts.append(f"u{getattr(user, 'id', None)}")
    if request.method == "POST":
        parts.append(_body_fingerprint(request))
    raw = "|".join(parts)
    return f"{CACHE_PREFIX}:{run_stamp}:{hashlib.sha1(raw.encode('utf-8')).hexdigest()}"


def _body_fingerprint(request):
    """Stable fingerprint of a JSON request body.

    Sorted, so two clients sending the same object with different key order hit the same entry
    instead of computing the same answer twice.
    """
    body = getattr(request, "body", b"") or b""
    try:
        return json.dumps(json.loads(body.decode("utf-8")), sort_keys=True, default=str)
    except Exception:
        return hashlib.sha1(body).hexdigest()


def _current_run_stamp():
    """run_id + status of the latest completed run, cached briefly.

    Every cache key carries this, so a recompute rolls the whole namespace. Looked up through the
    cache with a short TTL rather than hitting the DB on every request -- the only cost of that TTL
    is how long a brand-new run takes to become visible, and it is bounded by the TTL, not
    unbounded.
    """
    stamp = cache.get(f"{CACHE_PREFIX}:runstamp")
    if stamp:
        return stamp
    try:
        from edns_engine.demo_pipeline import DemoProjectionService

        run = DemoProjectionService.latest_run()
        stamp = f"{run.run_id}:{run.status}" if run else "norun"
    except Exception:
        stamp = "norun"
    cache.set(f"{CACHE_PREFIX}:runstamp", stamp, timeout=_runstamp_ttl())
    return stamp


def _runstamp_ttl():
    return int(getattr(settings, "EDNS_RESPONSE_CACHE_RUNSTAMP_TTL_SECONDS", 30))


def _ttl():
    return int(getattr(settings, "EDNS_RESPONSE_CACHE_TTL_SECONDS", 3600))


def _is_authenticated(request):
    """Whether this request carries a JWT that DRF's IsAuthenticated would accept.

    A cache HIT below returns straight from this middleware, before the view (and therefore
    before JWTAuthentication/IsAuthenticated) ever runs -- that's the whole point, it's what
    makes a hit fast. But it means an unauthenticated or forged request that happens to match a
    cached key's (method, path, query, body) would otherwise get served the same bytes a real
    user's request populated the cache with, with no auth check at all. This runs the same JWT
    validation DRF would have, so a hit is only ever served to a request that would have passed
    the view's own permission check anyway.
    """
    try:
        return JWTAuthentication().authenticate(request) is not None
    except Exception:
        return False


class EdnsResponseCacheMiddleware:
    """Serves a stored response for a repeat read, and stores 2xx reads on the way out."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        rel, kind = _classify(request)
        if kind is None or not getattr(settings, "EDNS_RESPONSE_CACHE_ENABLED", True):
            return self.get_response(request)
        if kind == "write":
            # Never served from cache, and on success it invalidates the reads it can have changed.
            response = self.get_response(request)
            if 200 <= response.status_code < 400:
                bump_mutation_generation()
            return response

        key = _key(request, rel)
        hit = cache.get(key) if _is_authenticated(request) else None
        if hit is not None:
            response = HttpResponse(hit["content"], status=hit["status"], content_type=hit["contentType"])
            for header, value in (hit.get("headers") or {}).items():
                response[header] = value
            response["X-EDNS-Cache"] = "HIT"
            return response

        response = self.get_response(request)
        if 200 <= response.status_code < 300 and not getattr(response, "streaming", False):
            # DRF responses are rendered lazily; force it so .content is available here.
            if hasattr(response, "render") and not getattr(response, "is_rendered", True):
                response.render()
            headers = {}
            for header in ("Content-Disposition", "Cache-Control"):
                if response.has_header(header):
                    headers[header] = response[header]
            cache.set(key, {
                "status": response.status_code,
                "content": response.content,
                "contentType": response.get("Content-Type", "application/json"),
                "headers": headers,
            }, timeout=_ttl())
        response["X-EDNS-Cache"] = "MISS"
        return response
