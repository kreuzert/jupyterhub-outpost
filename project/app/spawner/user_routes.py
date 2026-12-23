"""Outpost 3.0: user routes on the outpost-side Traefik (Option C, kubernetescrd).

The hub-side proxy must AddPrefix <base>/<hub_username> on routes targeting
this outpost
and return OUTPOST_ROUTE_HOST:443 as the start response instead of the
in-cluster service address. ForwardBaseSpawner case 1
(ssh_during_startup=False) registers that target as proxy route on the hub
side automatically (with hub ServersTransport when internal_ssl is on), so
no per-server code is needed on any hub.

Lifecycle: the IngressRoute carries an ownerReference to the singleuser
Service -> Kubernetes garbage-collects it when the spawner deletes the
Service (stop, failed spawn, pod GC). An explicit delete is issued as best
effort anyway.

Multi-hub: each hub gets its OWN namespace <ROUTE_BASE>/<hub_username>/...
(hub_username = the hub's username at this outpost, from jupyterhub_name),
and that prefix is part of the route identity/name/hash. Two hubs spawning
the same user+servername therefore cannot collide. A hub without the
matching AddPrefix customization simply gets 404 here (enforced namespacing).

TLS chain to the pod: the singleuser pod serves TLS with client auth against
notebooks-ca (hub-signed cert, SANs do NOT match the service FQDN) -> the
per-server ServersTransport presents a notebooks-ca-signed client
certificate (shipped in the start body) and verifies the pod's server cert
against rootCAs containing the notebooks-ca authority cert.
"""

import asyncio
import base64
import hashlib
import logging
from urllib.parse import quote
import os
import re
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

log = logging.getLogger("outpost.user_routes")

# opt-in: needs outpost-side Traefik CRDs (k8s-only); swarm/baremetal/VM
# outposts run this same code with the feature off and behave as before
ENABLED = os.environ.get("OUTPOST_USER_ROUTES", "false").lower() in ("1", "true", "yes")
# PUBLIC host:port the outpost routes are reachable under (deployment-
# specific, no product default): hubs route their servers there. Required
# when OUTPOST_USER_ROUTES is on (fail fast, never mis-route silently).
ROUTE_HOST = os.environ.get("OUTPOST_ROUTE_HOST", "")
ROUTE_PORT = os.environ.get("OUTPOST_ROUTE_PORT", "443")
# Public path namespace: routes are published under <ROUTE_BASE>/<hub_username>/user/<user>[/servername].
# The hub-side proxy must AddPrefix exactly this prefix (empty ROUTE_BASE -> just /<hub_username>/...).
ROUTE_BASE = os.environ.get("OUTPOST_ROUTE_BASE", os.environ.get("OUTPOST_BASE_PATH", "")).rstrip("/")
# server cert the user-route routers terminate TLS with (pre-existing
# wildcard secret of the route host on the outpost cluster, shared, static)
# optional server-cert secret for terminating TLS on the user-route routers
# (e.g. a pre-issued wildcard cert of ROUTE_HOST). Empty -> tls: {}, i.e.
# whatever the entrypoint/default cert of the outpost Traefik provides.
TLS_SECRET = os.environ.get("OUTPOST_ROUTE_TLS_SECRET", "")
PRIORITY = int(os.environ.get("OUTPOST_ROUTE_PRIORITY", "20"))
ENTRYPOINT = os.environ.get("OUTPOST_ROUTE_ENTRYPOINT", "websecure")
API_GROUP_VERSION = os.environ.get("OUTPOST_ROUTE_API_GROUP", "traefik.io/v1alpha1")
# optional ipAllowList middleware name attached to every user route
ALLOWLIST_MW = os.environ.get("OUTPOST_ALLOWLIST_MW", "")
# shared middleware rewriting percent-encoded username segments (%40 -> @)
DECODE_MW_NAME = "decode-user-encoding"

_k8s_loaded = False


def _load_k8s():
    global _k8s_loaded
    if not _k8s_loaded:
        from kubernetes import config as k8sconfig

        k8sconfig.load_incluster_config()
        _k8s_loaded = True


def _namespace():
    try:
        with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace") as f:
            return f.read().strip()
    except OSError:
        return os.environ.get("POD_NAMESPACE", "default")


def _route_name(hubuser, ident, servername):
    # hubuser (the hub's username at this outpost) is part of identity:
    # several hubs spawn onto one outpost and user/servername alone can
    # collide across them.
    # The ':' separators only exist inside the hashed raw string (they are
    # replaced again in the slug) - they make the field boundaries
    # unambiguous: usernames contain '-', so "user=x-y,server=z" and
    # "user=x,server=y-z" would otherwise hash identically.
    raw = f"{hubuser}:{ident}:{servername}"
    slug = re.sub(r"[^a-z0-9.-]+", "-", raw.lower()).strip("-.") or "outpost"
    digest = hashlib.sha1(raw.encode()).hexdigest()[:8]
    return f"{slug[:47]}-{digest}"


def route_name_for(jupyterhub_name, hub_user_id, servername, fallback_user=""):
    """Public helper: the canonical name of a server's resources at this
    outpost. Pod/Service, the TLS secret (secret_name_template="{pod_name}")
    and the IngressRoute all share exactly this name."""
    hubuser = _hubuser(SimpleNamespace(jupyterhub_name=jupyterhub_name))
    return _route_name(
        hubuser, _ident(fallback_user, hub_user_id, jupyterhub_name), servername
    )


_LABEL_VALUE_RE = re.compile(r"([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9]")


def _label_value(value, limit=55):
    """Sanitize a k8s label value the same way jsc_custom's extra_labels does:
    replace forbidden chars with '-', cut to limit; drop values that still do
    not match ([A-Za-z0-9][-A-Za-z0-9_.]*)?[A-Za-z0-9] (e.g. usernames like
    foo@login.helmholtz.de contain '@', and trailing '-' would be invalid)."""
    v = re.sub(r"[^a-zA-Z0-9_\.\-]", "-", str(value)).lower()[:limit]
    if not _LABEL_VALUE_RE.fullmatch(v):
        v = f"{v}z" if _LABEL_VALUE_RE.fullmatch(f"{v}z") else ""
    return v


def _ident(user, hub_user_id, lname=""):
    # Prefer the JupyterHub user id (stable across renames, and much shorter
    # than email-style usernames, so servernames survive the slug[:47] cut).
    if hub_user_id:
        return f"u{hub_user_id}"
    log.warning(f"user_routes[{lname}]: no hub user id known, route name falls back to username")
    return user


def _owner_ref(owner):
    if not owner:
        return None
    from kubernetes import client as k8sclient

    return [
        k8sclient.V1OwnerReference(
            api_version=owner["apiVersion"],
            kind=owner["kind"],
            name=owner["name"],
            uid=owner["uid"],
            block_owner_deletion=False,
        )
    ]


def _apply_secret(core, name, ns, owner, data):
    from kubernetes import client as k8sclient
    from kubernetes.client.rest import ApiException

    secret = k8sclient.V1Secret(
        metadata=k8sclient.V1ObjectMeta(
            name=name, namespace=ns, owner_references=_owner_ref(owner)
        ),
        type="kubernetes.io/tls" if "tls.crt" in data else "Opaque",
        data={k: base64.b64encode(v.encode()).decode() for k, v in data.items()},
    )
    try:
        core.create_namespaced_secret(ns, secret)
    except ApiException as exc:
        if exc.status != 409:
            raise
        core.replace_namespaced_secret(name, ns, secret)


def _client_transport(spawner, core, custom, group, version, ns, owner, name):
    """Per-server ServersTransport from the client cert + CA bundle that the
    hub ships in the start body (outpostspawner.outpost_client_cert).

    Owned by the singleuser Service -> garbage-collected on stop. A hub that
    sends no client cert cannot use ssh-less routing -> hard error."""
    lname = getattr(spawner, "_log_name", "")
    client_paths = getattr(spawner, "client_cert_paths", None) or {}
    cafile = (getattr(spawner, "cert_paths", None) or {}).get("cafile")
    cert_file = client_paths.get("client_certfile")
    key_file = client_paths.get("client_keyfile")
    if not (cert_file and key_file and cafile and os.path.exists(cert_file) and os.path.exists(cafile)):
        raise ValueError(
            "user_routes: hub sent no client cert material (certs.client_*)"
            " - hub needs outpostspawner with outpost_client_cert=true"
        )
    api_url = ""
    try:
        api_url = spawner.get_env().get("JUPYTERHUB_API_URL", "")
    except Exception:
        log.warning(f"user_routes[{lname}]: no JUPYTERHUB_API_URL on spawner")
    server_name = urlparse(api_url).hostname or ""
    if not server_name:
        raise ValueError(
            "user_routes: cannot derive hub serverName from JUPYTERHUB_API_URL"
        )

    from kubernetes.client.rest import ApiException

    cert_secret = f"{name}-c"
    ca_secret = f"{name}-ca"
    transport = f"{name}-st"
    _apply_secret(
        core,
        cert_secret,
        ns,
        owner,
        {
            "tls.crt": Path(cert_file).read_text(),
            "tls.key": Path(key_file).read_text(),
        },
    )
    # Trust material for verifying the pod's SERVER cert: the pod leaf is
    # signed by the SELF-SIGNED notebooks-ca authority, which must be among
    # traefik's rootCAs. certs.cafile is the bundle the hub assembles via the
    # additional_cafile hook (hub-ca + LE + ljupyter + notebooks-ca authority).
    # Warn loudly if the bundle has no certificate at all (hub hook missing).
    ca_content = Path(cafile).read_text() if cafile and os.path.exists(cafile) else ""
    if "BEGIN CERTIFICATE" not in ca_content:
        raise ValueError(
            f"user_routes: empty/invalid cafile for {name} - hub "
            "additional_cafile hook missing the notebooks-ca authority?"
        )
    _apply_secret(core, ca_secret, ns, owner, {"ca.crt": ca_content})
    st_body = {
        "apiVersion": f"{group}/{version}",
        "kind": "ServersTransport",
        "metadata": {
            "name": transport,
            "namespace": ns,
            "labels": {"app.kubernetes.io/managed-by": "jupyterhub-outpost"},
        },
        "spec": {
            "certificatesSecrets": [cert_secret],
            # NOT rootCAsSecrets: deprecated since Traefik v3 and silently
            # dropped by v3.8 (only a warning is logged) -> backend CAs would
            # be missing -> 500 on every request.
            "rootCAs": [{"secret": ca_secret}],
            "serverName": server_name,
            "disableHTTP2": True,
        },
    }
    if owner:
        st_body["metadata"]["ownerReferences"] = [owner]
    try:
        custom.create_namespaced_custom_object(
            group, version, ns, "serverstransports", st_body
        )
    except ApiException as exc:
        if exc.status != 409:
            raise
        custom.replace_namespaced_custom_object(
            group, version, ns, "serverstransports", transport, st_body
        )
    log.info(
        f"user_routes: per-server transport {ns}/{transport} (client cert {cert_secret}, serverName {server_name})"
    )
    return transport


def _hubuser(spawner):
    hubuser = (getattr(spawner, "jupyterhub_name", "") or "").lower()
    hubuser = re.sub(r"[^a-z0-9-]+", "-", hubuser).strip("-.")
    if not hubuser:
        raise ValueError("user_routes: hub username (jupyterhub_name) is empty — namespacing is mandatory")
    return hubuser


# Username and servername flow verbatim into the Traefik PathPrefix rule
# (backtick-delimited), the strip-prefix REGEX and selector strings. Anything
# outside this class could terminate/reshape a rule (backtick, quotes), alter
# the regex ( , (, *, +) or traverse paths (/) — fail closed instead of
# publishing a broken or hijackable route.
_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9@._-]+$")


def _validate_segment(value, what):
    if not _PATH_SEGMENT_RE.match(value or ""):
        raise ValueError(
            f"user_routes: refusing to publish route with invalid {what} "
            f"{value!r} (allowed: letters, digits, @ . _ -)"
        )
    return value


def _ensure_hub_middleware(custom, group, version, ns, hubuser):
    """Shared per-hub strip middleware removing <ROUTE_BASE>/<hubuser> before the pod.

    Also ensures the shared decode middleware: JupyterHub percent-encodes the
    username in user URLs (user@realm -> user%40realm), but the singleuser
    server's base URL (JUPYTERHUB_SERVICE_PREFIX) carries the RAW name — the
    encoded segment must be rewritten back to '@' or the server 404s.
    """
    from kubernetes.client.rest import ApiException

    prefix = f"{ROUTE_BASE}/{hubuser}" if ROUTE_BASE else f"/{hubuser}"
    name = f"strip-hub-{hubuser}"
    decode = {"apiVersion": API_GROUP_VERSION, "kind": "Middleware",
              "metadata": {"name": DECODE_MW_NAME, "namespace": ns,
                           "labels": {"app.kubernetes.io/managed-by": "jupyterhub-outpost"}},
              "spec": {"replacePathRegex": {"regex": "^(.*)%40(.*)$", "replacement": "$1@$2"}}}
    body = {
        "apiVersion": API_GROUP_VERSION,
        "kind": "Middleware",
        "metadata": {
            "name": name,
            "namespace": ns,
            "labels": {"app.kubernetes.io/managed-by": "jupyterhub-outpost"},
        },
        "spec": {"stripPrefixRegex": {"regex": [f"^{re.escape(prefix)}"]}},
    }
    try:
        custom.create_namespaced_custom_object(group, version, ns, "middlewares", decode)
    except ApiException as exc:
        if exc.status != 409:
            raise
    try:
        custom.create_namespaced_custom_object(group, version, ns, "middlewares", body)
    except ApiException as exc:
        if exc.status != 409:
            raise
    return prefix, [DECODE_MW_NAME, name]


def _publish_sync(spawner, ret, log_name="", hub_user_id=None):
    """Create the per-server IngressRoute; return the remote target for the
    hub proxy (host:port) instead of the in-cluster service address."""
    lname = log_name or getattr(spawner, "_log_name", "")
    if not ROUTE_HOST:
        raise ValueError(
            "user_routes: OUTPOST_ROUTE_USER target host unset - "
            "set OUTPOST_ROUTE_HOST (public route host[:port] of this outpost)"
        )
    from kubernetes import client as k8sclient
    from kubernetes.client.rest import ApiException

    _load_k8s()
    addr = str(ret).removeprefix("https://").removeprefix("http://")
    host, _, port = addr.rpartition(":")
    svc = host.split(".")[0]
    if not svc or not port.isdigit():
        raise ValueError(f"user_routes: unexpected start response {ret!r}")

    user = getattr(getattr(spawner, "user", None), "name", "") or ""
    servername = getattr(spawner, "name", "") or ""
    if not user:
        raise ValueError("user_routes: spawner.user.name is empty")
    _validate_segment(user, "username")
    if servername and servername != user:
        _validate_segment(servername, "servername")

    hubuser = _hubuser(spawner)
    user_path = f"/user/{user}"
    if servername and servername != user:
        user_path = f"{user_path}/{servername}"

    ns = _namespace()
    core = k8sclient.CoreV1Api()
    custom = k8sclient.CustomObjectsApi()
    group, version = API_GROUP_VERSION.split("/")

    # namespaced public path: <ROUTE_BASE>/<hubuser>/user/<user>[/servername]
    prefix, hub_mws = _ensure_hub_middleware(custom, group, version, ns, hubuser)
    path = f"{prefix}{user_path}"
    # JupyterHub percent-encodes the username when it builds user URLs
    # (user@realm -> user%40realm) and hub redirects + browsers keep that
    # encoded form. Match raw AND encoded path, otherwise the encoded
    # request slips past this route into the outpost API (404).
    encoded_user = quote(user, safe="")
    enc_path = path
    if encoded_user != user:
        enc_path = path.replace(f"/user/{user}", f"/user/{encoded_user}", 1)
        match_expr = f"PathPrefix(`{path}`) || PathPrefix(`{enc_path}`)"
    else:
        match_expr = f"PathPrefix(`{path}`)"

    owner = None
    try:
        svc_obj = core.read_namespaced_service(svc, ns)
        owner = {
            "apiVersion": "v1",
            "kind": "Service",
            "name": svc_obj.metadata.name,
            "uid": svc_obj.metadata.uid,
            "blockOwnerDeletion": False,
        }
    except ApiException as exc:
        log.warning(f"user_routes[{lname}]: singleuser service {svc} not found ({exc.status}); no ownerRef")

    name = _route_name(hubuser, _ident(user, hub_user_id, lname), servername)
    transport = _client_transport(
        spawner, core, custom, group, version, ns, owner, name
    )
    # IR route middlewares are object refs ({name, namespace?}), not strings
    middlewares = [{"name": m} for m in hub_mws]
    if ALLOWLIST_MW:
        middlewares.append({"name": ALLOWLIST_MW})
    body = {
        "apiVersion": API_GROUP_VERSION,
        "kind": "IngressRoute",
        "metadata": {
            "name": name,
            "namespace": ns,
            "labels": {
                "app.kubernetes.io/managed-by": "jupyterhub-outpost",
                "hub.jupyter.org/hub": _label_value(hubuser),
                "hub.jupyter.org/username": _label_value(user.lower()),
                "hub.jupyter.org/servername": _label_value(servername.lower()),
                **({"hub.jupyter.org/user-id": str(hub_user_id)} if hub_user_id else {}),
            },
        },
        "spec": {
            "entryPoints": [ENTRYPOINT],
            "routes": [
                {
                    "kind": "Rule",
                    # No Host() clause: the hub proxy forwards with the *hub's*
                    # Host header (passHostHeader=true), so matching on the
                    # outpost's own host would never fire. The <hubuser> namespace makes routes
                    # collision-free across hubs sharing this outpost; servers of
                    # hubs that do not AddPrefix the namespace are unreachable (404).
                    "match": match_expr,
                    "priority": PRIORITY,
                    "middlewares": middlewares,
                    "services": [
                        {
                            "name": svc,
                            "port": int(port),
                            "scheme": "https",
                            "serversTransport": transport,
                        }
                    ],
                }
            ],
            "tls": {"secretName": TLS_SECRET} if TLS_SECRET else {},
        },
    }
    if owner:
        body["metadata"]["ownerReferences"] = [owner]

    try:
        custom.create_namespaced_custom_object(group, version, ns, "ingressroutes", body)
    except ApiException as exc:
        if exc.status != 409:
            raise
        custom.replace_namespaced_custom_object(
            group, version, ns, "ingressroutes", name, body
        )
    log.info(f"user_routes[{lname}]: route {ns}/{name} {path} -> {svc}:{port}, hub target {ROUTE_HOST}:{ROUTE_PORT}")
    return f"{ROUTE_HOST}:{ROUTE_PORT}"


def _delete_sync(spawner, log_name="", hub_user_id=None):
    lname = log_name or getattr(spawner, "_log_name", "")
    user = getattr(getattr(spawner, "user", None), "name", "") or ""
    servername = getattr(spawner, "name", "") or ""
    if not user:
        return
    try:
        hubuser = _hubuser(spawner)
    except ValueError:
        log.warning(f"user_routes[{lname}]: no hubuser on stop, cannot derive route name")
        return
    from kubernetes import client as k8sclient
    from kubernetes.client.rest import ApiException

    _load_k8s()
    group, version = API_GROUP_VERSION.split("/")
    try:
        custom = k8sclient.CustomObjectsApi()
        custom.delete_namespaced_custom_object(
            group,
            version,
            _namespace(),
            "ingressroutes",
            _route_name(hubuser, _ident(user, hub_user_id, lname), servername),
        )
        # catch-all for routes whose name was computed with different inputs
        # (e.g. service row gone at stop, id unknown at publish time)
        custom.delete_collection_namespaced_custom_object(
            _namespace(),
            group=group,
            version=version,
            plural="ingressroutes",
            label_selector=(
                f"app.kubernetes.io/managed-by=jupyterhub-outpost,"
                f"hub.jupyter.org/hub={_label_value(hubuser)},"
                f"hub.jupyter.org/username={_label_value(user.lower())},"
                f"hub.jupyter.org/servername={_label_value(servername.lower())}"
            ),
        )
    except ApiException as exc:
        if exc.status != 404:
            log.warning(f"user_routes[{lname}]: delete failed: {exc}")


async def maybe_publish_user_route(spawner, ret, log_name="", hub_user_id=None):
    """Hook for _outpostspawner_db_start_call: after start(), replace the
    in-cluster service address by the outpost-Traefik target (if enabled)."""
    if not ENABLED:
        return ret
    try:
        return await asyncio.to_thread(_publish_sync, spawner, ret, log_name, hub_user_id)
    except Exception:
        log.exception(f"{log_name} user_routes: publish failed")
        raise


async def maybe_delete_user_route(spawner, log_name="", hub_user_id=None):
    if not ENABLED:
        return
    try:
        await asyncio.to_thread(_delete_sync, spawner, log_name, hub_user_id)
    except Exception:
        log.warning(f"{log_name} user_routes: delete hook failed", exc_info=True)
