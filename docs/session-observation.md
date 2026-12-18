# Passive session-header observation for command packs

A command entrypoint may declare:
```json
"session_headers": {
  "path_prefix": "/backend-api/",
  "headers": ["cookie", "authorization", "user-agent"]
}
```
It requires a granted `session.observe` capability, one exact HTTPS origin
(default port), and normal command activation. This is trusted local pack access,
not an execution sandbox. Only these three header names are supported.

The Core proxy observes existing matching client requests. It does not establish
browser/process provenance or wait for the response status. It sends no requests itself,
does not create a login flow and never puts these headers in capture records or
the page bridge. A bounded background queue (16 x 64 KiB maximum) keeps disk and
pack discovery off the request hook. Oversized, busy and full-queue observations
are discarded; the next matching browser request can refresh state. This is
best-effort refresh, not a complete credential history.

Current selection and grants are rechecked under the profile lease before any
write. Files are atomic, mode 0600, below the receiving pack's private
`state/packs/<id>/auth/<hostname>.<header>`. No destination override is accepted
by the observer. Disable prevents subsequent writes, including queued requests.
Previously observed state is retained by the existing uninstall policy.
Legacy `<hostname>.<header>` files still leave absent headers unchanged for
compatibility. They are not a coherent session snapshot and must not be combined
to manufacture common-request provenance.

New consumers use `<hostname>.session.json`, atomically replaced from **one**
request, mode 0600, with the versioned shape:

```json
{"schema":"tap.session-headers/v1","observation_id":"opaque-uuid",
 "observed_at":1796423693.0,"origin":"https://example.com","path":"/api/x",
 "headers":{"authorization":"synthetic","cookie":null,"user-agent":"fixture"}}
```

Every declared header is present; missing/empty values are `null`. A partial
request replaces the exact latest bundle with a partial bundle, not a mixture.
Coalescing retains only the latest request per pack+origin, so consumers must
handle incomplete snapshots explicitly. This bounded slice does not retain a
latest-complete cache or select an account/device. Presence of all fields does
not prove valid authentication. `observed_at` is request observation time, never
token refresh time. A rejected replay can itself be observed.

Selection/grant rechecks cover the bundle and legacy files together. Readers
need no multi-file lock for the atomic bundle. Existing legacy files are not
migrated into bundles: wait for a new matching request with real provenance.

An already-running proxy must load the revised addon (script hot reload where
supported, otherwise one restart).
Subsequent grant/selection changes are discovered without proxy restart.
Header-bearing commands should use their own state/auth directory; sharing an
existing credential directory is not implied by pack installation.

This narrow extension replaces the local ChatGPT organizer migration addon;
Core contains no ChatGPT hostname, API path or organizer logic. Synthetic unit
tests cover scope, permissions, private storage, disable and queue limits.
