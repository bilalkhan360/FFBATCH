# FF Batch

Windows batch downloader for `fuckingfast.co` links and FitGirl link pastes.

Paste a FitGirl paste URL and it decrypts it, pulls every part, groups them into
one folder for that game, and downloads them in parallel with resume. Paste raw
links instead and it groups and downloads those. No browser involved, no
per-file click-through.

## Run it

**`dist\FFBatch.exe`** - double click. Self contained, no Python needed.

Or run from source: `FF Batch.bat` (installs the one dependency, then starts the
app with `pythonw`, so no console window).

Requirements if running from source: Python 3.9+ with tkinter.

## Use

1. Paste a `paste.fitgirl-repacks.site` link into the box and press **Load**,
   or press **Batch paste…** / **Clipboard** / **File…** to add many links at once.
2. Pick **Save to** and **Parallel parts** (1-8).
3. Untick the parts you do not want. Click the checkbox column, or press Space.
4. **Start**.

Files land in `<Save to>\<Game name>\`, created for you.

## Behaviour

- **Parallel parts** caps how many files transfer at once. Finished parts hand
  their slot to the next one, so the cap stays full.
- **Speed cap** (KiB/s) throttles the whole run, 0 disables it.
- **Resume**: every file streams into `<name>.part` and continues from the byte
  it stopped at. Stop, close, reopen, start again - it picks up.
- Direct links are minted per part immediately before transfer because they
  expire. An expired or truncated transfer is re-minted and resumed
  automatically, up to 4 attempts per part.
- Files are only renamed off `.part` when the byte count matches the server's,
  and never when the body is an HTML page instead of file bytes - a challenge
  page saved as `.rar` is caught and retried rather than looking like success.
- Nothing is deleted. Use **Retry failed** for the parts that errored.
- Settings (destination, parallelism, cap) persist between runs.

## If every download fails instantly

The log line tells you which layer broke:

| log says | meaning |
| --- | --- |
| `connection reset - host filtered on this network` | TCP connects, the encrypted handshake is cut. Hostname filtering. |
| `TLS handshake cut - host filtered, use a VPN` | same thing, seen by curl's TLS stack |
| `timed out` | packets blackholed |
| `DNS lookup failed` | resolver problem, not the app |

**Start always probes first** and picks a route on its own, in this order:

1. a proxy from `HTTPS_PROXY`, the Windows proxy setting, or a local client
   port (Clash, v2ray, Shadowsocks)
2. a direct connection
3. **the handshake tunnel** - a small local CONNECT proxy that sends the TLS
   ClientHello one byte per segment, so the hostname never appears intact in
   any single segment. A filter that matches names in the handshake sees
   nothing to match, and the real server reassembles the stream normally.

That third option is why this works on a filtered network with no VPN and no
third party: only the handshake is split, and the body streams through
untouched. The filter still wins sometimes - roughly one handshake in five -
so the tunnel widens its timing after a failure, and parts get up to 10
attempts instead of 4.

Expect it to be slower than a clean connection: a few MB/s in total, so 76
parts of 2 GB is an overnight job. Raising **Parallel parts** is the lever that
helps most, because each part gets its own connection.

## How the host works

The landing page carries one HTMX button:

```html
<a hx-post="/f/{id}/go" hx-swap="none">DOWNLOAD</a>
```

`POST /f/{id}/go` with a browser session answers `200` and puts the real
`https://dl.fuckingfast.co/dl/...` URL in the `HX-Redirect` header. Requests use
a Chrome TLS fingerprint via `curl_cffi` so the Cloudflare interstitial is not
triggered.

Pastes are PrivateBin: AES-GCM with a PBKDF2 key derived from the URL fragment,
so decryption happens locally and never touches the paste server.

## Files

| path | role |
| --- | --- |
| `ffbatch/paste.py` | PrivateBin decrypt (v1 + v2), markdown flattening |
| `ffbatch/resolver.py` | link parsing, grouping, direct-URL minting |
| `ffbatch/engine.py` | worker slots, resume, retry, rate limit |
| `ffbatch/net.py` | proxy/VPN discovery, reachability probe, route choice |
| `ffbatch/fragproxy.py` | handshake tunnel for filtered networks |
| `ffbatch/doctor.py` | network diagnosis |
| `ffbatch/ui.py` | interface |

Rebuild the exe with `pyinstaller --clean --noconfirm ffbatch.spec`.
Verify a build with `dist\FFBatch.exe --selftest`.

## Notes

- 76 parts at 2 GB is ~152 GB. Check free space before starting.
- Direct links die after a while; that is why they are minted just in time
  rather than all upfront.
- Mirrors change their markup. If minting breaks, check the page for the
  current `hx-post` target and update `resolve()`.
